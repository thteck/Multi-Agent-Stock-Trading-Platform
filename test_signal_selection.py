import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from dashboard import FIXTURE
from dr1 import scan
from evaluate_signals import evaluate, export
from market_scan import evaluate as market_event, scan_sessions
from paper import replay
from signal_selection import configured_selection, market_selection


# Independent synthetic episodes have a favorable pullback fill or a stopped breakout.
PULLBACK = [*FIXTURE[:7], (103, 109.25, 102.9, 108)]
BREAKOUT = [*FIXTURE[:3], (106, 115, 104, 107), *FIXTURE[4:7], (105, 109, 99, 101)]


def rows(values, start):
    return [dict(time=(start + timedelta(days=i)).isoformat(), open=o, high=h, low=l, close=c)
            for i, (o, h, l, c) in enumerate(values)]


def market_bars(values, start):
    first = int(datetime.combine(start, datetime.min.time(), timezone.utc).timestamp())
    return [[first + 86400 * i, l, h, o, c, 100] for i, (o, h, l, c) in enumerate(values)]


class DeployedSignalTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        history = {"GOOD": [], "LOSS": []}
        for i in range(150):
            start = date(2000, 1, 1) + timedelta(days=20 * i)
            history["GOOD"].extend(rows(PULLBACK, start))
            history["LOSS"].extend(rows(BREAKOUT, start))
        with patch.dict("os.environ", DR1_MIN_SHARE_PRICE_USD="10"):
            cls.report = evaluate(history)
        if not cls.report["validation"]["passes"]:
            raise AssertionError(cls.report["validation"]["reasons"])
        cls.cutoff = date.fromisoformat(cls.report["validated_through"])

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.model = self.root / "test-policy.json"
        self.enterContext(patch.dict("os.environ", DR1_SIGNAL_MODE="rl", DR1_RL_MODEL=str(self.model),
                                    DR1_MIN_MARKET_CAP_USD="2000000000", DR1_MIN_SHARE_PRICE_USD="10"))

    def test_exported_policy_emits_the_next_session_and_reprices_the_fill(self):
        export(self.report, self.model)
        # The confirmation is one day after the last held-out session.
        bars = market_bars(PULLBACK, self.cutoff - timedelta(days=5))
        _, _, annotated, matches = scan_sessions(bars, bars[-1][0] + 86400, symbol="GOOD")
        signal, = matches
        self.assertEqual(signal["time"], bars[6][0])
        self.assertEqual(signal["policy_id"], configured_selection().version)
        self.assertGreater(signal["estimated_net_r"], 0)
        self.assertEqual((signal["entry"], signal["target"]), ("103.33", "109.99"))
        trade, = replay(annotated)["history"]
        self.assertEqual((trade["entry_time"], trade["entry"], trade["stop"], trade["target"], trade["realised_r"]),
                         (bars[7][0], Decimal("103.00"), Decimal("100.00"), Decimal("109.00"), 2))

    def test_symbol_cutoff_price_and_unsupported_state_clear_every_order_field(self):
        export(self.report, self.model)
        after = self.cutoff + timedelta(days=1)
        # This third-session confirmation is a structurally valid but unobserved policy state.
        slow = [*FIXTURE[:5], (100, 100.75, 99, 100), (100, 100.50, 99.75, 100),
                (101.2, 101.4, 99.5, 101)]
        cheap = [tuple(Decimal(str(v)) * Decimal(".09") for v in bar) for bar in PULLBACK]
        cases = [("untested ticker", PULLBACK, after, "OTHER", None),
                 ("confirmation on cutoff", PULLBACK, self.cutoff - timedelta(days=6), "GOOD", None),
                 ("worker price floor", PULLBACK, after, "GOOD", 104),
                 ("validated price floor", cheap, after, "GOOD", None),
                 ("negative value", BREAKOUT, after, "LOSS", None),
                 ("unsupported cell", slow, after, "GOOD", None)]
        for label, candles, start, symbol, floor in cases:
            with self.subTest(label=label):
                self.assertEqual(len(scan(rows(candles, start))[1]), 1)
                bars = market_bars(candles, start)
                _, _, annotated, matches = scan_sessions(bars, bars[-1][0] + 86400, floor, symbol=symbol)
                self.assertEqual(matches, [])
                self.assertFalse(any(v for row in annotated for k, v in row.items() if k.startswith("confirmed_")))
                ledger = replay(annotated)
                self.assertEqual((ledger["history"], ledger["position"], ledger["pending"]), ([], None, None))

    def test_missing_malformed_and_failed_artifacts_suppress_new_paper_orders(self):
        bars = market_bars(PULLBACK, self.cutoff)
        failed = dict(self.report, validation=dict(self.report["validation"], passes=False))
        bad_bound = dict(self.report, validation=dict(self.report["validation"], lower_95_mean_net_r_per_fill=-0.1))
        for raw, status in [(None, "waiting"), ("{", "failed validation"), (json.dumps(failed), "failed validation"),
                            (json.dumps(bad_bound), "failed validation")]:
            with self.subTest(status=status):
                if raw is not None:
                    self.model.write_text(raw, encoding="utf-8")
                selection = configured_selection()
                self.assertIsNone(selection.policy)
                self.assertIn(status, selection.status)
                _, _, annotated, matches = scan_sessions(bars, bars[-1][0] + 86400, symbol="GOOD")
                self.assertEqual(matches, [])
                self.assertEqual(replay(annotated)["history"], [])

    def test_cached_daily_matches_cannot_activate_weekly_or_replaced_policy(self):
        export(self.report, self.model)
        bars = market_bars(PULLBACK[:7], self.cutoff + timedelta(days=1))
        now = bars[-1][0] + 86400
        state, stamp, evidence = market_event(bars, now, symbol="GOOD")
        database = self.root / "test-market.sqlite3"
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("CREATE TABLE daily_market_scan(symbol,bar,evidence,state,market_cap,last_price,screened_at,strategy)")
            db.execute("INSERT INTO daily_market_scan VALUES (?,?,?,?,?,?,?,?)",
                       ("GOOD", stamp, evidence, state, 3e9, 104, now, configured_selection().version))
        with closing(sqlite3.connect(database)) as db:
            def cached_matches(version):
                return db.execute("SELECT symbol FROM daily_market_scan WHERE state='match' AND strategy=?",
                                  (version,)).fetchall()
            self.assertEqual(cached_matches(configured_selection().version), [("GOOD",)])
            self.assertEqual(cached_matches(market_selection().version), [])
            # A different artifact signature invalidates the legacy cached decision.
            replacement = dict(self.report, validation=dict(self.report["validation"], symbols=["LOSS"]))
            export(replacement, self.model)
            self.assertEqual(cached_matches(configured_selection().version), [])
            self.model.write_text("[]", encoding="utf-8")
            self.assertEqual(cached_matches(configured_selection().version), [])
            self.assertIn("daily RL policy is incompatible", market_selection().status)
