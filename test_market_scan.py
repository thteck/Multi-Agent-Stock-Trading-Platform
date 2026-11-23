import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from market_scan import ELIGIBLE, evaluate, migrate_screen, positive_amount, refresh_screen, screen_params


class ScanTests(unittest.TestCase):
    @patch.dict("os.environ", DR1_MIN_MARKET_CAP_USD="2000000000", DR1_MIN_SHARE_PRICE_USD="10")
    def test_price_and_cap_are_independent_and_missing_data_expires(self):
        now = 1000000
        cap = 2_000_000_000
        fundamentals = {"EDGE": (cap, 10), "SMALL": (cap-1, 100), "CHEAP": (cap*2, 9.99)}
        symbols = set(fundamentals) | {"UNKNOWN"}
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE daily_market_scan(symbol TEXT PRIMARY KEY)")
            migrate_screen(db)
            refresh_screen(db, symbols, fundamentals, now)
            sql = f"SELECT symbol FROM daily_market_scan WHERE {ELIGIBLE}"
            self.assertEqual(db.execute(sql, screen_params(now)).fetchall(), [("EDGE",)])
            self.assertEqual(db.execute(sql, screen_params(now+172801)).fetchall(), [])
            del fundamentals["EDGE"]
            refresh_screen(db, symbols, fundamentals, now+86400)
            self.assertEqual(db.execute(sql, screen_params(now+86400)).fetchall(), [])
        self.assertEqual(positive_amount("$2,500.50"), 2500.50)
        for value in ("N/A", "NaN", "inf", "", None):
            self.assertIsNone(positive_amount(value))

    def test_latest_completed_match(self):
        bars = [[86400*i, 99, 102, 100, 101, 1] for i in range(5)]
        bars += [[432000, 98, 102, 100, 101, 1], [518400, 99, 100, 99, 100, 1]]
        state, stamp, evidence = evaluate(bars, 520000)
        self.assertEqual((state, stamp), ("match", 432000))
        self.assertIn('"support": "99"', evidence)
        self.assertEqual(evaluate(bars[1:],520000)[0], "insufficient")
        self.assertEqual(evaluate(bars,605000)[0], "clear")
