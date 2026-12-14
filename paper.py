"""Replay one instrument, one completed bar at a time, from annotated CSV."""
import argparse
import csv
import json
import os
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from dr1 import Candle, REWARD_R, profit_target
from risk_agent import STARTING_CASH, fixed_risk_quantity, whole_share_quantity
from signal_selection import configured_selection


def minimum_sessions():
    value = int(os.environ.get("DR1_MIN_HOLD_SESSIONS", "3"))
    if value < 1:
        raise ValueError("DR1_MIN_HOLD_SESSIONS must be positive")
    return value


def order_from_row(row, bar):
    values = [row.get(key) for key in ("confirmed_stop", "confirmed_entry", "confirmed_target")]
    stop, entry, target = [Decimal(str(v)) if v not in (None, "") else None for v in values]
    if stop is None and entry is None and target is None:
        return None
    if stop is None or not stop.is_finite() or not 0 < stop < bar.close:
        raise ValueError("A confirmed long signal needs a positive stop below close")
    entry_type = row.get("confirmed_entry_type") or ("breakout" if entry is not None else None)
    floor = row.get("confirmed_entry_floor")
    floor = Decimal(str(floor)) if floor not in (None, "") else None
    if entry_type is not None or entry is not None or target is not None or floor is not None:
        if (entry_type not in ("breakout", "pullback") or entry is None or not entry.is_finite()
                or target is None or not target.is_finite() or not stop < entry < target):
            raise ValueError("A bracket needs an entry type and ordered stop, entry and target prices")
        if floor is not None and (not floor.is_finite() or not stop < floor <= entry):
            raise ValueError("Entry floor must be above the stop and at or below entry")
        if entry_type == "pullback" and floor is None:
            raise ValueError("A pullback needs the lower bound of its entry range")
    order = dict(signal=bar.time, stop=stop, entry=entry, target=target,
                 entry_type=entry_type, entry_floor=floor)
    if row.get("confirmed_pattern") and row.get("confirmed_frame"):
        order.update(confirmation=row["confirmed_pattern"], frame=row["confirmed_frame"])
    reward_r = row.get("confirmed_reward_r")
    if reward_r not in (None, ""):
        if str(reward_r) != str(REWARD_R) or entry is None or target != profit_target(entry, stop):
            raise ValueError("A fixed-R bracket needs a 2R target above its planned entry")
        order["reward_r"] = REWARD_R
    return order


def entry_on_bar(order, bar):
    """Return fill, cancellation reason, or (None, None) to keep waiting."""
    if order["entry"] is None:  # Original stop-only CSV contract.
        return bar.open, None
    if bar.open <= order["stop"]:
        return None, "Opened at or below stop before entry"
    if order.get("entry_type") == "pullback":
        if bar.open < order["entry_floor"]:
            return None, "Opened below entry range"
        if bar.open >= order["target"]:
            return None, "Target reached before entry"
        if bar.low <= order["entry"]:
            return min(bar.open, order["entry"]), None
        if bar.high >= order["target"]:
            return None, "Target reached before entry"
        return None, None
    if bar.open > order["entry"]:
        return None, "Gap above entry range"
    if bar.high >= order["entry"]:
        return order["entry"], None
    if bar.low <= order["stop"]:
        return None, "Stop reached before entry"
    return None, None


def exit_on_bar(position, bar):
    stop, target = position["stop"], position["target"]
    # Fixed-risk backtests settle at the bracket even on gaps. Preserve the
    # gap label so the idealised fill is visible in the trade history.
    if bar.open <= stop:
        return (stop if "fixed_risk" in position else bar.open), "gap stop"
    if bar.open >= target:
        return (target if "fixed_risk" in position else bar.open), "gap target"
    if bar.low <= stop:  # The stop wins when daily OHLC cannot order both touches.
        return stop, "stop"
    # On a downward intraday fill the day's high may predate the buy. Only
    # a close back at/above target proves a later touch on that daily bar.
    intraday_pullback = (position.get("entry_type") == "pullback"
                         and bar.time == position["entry_time"] and bar.open > position["entry"])
    if (bar.close if intraday_pullback else bar.high) >= target:
        return target, "target"
    return None, None


def filled_position(order, bar, fill, equity, cash, *, fixed_risk=None):
    if fixed_risk is None:
        qty = whole_share_quantity(equity, cash, fill, order["stop"])
        if qty <= 0:
            return None
    else:
        qty = fixed_risk_quantity(fill, order["stop"], available=cash, risk=fixed_risk)
        if not qty:
            return None
    # The stop remains at the setup low. Reprice a generated bracket at the
    # actual fill; previously recorded price-only brackets keep their explicit target.
    target = order["target"]
    if fixed_risk is not None or order.get("reward_r") == REWARD_R or target is None:
        target = profit_target(fill, order["stop"])
    position = dict(signal=order["signal"], entry_time=bar.time, entry=fill,
                    entry_type=order["entry_type"], planned_entry=order["entry"],
                    stop=order["stop"], target=target, qty=qty)
    if fixed_risk is not None:
        position["fixed_risk"] = fixed_risk
    if "confirmation" in order:
        position.update(confirmation=order["confirmation"], frame=order["frame"])
    return position


