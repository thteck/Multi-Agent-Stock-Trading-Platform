"""Read-only diagnostics for training and frozen validation windows.

No positions, observations or pending orders are carried between folds.
"""
from collections import Counter, defaultdict
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
from statistics import fmean

from learning_replay import CENT, FEATURES
from paper import STARTING_CASH, entry_on_bar, exit_on_bar, filled_position, position_value
from risk_agent import FIXED_RISK


REFERENCE_RISK = FIXED_RISK / 4
SAMPLES_PER_FOLD = 32


def _summary(trades):
    """Aggregate dollars over independent windows and risk units over trades."""
    n = len(trades)
    net = sum(t["pnl"] for t in trades)
    costs = sum(t["fees"] for t in trades)
    return dict(closed=n, wins=sum(t["pnl"] > 0 for t in trades),
                gross=float(net + costs), costs=float(costs), net=float(net),
                avg_r=round(fmean(t["pnl"] / t["fixed_risk"] for t in trades), 5) if n else None)


def _characteristics(trades):
    def average(values):
        return round(fmean(values), 5)

    return dict(_summary(trades),
                hold=average(t["sessions_held"] for t in trades),
                stop=average((t["entry"] - t["stop"]) / t["entry"] for t in trades),
                risk=average(t["fixed_risk"] for t in trades),
                cost_r=average(t["fees"] / t["fixed_risk"] for t in trades))


def _reference(order, symbol, sessions, index, rate, gap_at_open):
    """Standalone $250/2R bracket starting at the next bar, never across folds.

    A blocked setup may have no policy decision. Use the same bracket for
    every comparison, with the simulator's entry, exit and funding rules.
    """
    def fee(value):
        return (value * rate).quantize(CENT, rounding=ROUND_HALF_UP)

    previous = sessions[index][0]
    position = None
    for i in range(index + 1, len(sessions)):
        day, bars = sessions[i][:2]
        if day - previous > 7:
            break
        if symbol not in bars:
            continue
        previous = day
        bar = bars[symbol]
        if position is None:
            fill, cancelled = entry_on_bar(order, bar)
            if cancelled:
                return None
            if fill is None:
                continue
            position = filled_position(order, bar, fill, STARTING_CASH, STARTING_CASH,
                                       fixed_risk=REFERENCE_RISK)
            if position is None:
                return None
            position["target"] = fill + 2 * (fill - position["stop"])
            value = position_value(position, fill)
            debit = value + fee(value)
            if debit > STARTING_CASH:
                return None
        price, reason = exit_on_bar(position, bar)
        if price is not None:
            if gap_at_open and reason == "gap stop":
                price = bar.open
            proceeds = position_value(position, price)
            return (proceeds - fee(proceeds) - debit) / REFERENCE_RISK
    return None


def _omission(reason):
    kind = reason.lower()
    if "screen" in kind:
        return "Quality screen"
    if "portfolio" in kind or "risk budget" in kind:
        return "Portfolio limits"
    if "insufficient cash" in kind:
        return "Insufficient cash"
    if "skipped by" in kind:
        return "Policy skip"
    if kind in ("position already open", "earlier entry still pending"):
        return "Existing commitment"
    # An unfilled order cancelled by a price move is not an omitted setup.
    return None


def _sensitivity(policy, observations, changes):
    """Vary one coordinate at a time, borrowing a value from the same fold.

    Use evenly spaced decisions to bound cost. This descriptive calculation
    runs after replay. Replacements cannot change actual fills or rewards.
    """
    if policy is None or len(observations) < 2:
        return 0
    count = min(SAMPLES_PER_FOLD, len(observations))
    sample = [observations[i * (len(observations) - 1) // (count - 1)] for i in range(count)]
    for i, source in enumerate(sample):
        other = sample[(i + count // 2) % count]
        original = policy(source)
        for j, (name, x, y) in enumerate(zip(FEATURES, source, other, strict=True)):
            if x != y:
                changes[name] += policy(source[:j] + (y,) + source[j+1:]) != original
    return count


def diagnose(windows, policies, cost_bps, execution):
    """Describe reference training performance or frozen walk-forward decisions."""
    execution = execution or {}
    base = Decimal(str(cost_bps))
    friction = Decimal(str(execution.get("slippage_bps", 0)))
    rate = (base + friction) / 10000
    closed = []
    groups = defaultdict(lambda: defaultdict(list))
    blocked, screen_reasons, outcomes = Counter(), Counter(), defaultdict(list)
    changes, exits = Counter(), Counter()
    fees = unrealised = Decimal(0)
    setups = sampled = decisions = open_count = 0
    trace = sha256()
    periods = []
    for window, policy in zip(windows, policies, strict=True):
        periods.append([window.dates[0], window.dates[-1]])
        observations = []

        def observe(day, symbol, features, action, reason, regime):
            observations.append(tuple(features))
            trace.update(repr((day, symbol, action, reason)).encode())

        ledger = window.run(policy, cost_bps, execution=execution, ledger=True, observe=observe)
        fees += ledger["fees"]
        unrealised += ledger["unrealised"]
        open_count += ledger["open_count"]
        exits.update(ledger.get("exit_actions", {}))
        decisions += len(observations)
        sampled += _sensitivity(policy, observations, changes)
        conditions = dict(zip(window.dates, window.regimes))
        orders = {(window.dates[i], symbol): (i, order)
                  for i, session in enumerate(window._sessions) for symbol, order, *_ in session[2]}
        setups += len(orders)
        for t in ledger["history"]:
            trace.update(repr((t["symbol"], t["signal"], t["exit_time"], t["reason"], t["exit"])).encode())
            closed.append(t)
            for category, label in (("pattern", t.get("confirmation")), ("frame", t.get("frame")),
                                    ("entry", t["entry_type"]), ("sector", t.get("sector")),
                                    ("regime", conditions.get(t["signal"])), ("exit", t["reason"])):
                groups[category][label or "unknown"].append(t)
        for item in ledger["blocked"]:
            reason = item["reason"]
            kind = _omission(reason)
            if not kind:
                continue
            if kind == "Quality screen":
                screen_reasons[reason] += 1
            blocked[kind] += 1
            index, order = orders[item["signal"], item["symbol"]]
            simulated = _reference(order, item["symbol"], window._sessions, index, rate, bool(execution))
            if simulated is not None:
                outcomes[kind].append(simulated)
    missed = {}
    for kind, n in blocked.items():
        rs = outcomes[kind]
        missed[kind] = dict(blocked=n, resolved=len(rs), wins=sum(x > 0 for x in rs),
                            avg_r=round(fmean(rs), 5) if rs else None)
    # Allocate the combined, rounded charges proportionally.
    slip = (fees * friction / (base + friction)).quantize(CENT, rounding=ROUND_HALF_UP) if rate else Decimal(0)
    cohorts = {}
    for label, sign in (("Winners", 1), ("Losers", -1), ("Flat", 0)):
        selected = [t for t in closed if (t["pnl"] > 0) - (t["pnl"] < 0) == sign]
        if selected:
            cohorts[label] = _characteristics(selected)
    return dict(periods=periods, setups=setups, decisions=decisions,
                signature=trace.hexdigest()[:24] if decisions else None,
                totals=_summary(closed), open_count=open_count, open_net=float(unrealised),
                fees=float(fees - slip), slippage=float(slip), exit_actions=dict(exits),
                groups={kind: {name: _summary(rows) for name, rows in buckets.items()}
                        for kind, buckets in groups.items()},
                cohorts=cohorts, missed=missed, screen_reasons=dict(screen_reasons),
                sampled=sampled, changes=dict(changes.most_common()))
