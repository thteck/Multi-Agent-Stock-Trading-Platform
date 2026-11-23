import sqlite3
import unittest

from monitor import collect


class MonitorTests(unittest.TestCase):
    def test_completed_only_and_restart(self):
        with sqlite3.connect(":memory:") as db:
            rows = [[172800, 1, 4, 2, 3, 1], [86400, 2, 5, 3, 4, 1]]
            for _ in range(2):
                status = collect(db, "AAPL", rows, 172805)
            self.assertEqual(status["close"], 4)
            self.assertEqual(status["status"], "completed")
            self.assertEqual(db.execute("SELECT count(*) FROM daily_candles").fetchone()[0], 1)
            self.assertEqual(collect(db, "AAPL", rows, 259210)["close"], 3)