def position_value(position, price):
    """Mark fractional backtest shares in cents, rounding only the final value."""
    if "fixed_risk" in position:
        distance = position["entry"] - position["stop"]
        return (price * position["fixed_risk"] / distance).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return price * position["qty"]


def position_pnl(position, price):
    return position_value(position, price) - position_value(position, position["entry"])


def closed_trade(position, bar, exit_price, reason):
    change = exit_price - position["entry"]
    return dict(**position, exit_time=bar.time, exit=exit_price, reason=reason,
                pnl=position_pnl(position, exit_price), realised_r=change / (position["entry"] - position["stop"]))


def replay(rows, min_hold=None, *, record_equity=False, fixed_risk=None):
    if min_hold is not None and min_hold < 0:
        raise ValueError("Negative holding period")
    session = pending_session = cash_skips = 0
    capital = STARTING_CASH
    unrealised = 0
    pending = position = previous = last_bar = None
    history, blocked, equity_curve = [], [], []
    for row in rows:
        bar = Candle.from_row(row)
        when = bar.timestamp
        order = order_from_row(row, bar)
        if (bar, order) == last_bar:
            continue
        if previous is not None and when <= previous:
            raise ValueError("Conflicting or out-of-order bar")
        if previous is None or when.date() != previous.date():
            session += 1
        previous, last_bar = when, (bar, order)
        if pending and (pending["entry_type"] is None or session > pending_session):
            fill, cancellation = entry_on_bar(pending, bar)
            if fill is not None:
                position = filled_position(pending, bar, fill, capital, capital, fixed_risk=fixed_risk)
                if position:
                    entry_session, exit_delay = session, 0
                    if pending["entry"] is None:
                        exit_delay = minimum_sessions() if min_hold is None else min_hold
                elif fixed_risk is not None and fill > pending["stop"]:
                    cash_skips += 1
                    cancellation = "Insufficient cash for the full position"
                else:
                    cancellation = "Invalid entry distance or insufficient cash"
            if cancellation:
                blocked.append(dict(signal=pending["signal"], time=bar.time, reason=cancellation))
            if fill is not None or cancellation:
                pending = None
        if position:
            position["sessions_held"] = session - entry_session
        if position and position["sessions_held"] >= exit_delay:
            p = position
            exit_price, reason = exit_on_bar(p, bar)
            if exit_price is not None:
                trade = closed_trade(p, bar, exit_price, reason)
                capital += trade["pnl"]
                history.append(trade)
                position = None
        if order:
            if position or pending:
                reason = "Position already open" if position else "Earlier entry still pending"
                blocked.append(dict(signal=bar.time, reason=reason))
            else:
                pending = order
                pending_session = session
        unrealised = position_pnl(position, bar.close) if position else 0
        if record_equity:
            equity_curve.append((bar.time, capital + unrealised))
    if pending and pending["entry"] is None:
        pending = (pending["stop"], pending["signal"])
    ledger = dict(equity=capital + unrealised, unrealised=unrealised, open_count=int(bool(position)),
                position=position, pending=pending, history=history, blocked=blocked,
                win_rate_pct=100 * sum(t["pnl"] > 0 for t in history) / len(history) if history else None)
    if record_equity:
        ledger["equity_curve"] = equity_curve
    if fixed_risk is not None:
        ledger["cash_skips"] = cash_skips
    return ledger


def replay_csv(source, *, symbol=None, selection=None):
    reader = csv.DictReader(source)
    if not {"time", "open", "high", "low", "close"}.issubset(reader.fieldnames or ()):
        raise ValueError("CSV needs time, open, high, low and close columns")
    if "confirmed_stop" in reader.fieldnames:
        return replay(reader)
    rows = list(reader)
    tickers = {row["symbol"].strip().upper() for row in rows if row.get("symbol", "").strip()}
    if symbol:
        tickers.add(symbol.strip().upper())
    if len(tickers) > 1:
        raise ValueError("Single-stock replay needs one consistent symbol")
    symbol = next(iter(tickers), None)
    if symbol is None and getattr(source, "name", None):
        symbol = Path(source.name).stem.upper()
    selection = selection or configured_selection()
    annotated, signals = selection.scan(rows, symbol)
    return dict(**replay(annotated), strategy=selection.version, signal_status=selection.status, signal_evidence=signals)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_file")
    parser.add_argument("--symbol", help="Ticker for raw bars (defaults to the CSV filename stem)")
    args = parser.parse_args()
    with open(args.csv_file, newline="", encoding="utf-8-sig") as source:
        print(json.dumps(replay_csv(source, symbol=args.symbol), indent=2, default=str))
