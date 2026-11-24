import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dashboard import FIXTURE, scanner_page
from dr1 import STRATEGY
from market_scan import evaluate, screen_limits
import time
from signal_chart import signal_detail


class SignalDashboardTests(unittest.TestCase):
    def setUp(self):
        self.bars = [[i*86400, low, high, opening, close, 1000]
                     for i, (opening, high, low, close) in enumerate(FIXTURE[:6])]
        state, self.stamp, payload = evaluate(self.bars, 6*86400)
        self.assertEqual(state, "match")
        self.evidence = json.loads(payload)

    def test_price_levels_and_signal_snapshot(self):
        self.assertEqual(self.evidence["lp_time"], self.bars[1][0])
        chart = signal_detail("BKNG", self.stamp, self.evidence)
        for value in ("LP 101.00", "Sell stop 100.00", "Pullback buy limit 103.33", "Sell target 110.00",
                      "Bullish Pin", "$102.50 to $105.00"):
            self.assertIn(value, chart)
        self.assertEqual(chart.count("<g><title>"), 6)
        self.assertNotIn("Buy fill", chart)

    def test_previously_breached_pivot_excluded(self):
        self.bars[3][1] = 98
        self.assertEqual(evaluate(self.bars, 6*86400)[0], "clear")

    def test_explicit_selection_and_legacy_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"market.sqlite3"
            db = sqlite3.connect(path)
            try:
                db.execute("CREATE TABLE daily_market_scan(symbol,bar,evidence,state,market_cap,last_price,screened_at,strategy)")
                legacy = dict(self.evidence)
                del legacy["candles"]
                legacy.pop("strategy")
                db.executemany("INSERT INTO daily_market_scan(symbol,bar,evidence,strategy,state) VALUES (?,?,?,?,'match')", [
                    ("AAPL", self.stamp, json.dumps(legacy), None),
                    ("BKNG", self.stamp, json.dumps(self.evidence), STRATEGY)])
                db.execute("UPDATE daily_market_scan SET market_cap=?,last_price=?,screened_at=?", (*screen_limits(), int(time.time())))
                cheap = dict(self.evidence, close="0.75")
                db.execute("INSERT INTO daily_market_scan VALUES (?,?,?,'match',?,?,?,?)",
                           ("CHEAP", self.stamp, json.dumps(cheap), *screen_limits(), int(time.time()), STRATEGY))
                db.commit()
            finally:
                db.close()
            with patch("dashboard.DB", path):
                self.assertIn("<h2>BKNG</h2>", scanner_page())
                self.assertIn("Signal unavailable", scanner_page("AAPL"))
                selected = scanner_page("BKNG")
                self.assertIn("<h2>BKNG</h2>", selected)
                self.assertIn("LP 101.00", selected)
                self.assertIn("Signal unavailable", scanner_page("ABSENT"))
                self.assertIn("Signal unavailable", scanner_page("CHEAP"))
                self.assertNotIn("Paper trade history", selected)
