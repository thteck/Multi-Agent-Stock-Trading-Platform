"""Reusable, cash-funded DR1 simulations. The policy only sees completed sessions."""
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from dr1 import Candle
from paper import (STARTING_CASH, closed_trade, entry_on_bar, exit_on_bar, filled_position,
                   order_from_row, position_value)
from risk_agent import FIXED_RISK


FEATURES = ("bias", "weekly", "pullback", "pin", "force_strike", "mark_up",
            "stop_distance", "close_location", "cash_fraction", "drawdown")
MIN_TARGET = Decimal("1")
MAX_TARGET = Decimal("3")
CENT = Decimal(".01")


def sparse_sessions(rows):
    """Yield one stock's signal bars and all bars that might affect those orders.

    A low through the stop cancels or stops every possible fill. A close at
    the highest possible target also settles the bracket, even on an intraday
    pullback. A better fill only lowers that target. Keep overlapping setups
    independently because the policy may skip either one. Callers keep the
    complete session calendar separately so cash days still count.
    """
    possible = set()
    for row in rows:
        if not possible and not row.get("confirmed_entry"):
            continue
        yield row
        if possible:
            low, close = Decimal(str(row["low"])), Decimal(str(row["close"]))
            possible = {(stop, cap) for stop, cap in possible if low > stop and close < cap}
        if row.get("confirmed_entry"):
            entry = Decimal(str(row["confirmed_entry"]))
            stop = Decimal(str(row["confirmed_stop"]))
            possible.add((stop, entry + MAX_TARGET * (entry - stop)))


def _setup(order, bar):
    pattern = order.get("confirmation")
    distance = (order["entry"] - order["stop"]) / order["entry"]
    return (1.0, float(order.get("frame") == "weekly"), float(order["entry_type"] == "pullback"),
            float(pattern == "Bullish Pin"), float(pattern == "Bullish Force Strike"),
            float(pattern == "Mark Up"), min(1.0, 10 * float(distance)),
            float((bar.close - bar.low) / bar.span) if bar.span else 0.5)


def _decision(policy, features, order):
    risk, target = policy(features) if policy is not None else (1, 2)
    risk, target = Decimal(str(risk)), Decimal(str(target))
    if not (risk.is_finite() and target.is_finite() and 0 <= risk <= 1
            and MIN_TARGET <= target <= MAX_TARGET):
        raise ValueError("Expected risk between 0 and 1 and a target between 1R and 3R.")
    if not risk:
        return None
    entry = order["entry"]
    return dict(order, fixed_risk=risk * FIXED_RISK, reward_r=target,
                target=entry + target * (entry - order["stop"]))


