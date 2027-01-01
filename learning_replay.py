"""Reusable, cash-funded DR1 simulations. The policy only sees completed sessions."""
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from dr1 import Candle
from learning_features import MARKET_FEATURES, market_vector, correlation
from paper import (STARTING_CASH, closed_trade, entry_on_bar, exit_on_bar, filled_position,
                   order_from_row, position_value)
from risk_agent import FIXED_RISK


BASE_FEATURES = ("bias", "weekly", "pullback", "pin", "force_strike", "mark_up",
                 "stop_distance", "close_location", "cash_fraction", "drawdown")
PORTFOLIO_FEATURES = ("open_positions", "open_risk", "pending_risk", "risk_available",
                      "sector_concentration", "sector_known", "loss_streak",
                      "portfolio_correlation", "correlation_known")
FEATURES = BASE_FEATURES + MARKET_FEATURES + PORTFOLIO_FEATURES
MIN_TARGET = Decimal("1")
MAX_TARGET = Decimal("3")
CENT = Decimal(".01")


def execution_settings(settings):
    """Pin the same execution assumptions for training, selection and later replays."""
    if not settings.get("enhanced"):
        return {}
    return {key: settings[key] for key in ("max_positions", "max_open_risk", "slippage_bps")}


def _exposure(positions, pending, histories, sector, recent, losses, limit, budget):
    opened = sum(p["fixed_risk"] for p in positions.values())
    reserved = sum(p["fixed_risk"] for p in pending.values())
    matching = sum(p.get("sector") == sector for p in positions.values()) if sector else 0
    related = [c for s in positions if (c := correlation(recent, histories.get(s, {}))) is not None]
    return (len(positions) / limit, float(opened / budget), float(reserved / budget),
            float(max(0, budget - opened - reserved) / budget),
            matching / max(1, len(positions)), float(bool(sector)), min(1., losses / 5),
            sum(related) / len(related) if related else 0., float(bool(related)))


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


