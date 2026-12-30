import unittest
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from agents import run
from dashboard import FIXTURE
from dr1 import Candle, bullish_bar, execution, long_plan, scan


BASE = FIXTURE[:5]
SWEEP, PIN = FIXTURE[5:7]
# With a higher pre-sweep peak, the same EXE has room for its breakout target.
BREAKOUT = [*FIXTURE[:4], (103, 115, 103, 104), *FIXTURE[5:]]


def daily_rows(candles):
    return [dict(time=(date(2026, 1, 5) + timedelta(days=i)).isoformat(),
                 open=str(o), high=str(h), low=str(l), close=str(c))
            for i, (o, h, l, c) in enumerate(candles)]


@patch.dict("os.environ", DR1_SIGNAL_MODE="rules")
class DR1Tests(unittest.TestCase):
    def test_retest_zone_and_rebound_boundaries(self):
        # Median pivot range $5, so the zone ends at $101.50 and
        # the first rebound must close at least $2.50 above LP.
        for low, close, qualifies in [(101, 103.50, True), (101.50, 104, True),
                                      (101.51, 105, False), (101.50, 103.49, False),
                                      (100.99, 104, False)]:
            with self.subTest(low=low, close=close):
                rows = daily_rows([*BASE[:2], (104,108,102,close), (106,108,low,103),
                                   BASE[4], SWEEP, PIN])
                signals = scan(rows)[1]
                self.assertEqual(bool(signals), qualifies)
                if qualifies:
                    signal, = signals
                    self.assertEqual(signal["support"], "101.00")
                    self.assertEqual(signal["lp_retest_low"], f"{low:.2f}")
                    for i, field in enumerate(("lp_time", "lp_departure_time", "lp_retest_time"), 1):
                        self.assertEqual(signal[field], rows[i]["time"])

    def test_multi_bar_retest_records_lowest_touch_without_moving_lp(self):
        rows = daily_rows([*BASE[:3], (106,108,101.50,103), (103,107,101.25,103),
                           BASE[4], SWEEP, PIN])
        signal, = scan(rows)[1]
        self.assertEqual((signal["support"], signal["lp_retest_low"], signal["lp_retest_time"]),
                         ("101.00", "101.25", rows[4]["time"]))

    def test_sweep_can_immediately_follow_a_retest_that_closes_at_lp(self):
        rows = daily_rows([*BASE[:3], (106,110,104,107), (106,108,101,101), SWEEP, PIN])
        signal, = scan(rows)[1]
        self.assertEqual((signal["lp_departure_time"], signal["lp_retest_time"], signal["sweep_time"]),
                         (rows[2]["time"], rows[4]["time"], rows[5]["time"]))

    def test_v_and_distinct_retest_required_before_sweep(self):
        for index, replacement in [
            (0, (104,107,102,103.49)),  # Shallow approach.
            (2, (104,108,102,103.49)),  # Shallow first rebound.
            (2, (104,108,101.50,106)),  # Never left the zone before retesting.
            (3, (106,108,103,103)),     # No second touch.
        ]:
            with self.subTest(replacement=replacement):
                candles = list(FIXTURE)
                candles[index] = replacement
                self.assertFalse(scan(daily_rows(candles))[1])
        for opening in (102, 104):  # Either pivot candle colour qualifies.
            candles = list(FIXTURE)
            candles[1] = (opening,106,101,103)
            self.assertEqual(len(scan(daily_rows(candles))[1]), 1)

    def test_known_entry_and_exit_with_no_repainting(self):
        rows = daily_rows(FIXTURE)
        bars, signals = scan(rows)
        self.assertEqual(len(signals), 1)
        signal = signals[0]
        self.assertEqual((signal["lp_time"], signal["peak_time"], signal["sweep_time"]),
                         (rows[1]["time"], rows[4]["time"], rows[5]["time"]))
        self.assertEqual((signal["swing_low_time"], signal["swing_low_close"], signal["time"]),
                         (rows[5]["time"], "100.50", rows[6]["time"]))
        self.assertEqual((signal["midpoint"], signal["confirmation"], signal["entry_floor"], signal["entry_ceiling"],
                          signal["entry_type"], signal["entry"], signal["stop"], signal["target"]),
                         ("105.50", "Bullish Pin", "102.55", "105.00", "pullback", "103.33", "100.00", "109.99"))
        for n in range(1, len(rows) + 1):
            self.assertEqual(scan(rows[:n]), (bars[:n], [s for s in signals if s["time"] <= rows[n-1]["time"]]))
        ledger = run(rows, "performance")["ledger"]
        trade, = ledger["history"]
        self.assertEqual((trade["entry_time"], trade["entry"], trade["exit_time"], trade["exit"]),
                         (rows[7]["time"], Decimal("103.33"), rows[9]["time"], Decimal("109.99")))
        self.assertEqual(run(rows, "performance", rows[7]["time"])["ledger"]["history"], [])

    def test_equal_lows_in_old_five_bar_proxy_do_not_establish_a_pivot(self):
        old_proxy_match = [(100, 102, 99, 101)] * 5 + [(100, 102, 98, 101)]
        self.assertEqual(scan(daily_rows(old_proxy_match))[1], [])

    def test_sideways_and_majority_are_separate_requirements(self):
        trend = [(105,107,102,104), (103,106,101,104), (104,108,102,105),
                 (106,110,101,106), (106,108,103,107)]
        self.assertEqual(scan(daily_rows([*trend, SWEEP, PIN]))[1], [])
        for lower_high in (109, 110.5):
            # X=101, Y=120. The final bounce starts below or at their midpoint.
            base = [*FIXTURE[:2], (105,120,104,106), (106,115,101,107),
                    (106,108,102,103), (103,lower_high,103,104)]
            self.assertEqual(scan(daily_rows([*base, SWEEP, PIN]))[1], [])

    def test_setup_low_must_close_strictly_below_lp_before_reclaim(self):
        for close, qualifies in [(100.99, True), (100.99999, False), (101, False), (101.01, False)]:
            with self.subTest(close=close):
                sweep = (104, 104.25, 100.01, close)
                rows = daily_rows([*BASE, sweep, PIN])
                annotated, signals = scan(rows)
                self.assertFalse(any(row["confirmed_entry"] for row in annotated[:-1]))
                self.assertEqual(bool(annotated[-1]["confirmed_entry"]), qualifies)
                self.assertEqual(len(signals), int(qualifies))
                if qualifies:
                    self.assertEqual(signals[0]["swing_low_close"], "100.99")

    def test_lower_wick_on_reclaim_disqualifies_an_earlier_close_below_lp(self):
        reclaim = (104, 104.99, 99.99, 103.75)
        rows = daily_rows([*BASE, SWEEP, reclaim, *FIXTURE[7:]])
        result = run(rows, "performance")
        self.assertEqual(result["signal_evidence"], [])
        self.assertEqual(result["ledger"]["history"], [])

    def test_wick_then_close_below_must_reach_the_actual_setup_low(self):
        wick = (104, 104.99, 100.01, 103.75)
        reclaim = (101.4, 101.6, 100.3, 101.3)
        for low, qualifies in [(99.99, True), (100.01, True), (100.02, False)]:
            with self.subTest(low=low):
                rows = daily_rows([*BASE, wick, (100.9, 101.1, low, 100.75), reclaim])
                _, signals = scan(rows)
                self.assertEqual(len(signals), int(qualifies))
                if qualifies:
                    self.assertEqual((signals[0]["swing_low_time"], signals[0]["time"]),
                                     (rows[6]["time"], rows[7]["time"]))

    def test_late_reclaim_at_lp_uses_original_sweep_low_and_expires(self):
        sweep = (100, 100.75, 99, 100)
        pause = (100, 100.50, 99.75, 100)
        pin = (101.2, 101.4, 99.5, 101)
        for pauses, expected in [(0, 2), (1, 3), (2, None), (3, None)]:
            rows = daily_rows([*BASE, sweep, *([pause] * pauses), pin])
            signals = scan(rows)[1]
            if expected is None:
                self.assertEqual(signals, [])
            else:
                signal, = signals
                self.assertEqual((signal["confirmation_bar"], signal["time"], signal["stop"]),
                                 (expected, rows[-1]["time"], "98.99"))
                self.assertEqual(signal["close"], signal["support"])

    def test_generic_green_close_and_exact_lp_touch_are_insufficient(self):
        self.assertEqual(scan(daily_rows([*BASE, SWEEP, (102, 106, 100.5, 103)]))[1], [])
        self.assertEqual(scan(daily_rows([*BASE, (104, 105, 101, 104)]))[1], [])

    def test_execution_shape_boundaries(self):
        cases = [((4,4,1,3), 3, "Bullish Pin"), ((1.5,4,1,3.5), 3, "Mark Up"),
                 ((1.5,4,1,3.5), 2, None), ((2,5,1,4), 4, "Bullish Ice Cream"),
                 ((2,2,2,2), 3, None)]
        for values, normal, expected in cases:
            with self.subTest(values=values, normal=normal):
                self.assertEqual(bullish_bar(Candle.from_row(daily_rows([values])[0]), Decimal(normal)), expected)

    def test_force_strike_recovers_inside_mother_after_inside_bar(self):
        bars = [*FIXTURE[:3], (106,122,101,107), (106,114,104.2,105),
                (104.5,106.5,99,100), (102.4,106,100.9,104.35)]
        signal, = scan(daily_rows(bars))[1]
        self.assertEqual((signal["confirmation"], signal["formation_start"], signal["formation_low"],
                          signal["formation_high"], signal["entry"]),
                         ("Bullish Force Strike", daily_rows(bars)[5]["time"], "99.00", "106.50", "106.51"))
        # The last bar is inside the preceding bar. Only the complete post-sweep
        # Force Strike can confirm this setup.
        candles = [Candle.from_row(row, on_tick=True) for row in daily_rows(bars)]
        self.assertIsNone(execution(candles, len(candles)-1))
        bars[4] = (106,123,104.2,105)  # Exceeds the mother high.
        self.assertEqual(scan(daily_rows(bars))[1], [])

    def test_worked_examples_from_risk_lesson_page_9_and_workbook(self):
        # The worksheet supplies entry/stop/target inputs. The EXE bounds here
        # are synthetic and span those inputs so both calculation paths execute.
        cases = [
            # PDF p. 9, Find Target: 47.50 + 2 * (47.50 - 43.64) = 55.22.
            ((47, "47.49", 45, 47), "43.65", "60.00", "breakout", "47.50", "55.22"),
            # PDF p. 9, Find Entry: 68.443... at 2R, rounded down on a cent grid.
            (("68.7", "68.80", "68.01", "68.7"), "68.01", "69.33", "pullback", "68.44", "69.32"),
            # PAM Risk Management!D8 with stop 98.03 and target 100.
            ((99, "99.00", "98.04", 99), "98.04", "100.00", "pullback", "98.68", "99.98"),
        ]
        for values, low, peak, kind, entry, target in cases:
            with self.subTest(entry=entry):
                candle = Candle.from_row(daily_rows([values])[0], on_tick=True)
                plan = long_plan(candle, Decimal(low), Decimal(peak))
                self.assertEqual((plan["entry_type"], plan["entry"], plan["target"]), (kind, entry, target))

    def test_cent_boundaries_do_not_sacrifice_reward_or_buy_below_midpoint(self):
        bar = Candle.from_row(daily_rows([(104,104.99,100.01,103.75)])[0], on_tick=True)
        def plan(peak):
            return long_plan(bar, bar.low, Decimal(peak))
        self.assertEqual(plan("115.00")["entry_type"], "breakout")
        self.assertEqual(plan("114.99")["entry"], "104.99")
        self.assertEqual(plan("107.50")["entry"], "102.50")
        self.assertIsNone(plan("107.49"))
        odd_cent = Candle.from_row(daily_rows([(104,105,100.01,104)])[0], on_tick=True)
        self.assertEqual(long_plan(odd_cent, odd_cent.low, Decimal(120))["entry_floor"], "102.51")

    def test_first_exe_without_room_consumes_the_setup(self):
        rows = daily_rows([*FIXTURE[:2], (104,107.3,102,106), (106,107.1,101,107),
                           (106,107.4,103,104), SWEEP, PIN, (101.9,102.2,100.05,102.10)])
        self.assertEqual(scan(rows)[1], [])

    def test_a_reclaimed_pivot_with_no_room_does_not_hide_an_eligible_one(self):
        rows = daily_rows([*BASE, (104,106,102,104), (104.5,107,103,106),
                           (105,105.5,102,104), (104.5,106,103,104), SWEEP, PIN])
        signal, = scan(rows)[1]
        self.assertEqual((signal["lp_time"], signal["entry"], signal["target"]),
                         (rows[1]["time"], "103.33", "109.99"))

    def test_target_already_reached_between_sweep_and_confirmation(self):
        sweep = (100,111,99,100)  # This high could precede the sweep low.
        pin = (101.2,101.4,99.5,101)
        def signals(intervening_high):
            return scan(daily_rows([*BASE, sweep, (100,intervening_high,100,100), pin]))[1]
        self.assertEqual(len(signals(100.75)), 1)
        self.assertEqual(signals(111), [])

    def test_inside_pin_only_cannot_confirm_a_reclaim(self):
        sweep = (104,105,99,100)
        pin = (101.2,101.4,99.5,101)
        self.assertEqual(scan(daily_rows([*BASE, sweep, pin]))[1], [])

    def test_duplicate_inputs_are_idempotent_and_conflicts_are_rejected(self):
        rows = daily_rows(FIXTURE)
        self.assertEqual(scan(rows), scan(rows[:6] + rows[5:]))
        with self.assertRaises(ValueError):
            scan(rows[:6] + [dict(rows[5], high="108")])
        with self.assertRaisesRegex(ValueError, "daily session"):
            scan(rows[:6] + [dict(rows[6], time=rows[5]["time"]+"T16:00:00")])

    def test_feed_float_noise_does_not_move_buy_or_sell_by_a_cent(self):
        bars = list(BREAKOUT)
        bars[5] = (104, 104.25, 100.009998, 100.50)
        bars[6] = (104, 104.990002, 100.11, 103.75)
        bars[8] = (104, 104.999999, 103, 104.5)
        bars[-1] = (109, 114.999998, 105, 114)
        trade, = run(daily_rows(bars), "performance")["ledger"]["history"]
        self.assertEqual((trade["entry"], trade["stop"], trade["exit"]), (105, 100, 115))

    def test_pending_entry_invalidation_and_intrabar_protection(self):
        cases = [
            ((104,104.9,101,102), "pending"), ((107,110,103,104), "Gap above entry range"),
            ((99,106,98,104), "Opened at or below stop before entry"),
            ((104,104.9,99,102), "Stop reached before entry"),
            ((104,116,99,114), "stop"), ((105,115,101,112), "target"),
        ]
        for next_bar, expected in cases:
            with self.subTest(expected=expected):
                ledger = run(daily_rows([*BREAKOUT[:7], next_bar]), "performance")["ledger"]
                if expected == "pending":
                    self.assertEqual(ledger["pending"]["entry"], 105)
                elif expected in ("stop", "target"):
                    trade, = ledger["history"]
                    self.assertEqual((trade["sessions_held"], trade["reason"]), (0, expected))
                    self.assertEqual(trade["exit"], 100 if expected == "stop" else 115)
                else:
                    self.assertFalse(ledger["history"])
                    self.assertEqual(ledger["blocked"][0]["reason"], expected)

    def test_open_position_uses_actual_gap_price(self):
        for bar, reason in [((97,99,95,98), "gap stop"), ((117,120,116,119), "gap target")]:
            trade, = run(daily_rows([*BREAKOUT[:9], bar]), "performance")["ledger"]["history"]
            self.assertEqual((trade["reason"], trade["exit"]), (reason, bar[0]))

    def test_pullback_limits_opening_gaps_and_proven_post_fill_exits(self):
        cases = [
            # Better opening price within the range. Size and realised R use that fill.
            ((102.55,110,102,108), "target", "102.55"),
            ((102.54,110,102,107), "Opened below entry range", None),
            ((110,112,103,107), "Target reached before entry", None),
            ((105,110,104,106), "Target reached before entry", None),
            ((105,109.98,104,106), "pending", None),
            # A high before a downward fill cannot be credited as a profitable exit.
            ((104,110,103,104), "open", "103.33"),
            ((104,110,103,110), "target", "103.33"),
            ((104,111,99,110), "stop", "103.33"),
        ]
        for next_bar, outcome, fill in cases:
            with self.subTest(next_bar=next_bar):
                ledger = run(daily_rows([*BASE, SWEEP, PIN, next_bar]), "performance")["ledger"]
                if outcome == "pending":
                    self.assertEqual(ledger["pending"]["entry_type"], "pullback")
                elif outcome == "open":
                    self.assertEqual(ledger["position"]["entry"], Decimal(fill))
                    self.assertEqual(ledger["history"], [])
                elif fill is None:
                    self.assertIsNone(ledger["pending"])
                    self.assertEqual(ledger["blocked"][0]["reason"], outcome)
                    self.assertEqual(ledger["history"], [])
                else:
                    trade, = ledger["history"]
                    target = Decimal(fill) + 2 * (Decimal(fill) - Decimal("100.00"))
                    self.assertEqual((trade["reason"], trade["entry"], trade["planned_entry"], trade["target"], trade["exit"]),
                                     (outcome, Decimal(fill), Decimal("103.33"), target, target if outcome == "target" else 100))
                    if fill == "102.55":
                        self.assertEqual((trade["qty"], trade["realised_r"]), (392, 2))
