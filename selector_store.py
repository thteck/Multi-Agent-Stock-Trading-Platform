"""Local, atomic analyst watchlists shared with the dashboard. No broker mutations."""
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4


_project = hashlib.sha256(str(Path(__file__).resolve().parent).encode()).hexdigest()[:16]
PATH = (Path(os.getenv("LOCALAPPDATA") or Path.home() / ".cache")
        / "dr1" / _project / "selector.json")


def read_snapshot():
    try:
        return json.loads(PATH.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def write_snapshot(snapshot):
    PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary = PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(snapshot, allow_nan=False), encoding="utf-8")
    temporary.replace(PATH)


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
