"""Apply a frozen, validated take/skip policy to DR1 confirmations."""
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path

from dr1 import STRATEGY, scan
from signal_policy import SignalPolicy
from weekly import STRATEGY as WEEKLY_STRATEGY


BLOCK_SESSIONS = 20
MIN_SESSIONS = 200
MIN_CLOSED_TRADES = 50
MIN_ACTIVE_BLOCKS = 8


def validation_reasons(validation):
    reasons = []
    filtered, baseline = validation["filtered"], validation["baseline"]
    counts = [validation[k] for k in ("sessions", "active_blocks", "block_sessions", "candidates")]
    counts += [ledger[k] for ledger in (filtered, baseline) for k in
               ("closed_trades", "marked_open", "pending_orders", "stale_open_or_pending")]
    if any(type(count) is not int or count < 0 for count in counts):
        return ["Invalid validation counts"]
    if validation["active_blocks"] > math.ceil(validation["sessions"] / BLOCK_SESSIONS):
        reasons.append("Invalid count of active time blocks")
    if any(ledger["closed_trades"] + ledger["marked_open"] + ledger["pending_orders"] > validation["candidates"]
           for ledger in (filtered, baseline)):
        reasons.append("Reported orders exceed the number of candidates")
    if validation["sessions"] < MIN_SESSIONS:
        reasons.append(f"Fewer than {MIN_SESSIONS} held-out sessions")
    if filtered["closed_trades"] < MIN_CLOSED_TRADES:
        reasons.append(f"Fewer than {MIN_CLOSED_TRADES} completed held-out policy trades")
    if validation["block_sessions"] != BLOCK_SESSIONS or validation["active_blocks"] < MIN_ACTIVE_BLOCKS:
        reasons.append(f"Policy exits in fewer than {MIN_ACTIVE_BLOCKS} distinct {BLOCK_SESSIONS}-session blocks")
    if filtered["stale_open_or_pending"] or baseline["stale_open_or_pending"]:
        reasons.append("Outstanding orders or positions at a data gap or stale final observation")
    for estimate, lower, criterion in (
            (filtered["mean_net_r_per_fill"], validation["lower_95_mean_net_r_per_fill"], "cost-adjusted expectancy"),
            (validation["lift_r_per_candidate"], validation["lower_95_lift_r_per_candidate"], "improvement over unfiltered DR1")):
        if any(type(v) not in (int, float) or not math.isfinite(v) or v <= 0 for v in (estimate, lower)):
            reasons.append(f"Positive {criterion} has not cleared the lower bound")
    cost = validation["cost_bps_per_side"]
    if type(cost) not in (int, float) or not 0 < cost < 10000:
        reasons.append("A positive cost assumption is required for validation")
    floor = validation["min_share_price"]
    if type(floor) not in (int, float) or not math.isfinite(floor) or floor <= 0:
        reasons.append("A positive share price floor is required")
    symbols = validation["symbols"]
    if (not isinstance(symbols, list) or not symbols or
            not all(isinstance(s, str) and s and s == s.strip().upper() for s in symbols) or
            sorted(set(symbols)) != symbols):
        reasons.append("A list of the tested symbols is required")
    return reasons


def retain_orders(annotated, selected):
    """Clear every order field used by the replay when a confirmation is skipped."""
    times = {signal["time"] for signal in selected}
    for row in annotated:
        if row["confirmed_entry"] and row["time"] not in times:
            for key in row:
                if key.startswith("confirmed_"):
                    row[key] = ""


def session_date(stamp):
    if isinstance(stamp, int):
        return datetime.fromtimestamp(stamp, timezone.utc).date()
    return datetime.fromisoformat(stamp).date()


@dataclass(frozen=True)
class SignalSelection:
    version: str
    status: str
    policy: SignalPolicy | None = None
    validated_through: date | None = None
    symbols: frozenset[str] = frozenset()
    price_floor: Decimal = Decimal(0)

    def apply(self, annotated, candidates, symbol):
        if self.version == WEEKLY_STRATEGY:
            return annotated, [dict(s, strategy=self.version) for s in candidates]
        if self.version == STRATEGY:
            return annotated, candidates
        selected = []
        if self.policy is not None and symbol and symbol.upper() in self.symbols:
            for signal in candidates:
                if (session_date(signal["time"]) > self.validated_through
                        and Decimal(signal["close"]) >= self.price_floor and self.policy.accepts(signal)):
                    value = self.policy.estimate(signal)
                    selected.append(dict(signal, policy_id=self.version, training_episodes=value.episodes,
                                         estimated_net_r=value.take_r))
        retain_orders(annotated, selected)
        return annotated, selected

    def scan(self, rows, symbol):
        return self.apply(*scan(rows), symbol)


RULES = SignalSelection(STRATEGY, "DR1 rules active. Reinforcement learning is disabled.")


def market_selection():
    selection = configured_selection()
    if selection == RULES:
        return SignalSelection(WEEKLY_STRATEGY, "")
    return SignalSelection(WEEKLY_STRATEGY + "-inactive",
                           "Weekly signals require rules mode. The daily RL policy is incompatible.")


def configured_selection():
    mode = os.environ.get("DR1_SIGNAL_MODE", "rules").lower()
    if mode == "rules":
        return RULES
    if mode != "rl":
        raise ValueError("DR1_SIGNAL_MODE must be rl or rules")
    path = Path(os.environ.get("DR1_RL_MODEL") or Path(__file__).with_name("dr1_policy.json"))
    waiting = STRATEGY + "-rl-inactive"
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return SignalSelection(waiting, "RL is waiting for a validated policy. New paper signals are paused.")
    except OSError:
        return SignalSelection(waiting, "The RL policy file is unreadable. New paper signals are paused.")
    try:
        model = json.loads(raw)
        report = model["validation"]
        if (type(model["format"]) is not int or model["format"] != 1 or model["strategy"] != STRATEGY
                or report["passes"] is not True or validation_reasons(report)
                or report["last_session"] != model["validated_through"]):
            raise ValueError("Policy validation failed")
        through = date.fromisoformat(model["validated_through"])
        first = date.fromisoformat(report["first_session"])
        if not date.fromisoformat(model["training"]["last_session"]) < first <= through:
            raise ValueError("Invalid validation period")
        policy = SignalPolicy.from_dict(model["policy"])
        symbols = frozenset(report["symbols"])
        floor = Decimal(str(report["min_share_price"]))
    except (ArithmeticError, KeyError, TypeError, ValueError):
        return SignalSelection(waiting, "The RL policy failed validation. New paper signals are paused.")
    version = STRATEGY + "-rl-" + hashlib.sha256(raw).hexdigest()[:16]
    status = f"RL policy validated through {through.isoformat()} for {len(symbols)} symbols."
    return SignalSelection(version, status, policy, through, symbols, floor)
