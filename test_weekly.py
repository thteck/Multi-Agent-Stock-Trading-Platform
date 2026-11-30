import json
import unittest
from unittest.mock import patch

from dashboard import FIXTURE
from market_scan import inspect_symbol
from signal_chart import signal_detail
from signal_selection import market_selection
from weekly import DAY, STRATEGY, completed_weeks


class WeeklyStrategyTests(unittest.TestCase):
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
