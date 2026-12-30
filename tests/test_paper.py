import csv
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from paper import replay, replay_csv
from dashboard import FIXTURE
from dr1 import scan
from decimal import Decimal


SAMPLE_CSV = Path(__file__).resolve().parents[1] / "sample.csv"


class PaperReplayTests(unittest.TestCase):
    def setUp(self):
        with SAMPLE_CSV.open() as source:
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

    @patch.dict("os.environ", DR1_SIGNAL_MODE="rules")
    def test_csv_selects_raw_dr1_or_original_annotated_contract(self):
        raw = StringIO("time,open,high,low,close\n" + "\n".join(
            f"2026-01-{i+1:02},{o},{h},{l},{c}" for i,(o,h,l,c) in enumerate(FIXTURE)))
        result = replay_csv(raw)
        self.assertEqual(result["signal_evidence"][0]["entry"], "103.33")
        self.assertEqual(result["history"][0]["exit"], Decimal("109.99"))
        with SAMPLE_CSV.open() as source:
            self.assertEqual(replay_csv(source), replay(self.rows))

    def test_annotated_csv_preserves_entry_type_and_earlier_breakout_format(self):
        raw = [dict(time=f"2026-01-{i+1:02}", open=o, high=h, low=l, close=c)
               for i,(o,h,l,c) in enumerate(FIXTURE)]
        annotated, _ = scan(raw)
        out = StringIO()
        writer = csv.DictWriter(out, fieldnames=annotated[0])
        writer.writeheader()
        writer.writerows(annotated)
        out.seek(0)
        self.assertEqual(replay_csv(out), replay(annotated))
        older = [dict(r) for r in annotated]
        for row in older:
            del row["confirmed_entry_type"], row["confirmed_entry_floor"]
        older[6].update(confirmed_entry="105.00", confirmed_target="115.00")
        trade, = replay(older)["history"]
        self.assertEqual((trade["entry_type"], trade["entry"], trade["exit"]), ("breakout", 105, 115))

    def test_preannotated_order_waits_until_next_session_and_requires_a_valid_floor(self):
        order = dict(time="2026-01-05T12:00", open=104, high=105, low=100.01, close=104,
                     confirmed_stop=100, confirmed_entry=103.33, confirmed_target=110,
                     confirmed_entry_floor=102.50, confirmed_entry_type="pullback")
        same_session = dict(time="2026-01-05T16:00", open=103, high=110, low=102, close=109)
        self.assertIsNotNone(replay([order, same_session])["pending"])
        trade, = replay([order, same_session, dict(same_session, time="2026-01-06T09:30")])["history"]
        self.assertEqual((trade["entry"], trade["exit"], trade["planned_entry"]), (103, 110, Decimal("103.33")))
        for floor in ("", "NaN", 99, 104):
            with self.subTest(floor=floor), self.assertRaises(ValueError):
                replay([dict(order, confirmed_entry_floor=floor)])
        with self.assertRaisesRegex(ValueError, "2R target"):
            replay([dict(order, confirmed_reward_r=2)])
