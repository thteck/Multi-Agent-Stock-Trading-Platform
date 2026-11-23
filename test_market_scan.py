import unittest

from market_scan import evaluate


class ScanTests(unittest.TestCase):
    def test_latest_completed_match(self):
        bars = [[60*i, 99, 102, 100, 101, 1] for i in range(5)]
        bars += [[300, 98, 102, 100, 101, 1], [360, 99, 100, 99, 100, 1]]
        state, stamp, evidence = evaluate(bars, 365)
        self.assertEqual((state, stamp), ("match", 300))
        self.assertIn('"support": "99"', evidence)
        self.assertEqual(evaluate(bars[1:],365)[0], "insufficient")
        self.assertEqual(evaluate(bars,425)[0], "clear")
