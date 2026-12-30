"""Local, atomic analyst watchlists shared with the dashboard. No broker mutations."""
import hashlib
import json
import os
import time
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4


_project = hashlib.sha256(str(Path(__file__).resolve().parent).encode()).hexdigest()[:16]
PATH = (Path(os.getenv("LOCALAPPDATA") or Path.home() / ".cache")
        / "dr1" / _project / "selector.json")
_RETRY_DELAYS = (0.02, 0.04, 0.08, 0.16, 0.32, 0.64, 1.0)


def _retry_file_access(operation):
    # On Windows even a brief read of the destination can block os.replace.
    for delay in _RETRY_DELAYS:
        try:
            return operation()
        except OSError as exc:
            if not isinstance(exc, PermissionError) and getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
        time.sleep(delay)
    return operation()


def read_snapshot():
    try:
        return json.loads(_retry_file_access(lambda: PATH.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return None


def write_snapshot(snapshot):
    payload = json.dumps(snapshot, allow_nan=False)
    PATH.parent.mkdir(parents=True, exist_ok=True)
    # Always close the staged file before replacing the last good snapshot.
    staged = NamedTemporaryFile(mode="w", encoding="utf-8", dir=PATH.parent,
                                prefix=PATH.stem + "-", suffix=".tmp", delete=False)
    temporary = Path(staged.name)
    try:
        with staged:
            staged.write(payload)
        _retry_file_access(lambda: temporary.replace(PATH))
    finally:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)


def key(plan):
    return plan["frame"], plan["symbol"], plan["bar"]


class Watchlists:
    """One current plan per symbol per frame. Retired bar IDs survive restarts."""

    def __init__(self, snapshot):
        self.active = {}
        self.removed = {key(p): p for p in snapshot["removed"]} if snapshot else {}
        for plan in snapshot["plans"] if snapshot else []:
            self.active[key(plan)[:2]] = dict(plan, checked=0, state="deferred", risk=None,
                                              detail="Waiting for a fresh scan.")

    def retire(self, plan, reason, now):
        self.active.pop(key(plan)[:2])
        self.removed[key(plan)] = dict(plan, state="removed", detail=reason, removed_at=now)

    def observe(self, symbol, frame, result, now):
        state, bar, raw, _, quote, _ = result
        if state == "below_price":
            state = "clear"
        identity = frame, symbol
        current = self.active.get(identity)
        if state not in ("match", "clear") or not bar or (current and bar < current["bar"]):
            if current:
                current.update(checked=0, state="deferred", risk=None, detail="Waiting for a fresh scan.")
            return
        if current and (state == "clear" or bar != current["bar"]):
            self.retire(current, "Setup no longer qualifies on the latest completed candle.", now)
            current = None
        if state != "match" or (*identity, bar) in self.removed:
            return
        evidence = json.loads(raw)
        if not current:
            current = dict(symbol=symbol, frame=frame, bar=bar, plan_id=uuid4().hex[:16],
                           state="deferred", detail="Waiting for selection.", price=None, gap_pct=None)
            self.active[identity] = current
        current.update(evidence=evidence, strategy=evidence["strategy"], checked=now, quote=quote,
                       **{k: evidence[k] for k in ("entry", "stop", "target")})

    def apply(self, decisions, now):
        for row in decisions:
            plan = self.active[key(row)[:2]]
            if key(plan) != key(row):
                raise ValueError("Selector returned the wrong confirmation.")
            if row["state"] == "submitted" and row.get("risk"):
                plan["submitted_risk"] = dict(row["risk"], submitted_at=now)
            plan["risk"] = row.get("risk")
            plan.update(row)
            if row["state"] == "removed":
                self.retire(plan, row["detail"], now)

    def snapshot(self, mode, status, now):
        self.removed = {k: p for k, p in self.removed.items() if now - p["removed_at"] < 30 * 86400}
        return dict(updated=now, mode=mode, status=status, plans=list(self.active.values()),
                    removed=sorted(self.removed.values(), key=lambda p: -p["removed_at"]))
