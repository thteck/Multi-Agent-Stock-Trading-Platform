"""Causal market, liquidity, corporate schedule and frozen replay inputs."""
from contextlib import closing
from datetime import date
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import zlib

from learning_context import load_context, prepare_context
from learning_data import compile_days
from learning_features import MARKET_FEATURES, Market, market_vector
from learning_replay import FEATURES, Replay
from review_cases import _daily_bars, demo_bars
from strategy_review import PortfolioBacktest, RULES, backtest
from tests.test_learning_features import _day, _trend


class ContextTests(unittest.TestCase):
    start, end = date(2025, 3, 3), date(2025, 6, 1)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.file = self.root / "context.csv"

    def prepare(self, text):
        self.file.write_text(text, encoding="utf-8")
        return prepare_context(self.file, self.start, self.end, self.root)

    def test_only_schedule_known_by_close_and_same_day_spread_are_used(self):
        _, context = self.prepare(
            "date,symbol,sector,shares_outstanding,spread_bps,earnings_date,event_date\n"
            "2025-03-06,ONE,Energy,20000,,2025-03-12,\n"
            "2025-03-04,ONE,Tech,10000,4.5,2025-03-07,2025-03-10\n"
            "2025-03-05,*,,,,,2025-03-06\n"
            "2025-03-07,ONE,,,,canceled,\n")

        def at(day):
            row = dict(volume=200)
            context.apply("ONE", day, row)
            return row

        self.assertEqual(at("2025-03-03"), dict(volume=200))
        self.assertEqual(at("2025-03-04"), dict(volume=200, sector="tech", turnover=.02,
                                                spread_bps=4.5, quoted_spread=True,
                                                earnings_days=3, event_days=6))
        self.assertEqual(at("2025-03-05"), dict(volume=200, sector="tech", turnover=.02,
                                                earnings_days=2, event_days=1))
        self.assertEqual(at("2025-03-06"), dict(volume=200, sector="energy", turnover=.01,
                                                earnings_days=6, event_days=0))
        self.assertEqual(at("2025-03-07")["event_days"], 3)
        self.assertNotIn("earnings_days", at("2025-03-07"))
        self.assertNotIn("event_days", at("2025-03-11"))
        vector = dict(zip(MARKET_FEATURES, market_vector(at("2025-03-06")), strict=True))
        self.assertEqual(vector["event_proximity"], 1)
        self.assertEqual(vector["earnings_proximity"], 1 / 7)
        self.assertEqual(vector["turnover_known"], 1)
        self.assertEqual(vector["spread_known"], 0)

    def test_normalized_csv_and_sqlite_snapshots_are_equivalent_and_checked(self):
        key, _ = self.prepare("date,symbol,close,sector\n"
                              "2025-03-04,ONE,,Tech\n2025-03-04,VIX,21,\n"
                              "2026-03-04,ONE,,Energy\n")
        db_path = self.root / "market.sqlite3"
        with closing(sqlite3.connect(db_path)) as db, db:
            db.executescript("""
                CREATE TABLE market_context(date,symbol,close,sector);
                INSERT INTO market_context VALUES ('2025-03-04','^VIX',21,NULL),
                                                  ('2025-03-04','one',NULL,'TECH');
            """)
        other, _ = prepare_context(db_path, self.start, self.end, self.root)
        self.assertEqual(key, other)
        context = load_context(key, self.root)
        row = {}
        context.apply("ONE", "2025-03-04", row)
        self.assertEqual(row, dict(vix=21, sector="tech"))
        with self.assertRaisesRegex(ValueError, "identifier"):
            load_context("../data", self.root)
        with self.assertRaisesRegex(ValueError, "Missing or damaged"):
            load_context("0"*64, self.root)
        (self.root / f"context-{key}.zlib").write_bytes(zlib.compress(b"{}"))
        with self.assertRaisesRegex(ValueError, "Missing or damaged"):
            load_context(key, self.root)

    def test_invalid_or_conflicting_observations_fail_closed(self):
        for fields, body in (
                ("close", "2025-03-03,SPY,inf"), ("shares_outstanding", "2025-03-03,ONE,-10"),
                ("spread_bps", "2025-03-03,ONE,nan"), ("earnings_date", "2025-03-03,ONE,2024-03-03"),
                ("sector", "2025-03-03,ONE,Tech\n2025-03-03,ONE,Utilities"),
                ("sector", "2025-03-03,*,Any")):
            with self.subTest(body=body), self.assertRaises(ValueError):
                self.prepare(f"date,symbol,{fields}\n{body}\n")

    def test_only_existing_benchmark_history_is_used_and_current_day_is_required(self):
        self.assertEqual(prepare_context(None, self.start, self.end, self.root), (None, None))
        db_path = self.root / f"prices-{self.start}-{self.end}.sqlite3"
        bars = _trend(1)
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("CREATE TABLE bars(symbol TEXT PRIMARY KEY,payload BLOB)")
            for symbol, prices in [("SPY", bars), ("QQQ", _trend(-1)), ("^VIX", _trend(0))]:
                db.execute("INSERT INTO bars VALUES (?,?)", (symbol, zlib.compress(json.dumps(prices).encode())))
        self.assertEqual(prepare_context(None, self.start, self.end, self.root, use_cache=False), (None, None))
        _, context = prepare_context(None, self.start, self.end, self.root)
        day = _day(bars[-1])
        row = dict(momentum=.05)
        context.apply("ONE", day, row)
        self.assertAlmostEqual(row["spy_trend"], 129/109 - 1)
        self.assertAlmostEqual(row["qqq_trend"], 71/91 - 1)
        self.assertAlmostEqual(row["relative_spy"], .05 - row["spy_trend"])
        self.assertEqual(row["vix"], 100)
        self.assertAlmostEqual(context.benchmark_return(day), 129/128 - 1)
        before = {}
        context.apply("ONE", _day(bars[19]), before)
        self.assertNotIn("spy_trend", before)
        after = {}
        context.apply("ONE", self.end.isoformat(), after)
        self.assertEqual(after, {})
        _, override = self.prepare(f"date,symbol,close\n{day},^VIX,25\n")
        override.apply("ONE", day, after)
        self.assertEqual(after["vix"], 25)
        self.assertEqual(after["spy_trend"], row["spy_trend"])

    def test_missing_spy_session_never_counts_a_multi_day_return_as_one_day(self):
        _, context = self.prepare("date,symbol,close\n2025-03-03,SPY,100\n2025-03-05,SPY,108\n")
        market = Market(context)
        market.add([("2025-03-03", None), ("2025-03-04", None), ("2025-03-05", None)])
        self.assertIsNone(market.benchmark_returns()["2025-03-05"])

    def test_market_benchmarks_validate_feed_identity_and_replay_from_the_cache(self):
        payload = dict(meta=dict(symbol="SPY", instrumentType="ETF", dataGranularity="1d"),
                       timestamp=[1740960000, 1741046400], indicators=dict(quote=[dict(close=[100, 101])]))
        with patch("market_scan.read_url", return_value=json.dumps(dict(chart=dict(result=[payload])))) as feed:
            key, market = prepare_context(None, self.start, self.end, self.root, download=True)
            self.assertEqual(feed.call_count, 3)
            self.assertAlmostEqual(market.benchmark_return("2025-03-04"), .01)
            self.assertFalse(any(self.root.glob("index-QQQ*")))
            self.assertFalse(any(self.root.glob("index-^VIX*")))
            feed.reset_mock()
            offline, _ = prepare_context(None, self.start, self.end, self.root)
            self.assertEqual(key, offline)
            feed.assert_not_called()

    def test_portfolio_reconstructs_training_snapshot_and_sector_includes_quiet_peers(self):
        bars = demo_bars()
        quiet = _daily_bars([(95, 95, 95, 95)] * len(bars))
        history = [("AAA", bars), ("BBB", quiet)]
        key, context = self.prepare(
            "date,symbol,close,sector,shares_outstanding\n"
            "2025-03-03,AAA,,Tech,100000\n2025-03-03,BBB,,Tech,100000\n" +
            "".join(f"{_day(bar)},SPY,{100+i},,\n" for i, bar in enumerate(bars)))
        start, end = date(2025, 5, 1), date.fromisoformat(_day(bars[-1]))
        days, _, _ = compile_days(history, start, end, "daily", self.root, 1, context=context)
        with patch("learning_data.ProcessPoolExecutor.submit", side_effect=AssertionError):
            plain, _, _ = compile_days(history, start, end, "daily", self.root, 1)
        for day, group in days.items():
            self.assertEqual(group["_benchmark_return"], context.benchmark_return(day))
            for _, row in group.get("daily", []):
                if row.get("confirmed_entry"):
                    self.assertEqual(row["turnover"], .01)
                    self.assertAlmostEqual(row["sector_momentum"], row["momentum"]/2)
                    self.assertAlmostEqual(row["relative_sector"], row["momentum"]/2)
                    self.assertNotIn("sector_momentum", plain[day]["daily"][0][1])
        calls = []

        def policy(features):
            calls.append(dict(zip(FEATURES, features, strict=True)))
            return .5, 2.

        policy.execution = dict(max_positions=5, max_open_risk=.03, slippage_bps=2, context_id=key,
                                research=True, min_price=0, min_dollar_volume=0, max_spread_bps=0, event_buffer=1)
        policy.context_root = self.root
        Replay({d: values.get("daily", []) for d, values in days.items()}).run(policy)
        expected = calls.copy()
        self.assertTrue(expected)
        self.assertEqual(expected[0]["sector_momentum_known"], 1)
        self.assertEqual(expected[0]["spy_known"], 1)
        self.file.write_text("unrelated", encoding="utf-8")
        portfolio = PortfolioBacktest(policy=policy)
        for symbol, prices in history:
            ledger = backtest(prices, start, end, "daily", selection=RULES, symbol=symbol,
                              include_sessions=True, policy=policy)
            portfolio.add(symbol, ledger)
        calls.clear()
        portfolio.replay()
        self.assertEqual(calls, expected)
        policy.execution["context_id"] = "0"*64
        with self.assertRaisesRegex(ValueError, "Missing or damaged"):
            PortfolioBacktest(policy=policy)
