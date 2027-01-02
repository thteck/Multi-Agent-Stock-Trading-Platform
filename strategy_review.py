"""Point-in-time DR1 comparisons and portfolio replays. No broker or model access."""
from collections import deque
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from statistics import mean, stdev

import dr1
import paper
import weekly
from langfuse_trace import call_tool, observe
from learning_context import load_context
from learning_features import Market, annotate
from learning_replay import Replay, sparse_sessions
from portfolio import replay_days
from risk_agent import FIXED_RISK as BACKTEST_RISK
from signal_selection import configured_selection, RULES


DAY = weekly.DAY
ENTRY_RULES = dict(daily="Daily DR1", weekly="Weekly DR1", combined="Either signal",
                   confirmed="Daily with weekly confirmation")


def _date(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).date().isoformat()


def _saturday(stamp):
    """Most recent Saturday midnight UTC, including today."""
    return (weekly.monday(stamp + 2 * DAY) - 2) * DAY


def _rows(bars):
    return [dict(row, time=_date(row["time"])) for row in weekly.price_rows(bars)]


def _snapshot(version, rows, available=None, signal=None):
    # Five base bars, then a low closing below support and a reclaim.
    enough = len(rows) >= dr1.BASE_BARS + 2
    return dict(strategy=version,
                status="Triggered" if signal else ("No signal" if enough else "Data unavailable"),
                bar_date=rows[-1]["time"] if rows else None,
                close=rows[-1]["close"] if rows else None,
                available_date=_date(available) if rows else None, signal=signal)


def instructions(rows, events, mode):
    """Build the point-in-time instructions shared by backtesting and offline learning."""
    decisions, scheduled = [], {}
    for available, group in sorted(events.items()):
        signals = {k: v for k, v in group.items()
                   if mode == "combined" or k == mode or (mode == "confirmed" and k == "daily")}
        if not signals:
            continue
        source = "daily" if "daily" in signals else "weekly"
        signal = signals[source]
        # Earlier signals can confirm a daily setup, but cannot queue a warm-up trade.
        if signal["time"] < rows[0]["time"]:
            continue
        reason = f"The {source} DR1 confirmation qualifies for a simulated bracket."
        action = "Queue"
        if mode == "combined" and len(signals) == 2:
            reason = "Both triggered together. Use the daily bracket once."
        if mode == "confirmed":
            confirmation = events.get(_saturday(available), {}).get("weekly")
            if confirmation:
                signals["weekly"] = confirmation
                reason = "Daily triggered and the latest completed week also triggered."
            else:
                action, reason = "Skip", "Daily requires a trigger in the latest completed week."
        bar_date = signal["time"]
        decision = dict(available_date=_date(available), bar_date=bar_date, strategies=list(signals),
                        signals=signals, action=action, reason=reason)
        decisions.append(decision)
        if action == "Queue":
            # Holiday week: daily can be available a day before weekly even
            # though both refer to Thursday. No tradable session intervenes.
            if bar_date in scheduled:
                decision.update(action="Skip", reason="An earlier daily signal has priority on this bar.")
            else:
                scheduled[bar_date] = decision

    annotated = []
    for row in rows:
        decision = scheduled.get(row["time"])
        if decision:
            frame = decision["strategies"][0]
            signal = decision["signals"][frame]
            bracket = {"confirmed_" + k: signal[k] for k in
                       ("entry_type", "entry", "stop", "target", "entry_floor", "reward_r")}
            row = dict(row, confirmed_pattern=signal["confirmation"], confirmed_frame=frame, **bracket)
        annotated.append(row)
    return annotated, decisions, scheduled


def _historical_context(policy):
    """Verify the frozen snapshot once per policy shared by the stock replays."""
    key = (getattr(policy, "execution", None) or {}).get("context_id")
    if key is None:
        return None
    root = getattr(policy, "context_root", Path(__file__).resolve().parent / ".learning")
    cache = getattr(policy, "_context_cache", ())
    if cache[:2] != (key, root):
        policy._context_cache = (key, root, load_context(key, root))
    return policy._context_cache[2]


