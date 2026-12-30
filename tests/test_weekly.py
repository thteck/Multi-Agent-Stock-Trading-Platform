import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from dashboard import FIXTURE
from market_scan import inspect_frames, inspect_symbol
from signal_chart import signal_detail
from signal_selection import RULES, SignalSelection, market_selection
from weekly import DAY, STRATEGY, completed_weeks, released_weeks


class WeeklyStrategyTests(unittest.TestCase):
    def test_releases_wait_for_saturday_even_on_short_weeks(self):
        bars = [(4*DAY, 8, 12, 10, 11, 100), (7*DAY, 7, 13, 11, 10, 200),
                (15*DAY, 9, 15, 10, 14, 50)]
        first = (9*DAY, (7*DAY, 7, 13, 10, 10, 300))
        self.assertEqual(list(released_weeks(bars, 9*DAY - 1)), [])
        self.assertEqual(list(released_weeks(bars, 16*DAY - 1)), [first])
        self.assertEqual(list(released_weeks(iter(bars), 16*DAY)), [first, (16*DAY, bars[-1])])

    def test_all_releases_preserve_history_beyond_rolling_window(self):
        bars = [((4 + 7*i)*DAY, 8, 12, 10, 11, 100) for i in range(53)]
        now = bars[-1][0] + 5*DAY
        self.assertEqual(list(released_weeks(iter(bars), now)), [(b[0] + 5*DAY, b) for b in bars])
        self.assertEqual(completed_weeks(iter(bars), now), bars[1:])

    def test_only_validate_candles_in_requested_completed_weeks(self):
        old = (4*DAY, 8, 12, 10, 11, -1)
        first = (11*DAY, 8, 12, 10, 11, 100)
        future = ((4 + 53*7)*DAY, 8, 12, 10, 99, 100)
        now = future[0]
        self.assertEqual(completed_weeks([old, first, future], now), [first])
        with self.assertRaisesRegex(ValueError, "Invalid weekly source candle"):
            list(released_weeks([old, first], now))
        with self.assertRaisesRegex(ValueError, "Invalid weekly source candle"):
            completed_weeks([first, future], now + 5*DAY)

    def test_closed_weeks_aggregate_sessions_and_exclude_the_open_week(self):
        # 5 January 1970 is Monday. Thursday is the last session of this holiday week.
        bars = [(day*DAY, *values) for day, values in [
            (4,(8,12,10,11,100)), (5,(7,13,11,10,200)), (7,(9,15,10,14,50)),
            (11,(1,20,14,2,500))]]
        self.assertEqual(completed_weeks(bars, 8*DAY), [])
        for today in (9, 11, 14):
            self.assertEqual(completed_weeks(bars, today*DAY), [(7*DAY,7,15,10,14,350)])

    def test_worker_scans_and_draws_the_same_52_weeks(self):
        end = 4 + 60*7  # Monday after the confirmation week
        # A large, old spike and a current-week collapse must both be excluded.
        candles = [(900,999,850,910)] + [(107,109,105,107)]*52 + list(FIXTURE[:7])
        stamps = [(end-7*(len(candles)-i)+4)*DAY for i in range(len(candles))]
        candles.append((40,50,10,12))
        stamps.append(end*DAY)
        raw = dict(meta=dict(symbol="TEST", currency="USD", instrumentType="EQUITY"),
                   timestamp=stamps, indicators={"quote":[dict(zip(("open","high","low","close"),zip(*candles)),
                                                             volume=[100]*len(stamps))]})
        with (patch.dict("os.environ", DR1_SIGNAL_MODE="rules"),
              patch("market_scan.read_url", return_value=json.dumps({"chart":{"result":[raw]}})),
              patch("market_scan.time.time", return_value=(end+1)*DAY)):
            state, stamp, evidence, observed, _, _ = inspect_symbol(("TEST",0,None,True),market_selection())
        self.assertEqual(state, "match")
        signal = json.loads(evidence)
        self.assertEqual(signal["strategy"],STRATEGY)
        self.assertEqual(len(signal["candles"]),52)
        self.assertEqual(stamp,stamps[-2])
        self.assertNotIn("confirmed_entry",observed[-1])
        self.assertEqual(signal["entry"],"103.33")
        chart = signal_detail("TEST",stamp,signal)
        self.assertIn("1 year · Weekly candles",chart)
        self.assertEqual(chart.count("<g><title>"),52)
        self.assertNotIn("999.00", chart)


class DualScanTests(unittest.TestCase):
    def setUp(self):
        candles = [(107,109,105,107)]*20 + list(FIXTURE[:7])
        # One completed session per week gives both analysts the same signal.
        stamps = [(8 + 7*i)*DAY for i in range(len(candles))]
        self.friday = stamps[-1]
        self.monday = self.friday + 3*DAY
        stamps.append(self.monday)
        candles.append((40,50,10,12))
        self.average = sum(c[3] for c in candles[-21:-1]) * 100 / 20
        raw = dict(meta=dict(symbol="TEST", currency="USD", instrumentType="EQUITY",
                             regularMarketPrice=12, regularMarketTime=self.monday),
                   timestamp=stamps, indicators={"quote":[dict(zip(("open","high","low","close"),zip(*candles)),
                                                             volume=[100]*len(stamps))]})
        self.read = self.enterContext(patch("market_scan.read_url", return_value=json.dumps({"chart":{"result":[raw]}})))
        self.clock = self.enterContext(patch("market_scan.time.time", return_value=self.monday))
        self.enterContext(patch("market_scan.screen_limits", return_value=(1, 5)))
        self.selection = SignalSelection(STRATEGY, "")
        self.row = ("TEST", None, None, True)

    def test_one_fetch_separate_evidence_and_completed_liquidity(self):
        frames = inspect_frames(self.row, self.selection)
        self.read.assert_called_once()
        for frame, version in (("daily", RULES.version), ("weekly", STRATEGY)):
            state, bar, raw, _, quote, throttled = frames[frame]
            self.assertEqual((state, bar, throttled), ("match", self.friday, False))
            signal = json.loads(raw)
            self.assertEqual(signal["strategy"], version)
            self.assertEqual(signal["liquidity_sessions"], 20)
            self.assertEqual(signal["average_dollar_volume"], self.average)
            self.assertEqual([e["kind"] for e in signal["events"]], ["setup"])
            self.assertEqual(quote["quote_time"], self.monday)
        self.clock.return_value += DAY
        frames = inspect_frames(self.row, self.selection)
        self.assertEqual(frames["daily"][:3], ("clear", self.monday, None))
        self.assertEqual(frames["weekly"][:2], ("match", self.friday))
        self.assertEqual(json.loads(frames["weekly"][2])["average_dollar_volume"], self.average)

    def test_no_signals_without_eligibility_or_rules_mode(self):
        for eligible, selection in ((False, self.selection), (True, SignalSelection("inactive", ""))):
            frames = inspect_frames((*self.row[:3], eligible), selection)
            self.assertTrue(all(result[2] is None for result in frames.values()))

    def test_rate_limit_is_reported_for_both_frames(self):
        self.read.side_effect = HTTPError("", 429, "busy", {}, None)
        for result in inspect_frames(self.row, self.selection).values():
            self.assertEqual(result, ("unavailable", None, None, [], None, True))
