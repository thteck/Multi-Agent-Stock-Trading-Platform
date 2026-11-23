import sqlite3
import unittest

from monitor import collect


class MonitorTests(unittest.TestCase):
    def test_completed_only_and_restart(self):
        with sqlite3.connect(":memory:") as db:
            rows = [[120, 1, 4, 2, 3, 1], [60, 2, 5, 3, 4, 1]]
            for _ in range(2):
                status = collect(db, "AAPL", rows, 125)
            self.assertEqual(status["close"], 4)
            self.assertEqual(status["status"], "live")
            self.assertEqual(db.execute("SELECT count(*) FROM candles").fetchone()[0], 1)
            self.assertEqual(collect(db, "AAPL", rows, 360)["status"], "stale")
