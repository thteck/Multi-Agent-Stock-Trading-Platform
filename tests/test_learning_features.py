"""Synthetic, point-in-time learning inputs. No quotes or learning archive required."""
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

from learning_data import compile_days, local_history
from learning_features import MARKET_FEATURES, Market, annotate, correlation, coverage, market_vector
from learning_replay import FEATURES, Replay
from review_cases import _daily_bars, demo_bars
from strategy_review import PortfolioBacktest, RULES, backtest


def _day(bar):
    return (date(1970, 1, 1) + timedelta(days=bar[0] // 86400)).isoformat()


def _trend(step):
    return _daily_bars([(x, x + 1, x - 1, x) for x in (100 + step * i for i in range(30))])


class FeatureTests(unittest.TestCase):
    def test_long_trend_warmup_prices_and_wide_stop(self):
        bars = _daily_bars([(x, x + 1, x - 1, x) for x in range(100, 330)])
        row = dict(time=_day(bars[-1]), confirmed_entry=330, confirmed_stop=165, close="329")
        annotate([row], bars)
        self.assertAlmostEqual(row["adx"], 100)
        self.assertAlmostEqual(row["macd"], 7 / 329)
        self.assertAlmostEqual(row["macd_histogram"], 0)
        self.assertAlmostEqual(row["sma_50"], 329 / 304.5 - 1)
        self.assertAlmostEqual(row["sma_200"], 329 / 229.5 - 1)
        self.assertEqual(row["gap_frequency"], 0)
        self.assertEqual(row["volatility_percentile"], 0)
        self.assertAlmostEqual(row["support_distance"], 329 / 308 - 1)
        self.assertEqual(row["resistance_distance"], 0)
        self.assertEqual(row["support_strength"], .1)
        self.assertEqual(row["avg_dollar_volume"], 318500)
        self.assertNotIn("spread_bps", row)
        vector = dict(zip(MARKET_FEATURES, market_vector(row), strict=True))
        self.assertEqual(vector["stop_fraction"], .5)
        self.assertEqual(vector["sma_200_known"], 1.)
        self.assertEqual(vector["liquidity_known"], 1.)
        self.assertEqual(vector["spread_known"], 0.)
        self.assertTrue(all(-1 <= f <= 1 for f in vector.values()))

    def test_volatility_breakout_and_estimated_spread_are_causal(self):
        closes = [100] * 150 + [103, 97] * 10 + [108]
        bars = _daily_bars([(x, x + 1, x - 1, x) for x in closes + [5, 500]])
        day = _day(bars[-3])
        setup = dict(time=day, confirmed_entry=110)
        original = setup.copy()
        annotate([setup], bars)
        annotate([original], bars[:-2])
        self.assertEqual(setup, original)
        self.assertEqual(setup["gap_frequency"], 1)
        self.assertEqual(setup["volatility_percentile"], 1)
        self.assertAlmostEqual(setup["breakout_quality"], 4 / (108 * setup["atr"]))
        self.assertGreater(setup["spread_bps"], 0)
        self.assertNotIn("quoted_spread", setup)
        self.assertNotIn("sma_200", setup)
        self.assertNotIn("turnover", setup)
        entries = [("ONE", setup), ("TWO", dict(time=day, confirmed_entry=1))]
        diagnostics = coverage({day: dict(daily=entries, combined=entries, _regime="bull")})
        self.assertEqual(diagnostics["spread_bps"], dict(known=1, total=2))
        self.assertEqual(diagnostics["quoted_spread"], dict(known=0, total=2))

    def test_warmup_and_no_future_data_in_technical_features(self):
        bars = _trend(1)
        bars[24] = (*bars[24][:5], 2000, "tech")
        day = _day(bars[24])
        row = dict(time=day, confirmed_entry=125)
        annotate([row], bars)
        self.assertEqual(row["sector"], "tech")
        self.assertEqual(row["relative_volume"], 2)
        self.assertAlmostEqual(row["atr"], 2 / 124)
        self.assertAlmostEqual(row["ma_slope"], 114.5 / 109.5 - 1)
        self.assertEqual(row["rsi"], 100)
        self.assertAlmostEqual(row["momentum"], 124 / 104 - 1)
        self.assertEqual(len(row["recent_returns"]), 20)
        self.assertEqual(max(row["recent_returns"]), day)
        self.assertAlmostEqual(row["return_1d"], 124 / 123 - 1)
        self.assertTrue(all(-1 <= f <= 1 for f in market_vector(row)))
        # Both new prices and a later sector classification must be invisible.
        original = dict(time=day, confirmed_entry=125)
        annotate([original], bars[:25] + [(*b, "other") for b in _trend(-1)[25:]])
        self.assertEqual(row, original)

    def test_missing_volume_and_short_histories_are_neutral(self):
        bars = _trend(-1)
        bars[10] = (*bars[10][:5], 0)
        first, last = (dict(time=_day(b), confirmed_entry=100) for b in (bars[0], bars[-1]))
        annotate([first, last], bars)
        self.assertEqual(market_vector(first), (0.,) * len(MARKET_FEATURES))
        self.assertEqual(last["rsi"], 0)
        self.assertNotIn("relative_volume", last)
        features = dict(zip(MARKET_FEATURES, market_vector(last), strict=True))
        self.assertEqual((features["volume_known"], features["relative_volume"]), (0., 0.))
        self.assertEqual(features["rsi"], -1)
        self.assertNotIn("sector", first)

    def test_regime_includes_symbols_without_setups_and_is_order_independent(self):
        for step, expected in ((1, "bull"), (-1, "bear"), (0, "sideways")):
            with self.subTest(step=step):
                bars = _trend(step)
                day = _day(bars[-1])
                setup = dict(time=day, confirmed_entry=100)
                first = annotate([setup], bars)
                second = annotate([dict(time=day)], _trend(step / 2))
                days = {day: [("ONE", setup)]}
                market = Market()
                market.add(first)
                market.apply(days)
                self.assertEqual(setup["regime"], "unknown")
                self.assertEqual(setup["relative_strength"], 0)
                market.add(second)
                market.apply(days)
                self.assertEqual(setup["regime"], expected)
                self.assertEqual(market.regimes()[day], expected)
                self.assertAlmostEqual(setup["relative_strength"], setup["momentum"] - setup["benchmark_trend"])
                self.assertEqual(setup["market_breadth"], float(step > 0))
                other = Market()
                other.add(second)
                other.add(first)
                result = dict(setup)
                other.apply(days)
                self.assertEqual(setup, result)

    def test_correlation_aligns_calendar_and_reports_undefined_cases(self):
        left = {f"2025-05-{i:02d}": i / 100 for i in range(1, 10)}
        right = {f"2025-05-{i:02d}": -i / 100 for i in range(4, 12)}
        self.assertAlmostEqual(correlation(left, right), -1)
        self.assertAlmostEqual(correlation(left, left), 1)
        self.assertIsNone(correlation(left, dict.fromkeys(right, .05)))
        self.assertIsNone(correlation(left, dict(list(right.items())[:4])))

    def test_volume_and_sector_preserved_for_local_daily_history(self):
        with tempfile.TemporaryDirectory() as root:
            csv_path = Path(root) / "ONE.csv"
            csv_path.write_text("date,open,high,low,close,volume,sector\n"
                                "2025-01-02,100,102,99,101,,\n"
                                "2025-01-03,101,105,99,104,2500,Tech\n")
            db_path = Path(root) / "prices.sqlite3"
            with closing(sqlite3.connect(db_path)) as db, db:
                db.executescript("""
                    CREATE TABLE daily_candles(symbol,time,open,high,low,close,volume,sector);
                    INSERT INTO daily_candles VALUES
                        ('ONE','2025-01-02',100,102,99,101,NULL,NULL),
                        ('ONE','2025-01-03',101,105,99,104,2500,'TECH');
                """)
            start, end = date(2025, 1, 2), date(2025, 1, 3)
            history = list(local_history(csv_path, start, end))
            self.assertEqual(history, list(local_history(db_path, start, end)))
            self.assertEqual(history[0][1][0][5:], (0.,))
            self.assertEqual(history[0][1][1][5:], (2500., "tech"))
            csv_path.write_text("date,open,high,low,close,volume\n2025-01-02,100,102,99,101,nan\n")
            with self.assertRaisesRegex(ValueError, "volume"):
                list(local_history(csv_path, start, end))

    def test_cache_recomputes_market_for_a_new_universe(self):
        bars = [(*b, "tech") for b in demo_bars()]
        quiet = _daily_bars([(100, 100, 100, 100)] * len(bars))
        start, end = date(2025, 5, 1), date.fromisoformat(_day(bars[-1]))
        with tempfile.TemporaryDirectory() as root:
            for_both = [("AAA", bars), ("BBB", quiet)]
            both, accepted, _ = compile_days(for_both, start, end, "search", Path(root), workers=1)
            self.assertEqual(accepted, ["AAA", "BBB"])
            with patch("learning_data.ProcessPoolExecutor.submit", side_effect=AssertionError):
                single, _, _ = compile_days(for_both[:1], start, end, "search", Path(root), workers=1)
        self.assertTrue(all(group["_regime"] != "unknown" for group in both.values()))
        self.assertTrue(all(group["_regime"] == "unknown" for group in single.values()))
        self.assertTrue(all(group["_benchmark_return"] is None for group in single.values()))
        setups = [row for group in both.values() for _, row in group.get("daily", []) if row.get("confirmed_entry")]
        self.assertTrue(setups)
        for row in setups:
            self.assertEqual(row["sector"], "tech")
            self.assertEqual(len(row["recent_returns"]), 20)
            self.assertAlmostEqual(row["benchmark_trend"], row["momentum"] / 2, places=7)
            self.assertAlmostEqual(both[row["time"]]["_benchmark_return"], row["return_1d"] / 2)
            self.assertEqual(row["regime"], both[row["time"]]["_regime"])

    def test_portfolio_backtest_reconstructs_the_training_features(self):
        bars = [(*b, "tech") for b in demo_bars()]
        history = [("AAA", bars), ("BBB", _daily_bars([(95, 95, 95, 95)] * len(bars)))]
        start, end = date(2025, 5, 1), date.fromisoformat(_day(bars[-1]))
        calls = []

        def policy(features):
            calls.append(dict(zip(FEATURES, features, strict=True)))
            return (.5 if calls[-1]["sideways_market"] else 0.), 2.

        policy.execution = dict(max_positions=5, max_open_risk=.03, slippage_bps=2)
        with tempfile.TemporaryDirectory() as root:
            days, _, _ = compile_days(history, start, end, "daily", Path(root), workers=1)
        training = Replay({d: values.get("daily", []) for d, values in days.items()}).run(policy)
        expected = calls.copy()
        self.assertTrue(expected)
        self.assertEqual(expected[0]["sector_known"], 1)
        self.assertEqual(expected[0]["sideways_market"], 1)
        portfolio = PortfolioBacktest(policy=policy, cost_bps=5)
        for symbol, daily in reversed(history):
            ledger = backtest(daily, start, end, "daily", selection=RULES,
                              symbol=symbol, include_sessions=True, policy=policy, cost_bps=5)
            self.assertEqual(ledger["history"], [])
            portfolio.add(symbol, ledger)
        calls.clear()
        shared = portfolio.replay()
        self.assertEqual(calls, expected)
        self.assertGreater(training["closed"], 0)
        self.assertEqual(training["closed"], len(shared["history"]))
        self.assertEqual(training["curve"], [float(value) for _, value in shared["equity_curve"]])