def _ledger(rows, events, mode, *, backtesting=False, include_sessions=False,
            symbol=None, policy=None, cost_bps=0, context_bars=None):
    """Overlay brackets on daily bars. replay() tests a bracket from the NEXT session."""
    annotated, decisions, scheduled = instructions(rows, events, mode)
    if policy is None:
        ledger = paper.replay(annotated, record_equity=backtesting,
                              fixed_risk=BACKTEST_RISK if backtesting else None)
    else:
        # An independent replay knows the stock's own history. Cross-sectional
        # inputs remain neutral until the portfolio has collected all symbols.
        context = _historical_context(policy)
        profile = annotate(annotated, context_bars) if context_bars is not None else []
        days = {row["time"]: [(symbol, row)] for row in annotated}
        benchmark = None
        if context:
            market = Market(context)
            market.add(profile, symbol)
            market.apply(days)
            benchmark = market.benchmark_returns()
        ledger = Replay(days, benchmark=benchmark).run(policy, cost_bps, ledger=True)
        ledger["position"] = ledger.pop("positions").get(symbol)
        ledger["pending"] = ledger["pending"].get(symbol)
        if include_sessions and context_bars is not None:
            ledger["market_profile"] = profile
    if include_sessions:
        # Replay the original instructions against shared cash, including unfilled orders.
        ledger["sessions"] = annotated
    for blocked in ledger["blocked"]:
        # A later cancellation is not known on the decision date.
        if "time" not in blocked:
            scheduled[blocked["signal"]].update(action="Skip", reason=blocked["reason"])
    for trade in [*ledger["history"], ledger["position"], ledger["pending"]]:
        if trade:
            origin = scheduled[trade["signal"]]
            trade.update(strategies=origin["strategies"], available_date=origin["available_date"])
    return dict(ledger, decisions=decisions)


def _weekly_history(daily, now, events, first_release=None):
    week = _snapshot(weekly.STRATEGY, [])
    # Aggregate once, then use only the trailing year known at each Saturday.
    # A new scan is needed as old pivots fall out of the 52-week window.
    history = deque(maxlen=weekly.WEEKS)
    for release, candle in weekly.released_weeks(daily, now):
        history.append(candle)
        if first_release is not None and release < first_release:
            continue
        bars, signals = dr1.scan(_rows(history))
        signal = None
        if signals and signals[-1]["time"] == bars[-1]["time"]:
            signal = dict(signals[-1], strategy=weekly.STRATEGY)
            events.setdefault(release, {})["weekly"] = signal
        week = _snapshot(weekly.STRATEGY, bars, release, signal)
    return week


