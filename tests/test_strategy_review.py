import unittest
from decimal import Decimal

from dashboard import FIXTURE
from signal_selection import RULES, SignalSelection, session_date
from strategy_review import backtest, compare, DAY


def fixture():
    # One session per week lets the same deterministic pattern test both clocks.
    return [((8 + 7 * i) * DAY, low, high, opening, close, 100)
            for i, (opening, high, low, close) in enumerate(FIXTURE)]


def review(bars, now):
    return compare("TEST", bars, now, RULES)


class StrategyReviewTests(unittest.TestCase):
    def test_backtest_keeps_review_signals_and_fills_but_sizes_to_a_full_risk_unit(self):
        bars = fixture()
        reference = review(bars, bars[-1][0] + DAY)["ledgers"]
        for mode, expected in reference.items():
            with self.subTest(mode=mode):
                result = backtest(bars, session_date(bars[0][0]), session_date(bars[-1][0]),
                                  mode, selection=RULES)
                trade, = expected["history"]
                self.assertEqual((trade["qty"], trade["pnl"], expected["equity"]), (300, 1998, 101998))
                sized = dict(trade, qty=1000 / Decimal("3.33"), pnl=2000, fixed_risk=1000)
                self.assertEqual({key: result[key] for key in expected}, dict(expected, history=[sized], equity=102000))
                self.assertEqual(result["equity_curve"][-1][1], 102000)

    def test_concurrent_confirmations_create_one_tagged_bracket(self):
        bars = fixture()
        friday = bars[6][0]
        early = review(bars, friday + DAY - 1)
        self.assertEqual(early["ledgers"]["combined"]["decisions"], [])
        result = review(bars, friday + DAY)
        evidence = result["evidence"]
        self.assertEqual(evidence["daily"]["status"], "Triggered")
        self.assertEqual(evidence["weekly"]["status"], "Triggered")
        self.assertEqual(evidence["decision"]["action"], "Queue")
        for ledger in result["ledgers"].values():
            self.assertIsNotNone(ledger["pending"])
            self.assertEqual(ledger["open_count"], 0)
            self.assertEqual(len(ledger["decisions"]), 1)
        later = review(bars, bars[-1][0] + DAY)["ledgers"]
        self.assertEqual(later["daily"]["equity"], later["combined"]["equity"])
        trade, = later["combined"]["history"]
        self.assertEqual(trade["strategies"], ["daily", "weekly"])
        self.assertGreater(trade["entry_time"], trade["available_date"])

    def test_friday_cannot_retroactively_confirm_wednesday(self):
        bars = fixture()[:7]
        friday = bars[-1][0]
        bars[-1] = (friday - 2 * DAY, *bars[-1][1:])
        bars.append((friday, 103, 104, 103.75, 103.75, 100))
        early = review(bars, friday - DAY)
        self.assertEqual(early["evidence"]["weekly"]["current_week_status"], "Waiting for close")
        self.assertEqual(early["ledgers"]["confirmed"]["decisions"][0]["action"], "Skip")
        later = review(bars, friday + DAY)
        self.assertEqual(later["evidence"]["weekly"]["status"], "Triggered")
        self.assertEqual(later["ledgers"]["confirmed"]["decisions"], early["ledgers"]["confirmed"]["decisions"])
        self.assertIsNone(later["ledgers"]["confirmed"]["pending"])
        self.assertEqual(later["evidence"]["decision"]["action"], "Skip")
        self.assertIsNotNone(later["ledgers"]["weekly"]["pending"])

    def test_short_week_still_waits_for_saturday(self):
        bars = fixture()[:7]
        friday = bars[-1][0]
        bars[-1] = (friday - DAY, *bars[-1][1:])
        self.assertIsNone(review(bars, friday)["ledgers"]["weekly"]["pending"])
        later = review(bars, friday + DAY)
        self.assertEqual(later["evidence"]["decision"]["action"], "Skip")
        self.assertEqual(later["ledgers"]["combined"]["pending"]["strategies"], ["daily"])
        self.assertIsNotNone(later["ledgers"]["weekly"]["pending"])

    def test_missing_stale_and_incompatible(self):
        for bars in ([], fixture()[:7]):
            evidence = review(bars, 100 * DAY)["evidence"]
            for strategy in ("daily", "weekly"):
                self.assertEqual(evidence[strategy]["status"], "Data unavailable")
                self.assertIsNone(evidence[strategy]["signal"])
            self.assertEqual(evidence["decision"]["action"], "No entry")
        with self.assertRaises(ValueError):
            compare("TEST", [], 100 * DAY, SignalSelection("rl", "paused"))

    def test_ambiguous_sessions_are_rejected(self):
        bars = fixture()
        weekend = (bars[0][0] + DAY, *bars[0][1:])
        for invalid in ([weekend], [bars[0], bars[0]], bars[:2][::-1], bars[:3:2]):
            with self.assertRaises(ValueError):
                review(invalid, bars[-1][0] + DAY)

    def test_history_survives_rolling_weekly_cutoff(self):
        bars = fixture()
        before = review(bars, bars[-1][0] + DAY)["ledgers"]["weekly"]
        for _ in range(53):
            bars.append((bars[-1][0] + 7 * DAY, 113, 115, 114, 114, 100))
        after = review(bars, bars[-1][0] + DAY)["ledgers"]["weekly"]
        self.assertEqual(after["history"], before["history"])
        self.assertEqual(after["decisions"], before["decisions"])
