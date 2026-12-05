import sqlite3
import unittest
from unittest.mock import patch

from monitor import collect, main


class MonitorTests(unittest.TestCase):
    def test_market_monitor_submits_by_default_with_explicit_scan_only_override(self):
        for flags, enabled in (([], True), (['--submit-paper'], True), (['--no-submit-paper'], False)):
            with (self.subTest(flags=flags), patch('sys.argv', ['monitor.py', '--once', *flags]),
                  patch('sqlite3.connect', side_effect=AssertionError('Default monitor must not open SQLite')),
                  patch('selector_monitor.run_selector', return_value=0) as run_selector):
                self.assertEqual(main(), 0)
                run_selector.assert_called_once_with("paper" if enabled else "shadow", once=True,
                                                     watchlist_only=False, max_new_orders=None)

    def test_completed_only_and_restart(self):
        with sqlite3.connect(":memory:") as db:
            rows = [[172800, 1, 4, 2, 3, 1], [86400, 2, 5, 3, 4, 1]]
            for _ in range(2):
                status = collect(db, "AAPL", rows, 172805)
            self.assertEqual(status["close"], 4)
            self.assertEqual(status["status"], "completed")
            self.assertEqual(db.execute("SELECT count(*) FROM daily_candles").fetchone()[0], 1)
            self.assertEqual(collect(db, "AAPL", rows, 259210)["close"], 3)