def _signal_history(daily, now, selection, *, mode=None, first_release=None):
    if (selection or configured_selection()) != RULES:
        raise ValueError("Daily and weekly comparison requires DR1 rules mode.")
    daily = [b for b in daily if b[0] // DAY < now // DAY]
    for i, bar in enumerate(daily):
        if bar[0] // DAY - weekly.monday(bar[0]) >= 5:
            raise ValueError("Expected weekday sessions")
        if i and not 0 < bar[0] // DAY - daily[i - 1][0] // DAY <= 7:
            raise ValueError("Expected continuous ordered sessions")

    with observe("Daily Analyst", "agent"):
        annotated, matches = call_tool("scan_daily", dr1.scan, _rows(daily))
    rows = [{k: v for k, v in row.items() if not k.startswith("confirmed_")} for row in annotated]
    events = {}
    availability = {row["time"]: (bar[0] // DAY + 1) * DAY for row, bar in zip(rows, daily)}
    for signal in matches:
        events[availability[signal["time"]]] = {"daily": signal}
    last = max(availability.values(), default=None)
    day = _snapshot(dr1.STRATEGY, rows, last, events.get(last, {}).get("daily"))

    if mode == "daily":
        return rows, events, day, None
    with observe("Weekly Analyst", "agent"):
        week = call_tool("scan_weekly_history", _weekly_history, daily, now, events, first_release)

    if week["available_date"] != _date(_saturday(now)):
        week.update(status="Data unavailable", signal=None)
    if last is not None and now // DAY - last // DAY >= 4:
        day.update(status="Data unavailable", signal=None)
    week["current_week_status"] = "Waiting for close" if now // DAY - weekly.monday(now) < 5 else "Closed"
    return rows, events, day, week


def compare(symbol, daily, now, selection=None):
    """Compare rules on the supplied continuous daily history through now (Unix UTC).

    Availability is inferred from the feed calendar, not actual arrival times.
    All ledgers use daily fills and independent capital. Input sessions must
    be complete and ordered, with no weekend bars or ambiguous gaps.
    """
    rows, events, day, week = _signal_history(daily, now, selection)
    with observe("Paper Simulator", "agent"):
        ledgers = {mode: call_tool("replay_" + mode, _ledger, rows, events, mode)
                   for mode in ENTRY_RULES}
    latest = max((s["available_date"] for s in (day, week) if s["available_date"]), default=None)
    decision = dict(action="No entry", reason="Neither strategy supplied a new confirmation at this check.",
                    strategies=[], available_date=latest)
    if day["status"] == week["status"] == "Data unavailable":
        decision["reason"] = "Insufficient recent completed data."
    elif ledgers["combined"]["decisions"]:
        recent = ledgers["combined"]["decisions"][-1]
        if recent["available_date"] == latest:
            decision = {k: recent[k] for k in decision}
    return dict(evidence=dict(symbol=symbol, daily=day, weekly=week, decision=decision), ledgers=ledgers)


def backtest_window(daily, start: date, end: date, mode, *, selection):
    """Compute the available daily and weekly signals once for an inclusive window."""
    if start > end:
        raise ValueError("Start date must be on or before the end date.")
    if mode not in ENTRY_RULES:
        raise ValueError("Choose a supported DR1 entry rule.")
    epoch = date(1970, 1, 1)
    until = ((end - epoch).days + 1) * DAY
    # A daily setup on day one can use the last already-completed week.
    first_release = _saturday(((start - epoch).days + 1) * DAY)
    # Keep optional dated sector metadata out of DR1's OHLCV scanner.
    prices = (bar[:6] for bar in daily)
    rows, events, _, _ = _signal_history(prices, until, selection, mode=mode, first_release=first_release)
    first = start.isoformat()
    window = [row for row in rows if row["time"] >= first]
    if not window:
        raise ValueError("No completed trading sessions in the selected period.")
    return window, events


def backtest(daily, start: date, end: date, mode="combined", *, selection=None, include_sessions=False,
             symbol=None, policy=None, cost_bps=0):
    """Replay original DR1 or an explicitly supplied frozen policy over the inclusive window."""
    context_bars = None
    if getattr(policy, "execution", None):
        # Prices may be an iterator. Both scan and indicators need the warmup.
        context_bars = daily = list(daily)
    window, events = backtest_window(daily, start, end, mode, selection=selection)
    ledger = _ledger(window, events, mode, backtesting=True, include_sessions=include_sessions,
                     symbol=symbol, policy=policy, cost_bps=cost_bps, context_bars=context_bars)
    return _performance(ledger)


class PortfolioBacktest:
    """Collect each stock's instructions, then replay one shared account in date order."""

    def __init__(self, *, policy=None, cost_bps=0):
        self.days = {}
        self.policy = policy
        self.cost_bps = cost_bps
        self.market = Market(_historical_context(policy)) if getattr(policy, "execution", None) else None

    def add(self, symbol, ledger):
        if self.policy is not None:
            # Reconsider every setup using shared cash and drawdown, including stock-level skips.
            if self.market is not None:
                self.market.add(ledger.get("market_profile", ()), symbol)
            for row in ledger["sessions"]:
                self.days.setdefault(row["time"], [])
            for row in sparse_sessions(ledger["sessions"]):
                if self.market is not None and row.get("confirmed_entry"):
                    row = row.copy()  # Keep the independent stock ledger unchanged.
                self.days[row["time"]].append((symbol, row))
            return
        # Before the first order only the calendar matters. After it we need
        # every candle, even if the independent account skipped a later entry.
        active = False
        for row in ledger["sessions"]:
            session = self.days.setdefault(row["time"], [])
            if row.get("confirmed_entry"):
                active = True
            if active:
                session.append((symbol, row))

    def replay(self):
        if not self.days:
            raise ValueError("No stocks have usable price history for this period.")
        if self.policy is not None:
            regimes = benchmark = None
            if self.market is not None:
                self.market.apply(self.days)
                regimes = self.market.regimes()
                benchmark = self.market.benchmark_returns()
            replay = Replay(self.days, regimes=regimes, benchmark=benchmark)
            return _performance(replay.run(self.policy, self.cost_bps, ledger=True))
        days = ((date.fromisoformat(day), sorted(rows)) for day, rows in sorted(self.days.items()))
        return _performance(replay_days(days, record_equity=True, fixed_risk=BACKTEST_RISK))


def portfolio_backtest(stocks):
    """Use a single balance and record one equity mark per distinct trading day."""
    portfolio = PortfolioBacktest()
    for symbol, ledger in stocks.items():
        portfolio.add(symbol, ledger)
    return portfolio.replay()


def _performance(ledger):
    previous = paper.STARTING_CASH
    returns = []
    for _, equity in ledger["equity_curve"]:
        returns.append(equity / previous - 1)
        previous = equity
    volatility = stdev(returns) if len(returns) >= 2 else 0
    ledger["sharpe"] = mean(returns) / volatility * Decimal(252).sqrt() if volatility else None
    ledger["roi"] = ledger["equity"] / paper.STARTING_CASH - 1
    ledger["realised_r"] = sum(trade["realised_r"] for trade in ledger["history"])
    return ledger
