import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from dashboard import FIXTURE, scanner_page
from weekly import STRATEGY
from market_scan import evaluate, screen_limits
import time
from signal_chart import signal_detail


class SignalDashboardTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", DR1_SIGNAL_MODE="rules"))
        self.bars = [[i*86400, low, high, opening, close, 1000]
                     for i, (opening, high, low, close) in enumerate(FIXTURE[:7])]
        state, self.stamp, payload = evaluate(self.bars, 7*86400)
        self.assertEqual(state, "match")
        self.evidence = dict(json.loads(payload), strategy=STRATEGY)

    def test_price_levels_and_signal_snapshot(self):
        self.assertEqual(self.evidence["lp_time"], self.bars[1][0])
        chart = signal_detail("BKNG", self.stamp, self.evidence)
        for value in ("LP 101.00", "Sell stop 100.00", "Pullback buy limit 103.33", "Planned target 109.99",
                      "Bullish Pin", "$102.55 to $105.00", "06 Jan 1970 closed at", "$100.50, below the $101.00 LP"):
            self.assertIn(value, chart)
        self.assertEqual(chart.count("<g><title>"), 7)
        self.assertNotIn("Buy fill", chart)

    def test_previously_breached_pivot_excluded(self):
        self.bars[3][1] = 98
        self.assertEqual(evaluate(self.bars, 7*86400)[0], "clear")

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
                    ("OLD", self.stamp, json.dumps(dict(legacy, strategy="dr1-daily-v3")), "dr1-daily-v3"),
                    ("BKNG", self.stamp, json.dumps(self.evidence), STRATEGY),
                    ("MSFT", self.stamp, json.dumps(self.evidence), STRATEGY)])
                db.execute("UPDATE daily_market_scan SET market_cap=?,last_price=?,screened_at=?", (*screen_limits(), int(time.time())))
                cheap = dict(self.evidence, close="0.75")
                db.execute("INSERT INTO daily_market_scan VALUES (?,?,?,'match',?,?,?,?)",
                           ("CHEAP", self.stamp, json.dumps(cheap), *screen_limits(), int(time.time()), STRATEGY))
                db.commit()
            finally:
                db.close()
            with patch("dashboard.DB", path):
                for symbol, page in (("BKNG", scanner_page()), ("MSFT", scanner_page("MSFT"))):
                    with self.subTest(symbol=symbol):
                        self.assertIn('data-symbol="BKNG"', page)
                        self.assertIn('data-symbol="MSFT"', page)
                        self.assertIn(f'href="/?signal={symbol}" aria-current="true"', page)
                        self.assertIn(f"<h2>{symbol}</h2>", page)
                        self.assertIn('<svg class="candles"', page)
                        self.assertNotIn("Market cap ≥", page)
                        self.assertNotIn("Share price ≥", page)
                self.assertIn("Signal unavailable", scanner_page("AAPL"))
                self.assertIn("Signal unavailable", scanner_page("OLD"))
                selected = scanner_page("BKNG")
                self.assertIn("<h2>BKNG</h2>", selected)
                self.assertIn("LP 101.00", selected)
                self.assertIn("Signal unavailable", scanner_page("ABSENT"))
                self.assertIn("Signal unavailable", scanner_page("CHEAP"))
                self.assertNotIn("Paper trade history", selected)

    def test_expired_screen_shows_its_own_shortlist_until_a_new_screen_arrives(self):
        now = 20*86400
        last_screen = now - 3*86400
        cap, price = screen_limits()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"market.sqlite3"
            with (closing(sqlite3.connect(path)) as db, patch("dashboard.DB", path),
                  patch("dashboard.time.time", return_value=now)):
                db.execute("CREATE TABLE daily_market_scan(symbol,bar,evidence,state,market_cap,last_price,screened_at,strategy)")
                db.executemany("INSERT INTO daily_market_scan VALUES (?,?,?,'match',?,?,?,?)", [
                    (symbol, self.stamp, json.dumps(self.evidence), value, price, screened, STRATEGY)
                    for symbol, value, screened in (("BKNG", cap, last_screen), ("MSFT", cap, last_screen),
                                                    ("SMALL", cap-1, last_screen), ("OLDER", cap, last_screen-1))])
                db.commit()
                for selected, expected in ((None, "BKNG"), ("MSFT", "MSFT"), ("DELISTED", "BKNG")):
                    page = scanner_page(selected)
                    self.assertIn("Saved shortlist", page)
                    self.assertIn("18 Jan 1970 at 00:00 UTC", page)
                    self.assertIn(f"<h2>{expected}</h2>", page)
                    self.assertIn('<svg class="candles"', page)
                    self.assertNotIn('data-symbol="SMALL"', page)
                    self.assertNotIn('data-symbol="OLDER"', page)
                db.execute("UPDATE daily_market_scan SET screened_at=?,state='clear',evidence=NULL WHERE symbol='BKNG'", (now,))
                db.commit()
                page = scanner_page()
                self.assertIn("No matching signals yet", page)
                self.assertNotIn("Saved shortlist", page)
                self.assertNotIn('data-symbol="MSFT"', page)