def _decision(choice, order):
    risk, target = choice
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

    def __init__(self, days, regimes=None):
        if not days:
            raise ValueError("A replay needs at least one session.")
        self.dates = sorted(days)
        self.regimes = [(regimes or {}).get(d, "unknown") for d in self.dates]
        self._sessions = []
        for day in self.dates:
            bars, setups, changes = {}, [], {}
            for symbol, row in days[day]:
                bar = Candle.from_row(row)
                bars[symbol] = bar
                if row.get("return_1d") is not None:
                    changes[symbol] = row["return_1d"]
                if row.get("confirmed_entry"):
                    order = order_from_row(row, bar)
                    setups.append((symbol, order, _setup(order, bar), market_vector(row),
                                   row.get("sector"), row.get("recent_returns", {})))
            self._sessions.append((date.fromisoformat(day).toordinal(), bars, sorted(setups), changes))

    def period(self, start, end):
        """Share compiled sessions across expanding windows, never account state."""
        if not 0 <= start < end <= len(self.dates):
            raise ValueError("Invalid replay period.")
        view = object.__new__(type(self))
        view.dates = self.dates[start:end]
        view.regimes = self.regimes[start:end]
        view._sessions = self._sessions[start:end]
        return view

    def run(self, policy=None, cost_bps=5.0, *, ledger=False, execution=None, observe=None):
        """Charge each executed side in cents. Backtests can also retain the trade ledger.

        The ledger reports P&L after fees and realised R from the actual price move.
        Enhanced training also collects exposure, turnover and risk diagnostics.
        """
        if execution is None:
            execution = getattr(policy, "execution", {})
        limit = execution.get("max_positions", 5)
        risk_cap = Decimal(str(execution.get("max_open_risk", .03)))
        slip = Decimal(str(execution.get("slippage_bps", 0))) / 10000
        commission = Decimal(str(cost_bps)) / 10000
        if (not commission.is_finite() or not slip.is_finite() or commission < 0 or slip < 0
                or commission + slip >= 1):
            raise ValueError("Trading cost must be in [0, 10000) basis points.")
        if type(limit) is not int or limit < 1 or not risk_cap.is_finite() or not 0 < risk_cap <= 1:
            raise ValueError("Invalid position or portfolio risk limit.")
        rate = commission + slip

        def cost(value):
            return (value * rate).quantize(CENT, rounding=ROUND_HALF_UP)

        cash = equity = peak = STARTING_CASH
        pending, positions, marks, last = {}, {}, {}, {}
        histories = {}
        losses = risk_skips = max_held = 0
        daily_risk, turnover = [], []
        on_day = getattr(policy, "on_day", None)
        curve = []
        fills = closed = 0
        if ledger:
            history, blocked = [], []
            fees = Decimal(0)
            cash_skips = 0
        for index, (day, bars, setups, changes) in enumerate(self._sessions):
            if on_day:
                on_day(index)
            stamp = self.dates[index]
            traded = Decimal(0)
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
                    if cancel:
                        histories.pop(symbol, None)
                    if ledger and cancel:
                        blocked.append(dict(symbol=symbol, signal=order["signal"], time=bar.time, reason=cancel))
                    continue
                if execution and (len(positions) >= limit or
                        sum(p["fixed_risk"] for p in positions.values()) + order["fixed_risk"] > equity * risk_cap):
                    histories.pop(symbol, None)
                    risk_skips += 1
                    if ledger:
                        blocked.append(dict(symbol=symbol, signal=order["signal"], time=stamp,
                                            reason="Portfolio risk or position limit at fill"))
                    continue
                position = filled_position(order, bar, fill, equity, cash, fixed_risk=order["fixed_risk"])
                if position is not None:
                    value = position_value(position, fill)
                    fee = cost(value)
                    debit = value + fee
                if position is None or debit > cash:
                    histories.pop(symbol, None)
                    if ledger:
                        cash_skips += 1
                        blocked.append(dict(symbol=symbol, signal=order["signal"], time=bar.time,
                                            reason="Insufficient cash for the full position and fees"))
                    continue
                cash -= debit
                if execution:
                    traded += value
                    position.update(sector=order.get("sector"), entry_debit=debit)
                fills += 1
                position["target"] = fill + order["reward_r"] * (fill - position["stop"])
                if ledger:
                    fees += fee
                    position.update(symbol=symbol, sessions_held=0, fees=fee)
                positions[symbol] = position

            max_held = max(max_held, len(positions))
            active = positions.keys() & bars.keys()
            for symbol in sorted(active) if ledger or execution else active:
                if day - last[symbol] > 7:
                    continue
                last[symbol] = day
                position, bar = positions[symbol], bars[symbol]
                if ledger and position["entry_time"] != bar.time:
                    position["sessions_held"] += 1
                price, reason = exit_on_bar(position, bar)
                if execution and reason == "gap stop":
                    price = bar.open
                if price is None:
                    marks[symbol] = position_value(position, bar.close)
                else:
                    value = position_value(position, price)
                    fee = cost(value)
                    cash += value - fee
                    if execution:
                        traded += value
                        losses = losses + 1 if value - fee < position["entry_debit"] else 0
                        histories.pop(symbol, None)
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
            if execution:
                for s, trail in histories.items():
                    if s in changes:
                        trail[stamp] = changes[s]
                        if len(trail) > 20:
                            del trail[min(trail)]
                budget = max(CENT, equity * risk_cap)
                daily_risk.append(float(sum(p["fixed_risk"] for p in positions.values()) / budget))
                turnover.append(float(traded / STARTING_CASH))
                # Within a close, stronger closes get first access to remaining capacity.
                setups = sorted(setups, key=lambda s: (-s[2][7], s[0]))
            # Decide after the close. A new order can first fill on a later bar.
            for symbol, order, setup, market, sector, recent in setups:
                if symbol in pending or symbol in positions:
                    if ledger:
                        reason = "Position already open" if symbol in positions else "Earlier entry still pending"
                        blocked.append(dict(symbol=symbol, signal=order["signal"], reason=reason))
                    continue
                features = setup + (float(cash / equity) if equity else 0.0,
                                    min(1.0, 5 * float(1 - equity / peak)))
                if execution:
                    # No learnable decision when even the smallest bracket cannot fit.
                    committed = sum(p["fixed_risk"] for p in positions.values())
                    committed += sum(p["fixed_risk"] for p in pending.values())
                    if len(positions) + len(pending) >= limit or committed + FIXED_RISK / 4 > budget:
                        risk_skips += 1
                        if ledger:
                            blocked.append(dict(symbol=symbol, signal=order["signal"],
                                                reason="No available portfolio slot or risk budget"))
                        continue
                    exposure = _exposure(positions, pending, histories, sector, recent, losses, limit, budget)
                    features += market + exposure
                else:
                    features += (0.,) * (len(FEATURES) - len(BASE_FEATURES))
                choice = policy(features) if policy is not None else (1., 2.)
                decision = _decision(choice, order)
                blocked_reason = None
                if decision and execution:
                    if committed + decision["fixed_risk"] > budget:
                        risk_skips += 1
                        blocked_reason = "Portfolio risk or position limit"
                        decision = None
                    else:
                        decision["sector"] = sector
                        histories[symbol] = dict(recent)
                if observe:
                    observe(stamp, symbol, features, choice, blocked_reason, self.regimes[index])
                if decision:
                    pending[symbol] = decision
                    last[symbol] = day
                elif ledger:
                    blocked.append(dict(symbol=symbol, signal=order["signal"],
                                        reason=blocked_reason or "Skipped by the backtesting policy"))
        if not ledger:
            result = dict(curve=curve, fills=fills, closed=closed)
            if execution:
                result.update(open_risk=daily_risk, turnover=turnover, risk_skips=risk_skips,
                              max_held=max_held, regimes=self.regimes)
            return result
        for symbol, position in positions.items():
            basis = position_value(position, position["entry"]) + position["fees"]
            position["unrealised"] = marks[symbol] - basis
        return dict(cash=cash, equity=equity, equity_curve=list(zip(self.dates, curve)), fees=fees,
                    pending=pending, positions=positions, history=history, blocked=blocked, cash_skips=cash_skips,
                    open_count=len(positions), risk_skips=risk_skips,
                    unrealised=sum(p["unrealised"] for p in positions.values()),
                    win_rate_pct=100 * sum(t["pnl"] > 0 for t in history) / closed if closed else None)
