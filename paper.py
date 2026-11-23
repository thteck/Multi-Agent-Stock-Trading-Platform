"""Replay one instrument, one completed bar at a time, from annotated CSV."""
import argparse
import csv
import json
import os
from datetime import datetime
from decimal import Decimal


def minimum_sessions():
    value = int(os.environ.get("DR1_MIN_HOLD_SESSIONS", "3"))
    if value < 1:
        raise ValueError("DR1_MIN_HOLD_SESSIONS must be positive")
    return value


def replay(rows, min_hold=None):
    min_hold = minimum_sessions() if min_hold is None else min_hold
    if min_hold < 0:
        raise ValueError("Negative holding period")
    session = 0
    capital = Decimal("100000")
    pending = position = previous = last_bar = None
    history, blocked = [], []
    for row in rows:
        when = datetime.fromisoformat(row["time"])
        prices = tuple(Decimal(row[key]) for key in ("open", "high", "low", "close"))
        if any(not price.is_finite() or price <= 0 for price in prices):
            raise ValueError("Prices must be finite and positive")
        opening, high, low, close = prices
        if not low <= min(opening, close) <= max(opening, close) <= high:
            raise ValueError("Invalid OHLC range")
        stop = Decimal(row["confirmed_stop"]) if row["confirmed_stop"] else None
        if stop is not None and (not stop.is_finite() or not 0 < stop < close):
            raise ValueError("A confirmed long signal needs a positive stop below close")
        bar = (when, prices, stop)
        if bar == last_bar:
            continue
        if previous is not None and when <= previous:
            raise ValueError("Conflicting or out-of-order bar")
        if previous is None or when.date() != previous.date():
            session += 1
        previous, last_bar = when, bar
        if pending:
            protection, signal_time = pending
            pending = None
            distance = opening - protection
            qty = min(int(capital * Decimal(".01") / distance),
                      int(capital / opening)) if distance > 0 else 0
            if qty > 0:
                position = dict(signal=signal_time, entry_time=row["time"], entry=opening,
                                stop=protection, target=opening + 2 * distance, qty=qty)
                entry_session = session
            else:
                blocked.append(dict(signal=signal_time, reason="Invalid entry distance or insufficient cash"))
        if position:
            position["sessions_held"] = session - entry_session
        if position and position["sessions_held"] >= min_hold:
            p = position
            exit_price = reason = None
            if opening <= p["stop"] or opening >= p["target"]:
                exit_price, reason = opening, "gap stop" if opening <= p["stop"] else "gap target"
            elif low <= p["stop"]:
                exit_price, reason = p["stop"], "stop"
            elif high >= p["target"]:
                exit_price, reason = p["target"], "target"
            if exit_price is not None:
                change = exit_price - p["entry"]
                pnl = change * p["qty"]
                capital += pnl
                history.append(dict(**p, exit_time=row["time"], exit=exit_price, reason=reason,
                                    pnl=pnl, realised_r=change / (p["entry"] - p["stop"])))
                position = None
        if stop is not None:
            if position:
                blocked.append(dict(signal=row["time"], reason="Position already open"))
            else:
                pending = (stop, row["time"])
    unrealised = (close - position["entry"]) * position["qty"] if position else 0
    return dict(equity=capital + unrealised, unrealised=unrealised, open_count=int(bool(position)),
                position=position, pending=pending, history=history, blocked=blocked,
                win_rate_pct=100 * sum(t["pnl"] > 0 for t in history) / len(history) if history else None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_file")
    args = parser.parse_args()
    with open(args.csv_file, newline="", encoding="utf-8-sig") as source:
        print(json.dumps(replay(csv.DictReader(source)), indent=2, default=str))