class Replay:
    """Compile PortfolioBacktest.days once. Every run starts flat with fresh cash."""

    def __init__(self, days):
        if not days:
            raise ValueError("A replay needs at least one session.")
        self.dates = sorted(days)
        self._sessions = []
        for day in self.dates:
            bars, setups = {}, []
            for symbol, row in days[day]:
                bar = Candle.from_row(row)
                bars[symbol] = bar
                if row.get("confirmed_entry"):
                    order = order_from_row(row, bar)
                    setups.append((symbol, order, _setup(order, bar)))
            self._sessions.append((date.fromisoformat(day).toordinal(), bars, sorted(setups)))

    def run(self, policy=None, cost_bps=5.0, *, ledger=False):
        """Charge each executed side in cents. Backtests can also retain the trade ledger.

        The ledger reports P&L after fees and realised R from the actual price move.
        Training keeps only the curve and counts.
        """
        rate = Decimal(str(cost_bps)) / 10000
        if not rate.is_finite() or not 0 <= rate < 1:
            raise ValueError("Trading cost must be in [0, 10000) basis points.")

        def cost(value):
            return (value * rate).quantize(CENT, rounding=ROUND_HALF_UP)

        cash = equity = peak = STARTING_CASH
        pending, positions, marks, last = {}, {}, {}, {}
        curve = []
        fills = closed = 0
        if ledger:
            history, blocked = [], []
            fees = Decimal(0)
            cash_skips = 0
        for day, bars, setups in self._sessions:
            # Match portfolio.replay_days priority. Today's sales cannot fund today's buys.
            due = pending.keys() & bars.keys()
            for symbol in sorted(due, key=lambda s: (pending[s]["signal"], s)):
                if day - last[symbol] > 7:
                    continue  # Freeze outstanding orders and marks across gaps, as DR1 does.
                last[symbol] = day
                order, bar = pending[symbol], bars[symbol]
                fill, cancel = entry_on_bar(order, bar)
                if fill is not None or cancel:
                    del pending[symbol]
                if fill is None:
                    if ledger and cancel:
                        blocked.append(dict(symbol=symbol, signal=order["signal"], time=bar.time, reason=cancel))
                    continue
                position = filled_position(order, bar, fill, equity, cash, fixed_risk=order["fixed_risk"])
                if position is not None:
                    value = position_value(position, fill)
                    fee = cost(value)
                    debit = value + fee
                if position is None or debit > cash:
                    if ledger:
                        cash_skips += 1
                        blocked.append(dict(symbol=symbol, signal=order["signal"], time=bar.time,
                                            reason="Insufficient cash for the full position and fees"))
                    continue
                cash -= debit
                fills += 1
                position["target"] = fill + order["reward_r"] * (fill - position["stop"])
                if ledger:
                    fees += fee
                    position.update(symbol=symbol, sessions_held=0, fees=fee)
                positions[symbol] = position

            active = positions.keys() & bars.keys()
            for symbol in sorted(active) if ledger else active:
                if day - last[symbol] > 7:
                    continue
                last[symbol] = day
                position, bar = positions[symbol], bars[symbol]
                if ledger and position["entry_time"] != bar.time:
                    position["sessions_held"] += 1
                price, reason = exit_on_bar(position, bar)
                if price is None:
                    marks[symbol] = position_value(position, bar.close)
                else:
                    value = position_value(position, price)
                    fee = cost(value)
                    cash += value - fee
                    closed += 1
                    if ledger:
                        fees += fee
                        trade = closed_trade(position, bar, price, reason)
                        trade["fees"] += fee
                        trade["pnl"] -= trade["fees"]
                        history.append(trade)
                    del positions[symbol]
                    marks.pop(symbol, None)

            equity = cash + sum(marks.values())
            peak = max(peak, equity)
            curve.append(equity if ledger else float(equity))
            # Decide after the close. A new order can first fill on a later bar.
            for symbol, order, setup in setups:
                if symbol in pending or symbol in positions:
                    if ledger:
                        reason = "Position already open" if symbol in positions else "Earlier entry still pending"
                        blocked.append(dict(symbol=symbol, signal=order["signal"], reason=reason))
                    continue
                features = setup + (float(cash / equity) if equity else 0.0,
                                    min(1.0, 5 * float(1 - equity / peak)))
                decision = _decision(policy, features, order)
                if decision:
                    pending[symbol] = decision
                    last[symbol] = day
                elif ledger:
                    blocked.append(dict(symbol=symbol, signal=order["signal"], reason="Skipped by the backtesting policy"))
        if not ledger:
            return dict(curve=curve, fills=fills, closed=closed)
        for symbol, position in positions.items():
            basis = position_value(position, position["entry"]) + position["fees"]
            position["unrealised"] = marks[symbol] - basis
        return dict(cash=cash, equity=equity, equity_curve=list(zip(self.dates, curve)), fees=fees,
                    pending=pending, positions=positions, history=history, blocked=blocked, cash_skips=cash_skips,
                    open_count=len(positions), unrealised=sum(p["unrealised"] for p in positions.values()),
                    win_rate_pct=100 * sum(t["pnl"] > 0 for t in history) / closed if closed else None)
