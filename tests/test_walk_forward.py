import unittest
from datetime import date, timedelta

from dashboard import FIXTURE
from review_cases import _daily_bars, stamp
from signal_selection import RULES, session_date
from strategy_review import ENTRY_RULES, backtest, portfolio_backtest


# Same confirmation and fill as the walkthrough, followed by a stop on the next bar.
STOPPED = FIXTURE[:8] + [(104, 105, 99, 101)] + FIXTURE[9:]


class WalkForwardTests(unittest.TestCase):
    def test_staggered_symbols_keep_trading_after_each_exit_until_the_cutoff(self):
        candles = {
            "BBB": [FIXTURE[0]] + STOPPED + FIXTURE * 2,
            "AAA": FIXTURE + STOPPED + FIXTURE,
        }
        start, end = date(2025, 3, 11), date(2025, 4, 11)
        stocks = {symbol: backtest(_daily_bars(rows), start, end, "daily",
                                   selection=RULES, include_sessions=True)
                  for symbol, rows in candles.items()}
        result = portfolio_backtest(stocks)

        self.assertEqual([(t["symbol"], t["entry_time"], t["exit_time"], t["reason"])
                          for t in result["history"]], [
            ("AAA", "2025-03-12", "2025-03-14", "target"),
            ("BBB", "2025-03-13", "2025-03-14", "stop"),
            ("AAA", "2025-03-27", "2025-03-28", "stop"),
            ("BBB", "2025-03-28", "2025-04-01", "target"),
        ])
        # Both feeds contain later fills and exits. Neither belongs in this window.
        self.assertEqual(set(result["positions"]), {"AAA"})
        self.assertEqual(result["positions"]["AAA"]["entry_time"], end.isoformat())
        self.assertEqual(set(result["pending"]), {"BBB"})
        self.assertEqual(result["pending"]["BBB"]["signal"], end.isoformat())
        self.assertEqual([d for d, _ in result["equity_curve"]],
                         [d for d, _ in stocks["AAA"]["equity_curve"]])

    def test_future_prices_cannot_change_earlier_decisions_or_marks(self):
        # One session each Friday makes the pattern qualify on both clocks.
        start = date(2025, 1, 3)
        for mode in ENTRY_RULES:
            for rows, outcome in ((FIXTURE, "target"), (STOPPED, "stop")):
                bars = [(stamp(start + timedelta(weeks=i)), low, high, opening, close, 1000)
                        for i, (opening, high, low, close) in enumerate(rows)]
                full = backtest(bars, start, session_date(bars[-1][0]), mode, selection=RULES)
                self.assertEqual([t["reason"] for t in full["history"]], [outcome])
                for count in range(1, len(bars)):
                    with self.subTest(mode=mode, outcome=outcome, sessions=count):
                        end = session_date(bars[count - 1][0])
                        prefix = backtest(bars[:count], start, end, mode, selection=RULES)
                        self.assertEqual(prefix["equity_curve"], full["equity_curve"][:count])
                        self.assertEqual(prefix["decisions"], [
                            d for d in full["decisions"] if d["bar_date"] <= end.isoformat()])
                        self.assertEqual(prefix["history"], [
                            t for t in full["history"] if t["exit_time"] <= end.isoformat()])
