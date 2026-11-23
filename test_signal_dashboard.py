import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from dashboard import scanner_page
from market_scan import evaluate, screen_limits
import time
from signal_chart import left_precedence, signal_detail


class SignalDashboardTests(unittest.TestCase):
    def setUp(self):
        self.bars = [[i*86400, low, 110, 103, 105, 1000]
                     for i, low in enumerate([103, 100, 102, 103, 102, 99])]
        state, self.stamp, payload = evaluate(self.bars, 6*86400)
        self.assertEqual(state, "match")
        self.evidence = json.loads(payload)

    def test_price_levels_and_signal_snapshot(self):
        self.assertEqual(left_precedence(self.evidence["candles"]), 1)
        chart = signal_detail("BKNG", self.stamp, self.evidence)
        for value in ("LP 100.00", "Stop loss 99.00", "Target · 2R 117.00"):
            self.assertIn(value, chart)
        self.assertEqual(chart.count("<g><title>"), 6)

    def test_previously_breached_pivot_excluded(self):
        self.bars[3][1] = 98
        self.assertIsNone(left_precedence(self.bars))

    def test_explicit_selection_and_legacy_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"market.sqlite3"
            db = sqlite3.connect(path)
            try:
                db.execute("CREATE TABLE daily_market_scan(symbol,bar,evidence,state,market_cap,last_price,screened_at)")
                legacy = dict(self.evidence)
                del legacy["candles"]
                db.executemany("INSERT INTO daily_market_scan(symbol,bar,evidence,state) VALUES (?,?,?,'match')", [
                    ("AAPL", self.stamp, json.dumps(legacy)),
                    ("BKNG", self.stamp, json.dumps(self.evidence))])
                db.execute("UPDATE daily_market_scan SET market_cap=?,last_price=?,screened_at=?", (*screen_limits(), int(time.time())))
                cheap = dict(self.evidence, close="0.75")
                db.execute("INSERT INTO daily_market_scan VALUES (?,?,?,'match',?,?,?)",
                           ("CHEAP", self.stamp, json.dumps(cheap), *screen_limits(), int(time.time())))
                db.commit()
            finally:
                db.close()
            with patch("dashboard.DB", path):
                self.assertIn("Waiting for this signal", scanner_page())
                selected = scanner_page("BKNG")
                self.assertIn("<h2>BKNG</h2>", selected)
                self.assertIn("LP 100.00", selected)
                self.assertIn("Signal unavailable", scanner_page("ABSENT"))
                self.assertIn("Signal unavailable", scanner_page("CHEAP"))
                self.assertNotIn("Paper trade history", selected)
