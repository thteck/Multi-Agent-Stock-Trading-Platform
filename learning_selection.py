"""Research-only DR1 screening and causal estimates of setup quality."""
from collections import defaultdict
from decimal import Decimal, ROUND_HALF_UP

from paper import entry_on_bar, exit_on_bar, filled_position, position_value, STARTING_CASH


def screening(row, config):
    """Exclude a setup only on evidence available by this close."""
    if float(row["close"]) < config["min_price"]:
        return "Screen: closing price below minimum"
    volume = row.get("avg_dollar_volume")
    if volume is not None and volume < config["min_dollar_volume"]:
        return "Screen: low dollar volume"
    spread = row.get("spread_bps")
    if config["max_spread_bps"] and spread is not None and spread > config["max_spread_bps"]:
        return "Screen: spread above limit"
    for name in ("earnings", "event"):
        days = row.get(name + "_days")
        if days is not None and 0 <= days <= config["event_buffer"]:
            return f"Screen: upcoming {name}"
    return None


def group(order):
    return "/".join((order.get("frame", "unknown"), order.get("confirmation", "unknown"),
                     order["entry_type"]))


def evidence(table, order):
    """Shrink the average net R towards zero with twenty neutral observations."""
    count, total = table.get(group(order), (0, 0.))
    return max(-1., min(1., total / (20 + count))), count / (20 + count)


def profile(replay, rate, config):
    """Track independent 2R reference outcomes, outside shared account constraints.

    A setup at a close only gets evidence from earlier, fully settled trades.
    The final aggregate is frozen for later validation and backtesting.
    """
    risk = Decimal(250)
    pending, positions, last = {}, {}, {}
    table = defaultdict(lambda: [0, 0.])
    estimates = []

    def fee(amount):
        return (amount * rate).quantize(Decimal(".01"), rounding=ROUND_HALF_UP)

    for i, (day, bars, setups, _) in enumerate(replay._sessions):
        estimates.append({s: evidence(table, order) for s, order, *_ in setups})
        for symbol in sorted((pending.keys() | positions.keys()) & bars.keys()):
            if day - last[symbol] > 7:
                continue
            last[symbol] = day
            bar = bars[symbol]
            if symbol in pending:
                order = pending[symbol]
                fill, cancel = entry_on_bar(order, bar)
                if fill is None and not cancel:
                    continue
                del pending[symbol]
                if fill is None:
                    continue
                position = filled_position(order, bar, fill, STARTING_CASH, STARTING_CASH, fixed_risk=risk)
                if position is None:
                    continue
                value = position_value(position, fill)
                if value + fee(value) > STARTING_CASH:
                    continue
                positions[symbol] = position, value + fee(value), group(order)
            position, debit, key = positions[symbol]
            price, reason = exit_on_bar(position, bar)
            if price is None:
                continue
            proceeds = position_value(position, bar.open if reason == "gap stop" else price)
            table[key][0] += 1
            table[key][1] += float((proceeds - fee(proceeds) - debit) / risk)
            del positions[symbol]
        for symbol, order, *_ in setups:
            if symbol not in pending and symbol not in positions and not screening(replay.metadata[i][symbol], config):
                pending[symbol] = order
                last[symbol] = day
    return estimates, dict(table)


def priority(order, close_location, estimate, rank, costs):
    """Prefer stronger candidates after approximate round-trip costs in risk units."""
    distance = float((order["entry"] - order["stop"]) / order["entry"])
    return rank + estimate + .1 * close_location - min(1., 2 * costs / distance)


def manage_exit(position, bar, policy, features):
    """Record a decision after the close. Never change today's fill or the original R."""
    distance = position["entry"] - position["stop"]
    position["peak"] = max(position.get("peak", position["entry"]),
                           bar.close if position["entry_time"] == bar.time else bar.high)
    active = position.get("active_stop", position["stop"])
    values = (max(-1., min(1., float((bar.close - position["entry"]) / distance) / 3)),
              min(1., float((position["peak"] - position["entry"]) / distance) / 3),
              min(1., position["sessions_held"] / 30),
              max(0., min(1., float((bar.close - active) / distance) / 3)),
              float((bar.close - bar.low) / bar.span) if bar.span else .5)
    action = policy.exit(position["symbol"], features + values)
    if action == "close":
        position["close_next"] = True
    elif action in ("breakeven", "trail"):
        proposed = position["entry"] if action == "breakeven" else bar.close - distance
        if active < proposed < bar.close:
            position["active_stop"] = proposed
    elif action != "hold":
        raise ValueError("Unknown exit decision.")
    return action
