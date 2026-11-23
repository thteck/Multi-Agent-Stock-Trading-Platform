import csv
import unittest
from pathlib import Path

from paper import replay


class PaperReplayTests(unittest.TestCase):
    def setUp(self):
        with Path(__file__).with_name("sample.csv").open() as source:
            self.rows = list(csv.DictReader(source))

    def test_signal_to_exit(self):
        self.assertIsNotNone(replay(self.rows[:1])["pending"])
        self.assertEqual(replay(self.rows[:2])["open_count"], 1)
        self.assertEqual(replay(self.rows[:-1])["open_count"], 1)
        result = replay(self.rows)
        self.assertEqual(result["history"][0]["sessions_held"], 3)
        self.assertEqual(result["history"][0]["realised_r"], 2)
        self.assertEqual(result["equity"], 102000)
        self.assertEqual(result["win_rate_pct"], 100)

    def test_repeat_bar(self):
        self.assertEqual(replay(self.rows), replay([self.rows[0], *self.rows]))

    def test_both_levels_touched(self):
        self.rows[-1]["low"] = "97"
        self.assertEqual(replay(self.rows)["history"][0]["realised_r"], -1)

    def test_gap_through_stop(self):
        self.rows[-1].update(open="96", low="95")
        self.assertEqual(replay(self.rows)["history"][0]["realised_r"], -2)

    def test_conflicting_timestamp(self):
        self.rows[1]["time"] = self.rows[0]["time"]
        with self.assertRaises(ValueError):
            replay(self.rows)
