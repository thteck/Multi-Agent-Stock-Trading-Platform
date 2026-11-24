import unittest
from datetime import date, timedelta
from decimal import Decimal

from agents import run
from dashboard import FIXTURE
from dr1 import Candle, bullish_bar, execution, long_plan, scan


# With a higher pre-sweep peak, the same EXE has room for its breakout target.
BREAKOUT = [*FIXTURE[:3], (106, 115, 104, 107), *FIXTURE[4:]]


def daily_rows(candles):
    return [dict(time=(date(2026, 1, 5) + timedelta(days=i)).isoformat(),
                 open=str(o), high=str(h), low=str(l), close=str(c))
            for i, (o, h, l, c) in enumerate(candles)]


class DR1Tests(unittest.TestCase):
    def test_known_entry_and_exit_with_no_repainting(self):
        rows = daily_rows(FIXTURE)
        bars, signals = scan(rows)
        self.assertEqual(len(signals), 1)
        signal = signals[0]
        self.assertEqual((signal["lp_time"], signal["peak_time"], signal["sweep_time"]),
                         (rows[1]["time"], rows[3]["time"], rows[5]["time"]))
        self.assertEqual((signal["midpoint"], signal["confirmation"], signal["entry_floor"], signal["entry_ceiling"],
                          signal["entry_type"], signal["entry"], signal["stop"], signal["target"]),
                         ("105.50", "Bullish Pin", "102.50", "105.00", "pullback", "103.33", "100.00", "110.00"))
        for n in range(1, len(rows) + 1):
            self.assertEqual(scan(rows[:n]), (bars[:n], [s for s in signals if s["time"] <= rows[n-1]["time"]]))
        ledger = run(rows, "performance")["ledger"]
        trade, = ledger["history"]
        self.assertEqual((trade["entry_time"], trade["entry"], trade["exit_time"], trade["exit"]),
                         (rows[6]["time"], Decimal("103.33"), rows[8]["time"], 110))
        self.assertEqual(run(rows, "performance", rows[6]["time"])["ledger"]["history"], [])

    def test_equal_lows_in_old_five_bar_proxy_do_not_establish_a_pivot(self):
        old_proxy_match = [(100, 102, 99, 101)] * 5 + [(100, 102, 98, 101)]
        self.assertEqual(scan(daily_rows(old_proxy_match))[1], [])

    def test_sideways_and_majority_are_separate_requirements(self):
        trend = [(105,107,102,102), (103,106,101,103), (104,108,102,104),
                 (106,110,104,106), (106,108,103,107)]
        self.assertEqual(scan(daily_rows([*trend, FIXTURE[5]]))[1], [])
        for lower_high in (109, 110.5):
            # X=101, Y=120. The final bounce starts below or at their midpoint.
            base = [*FIXTURE[:2], (105,120,104,106), (106,115,104,107),
                    (106,108,102,103), (103,lower_high,103,104)]
            self.assertEqual(scan(daily_rows([*base, FIXTURE[5]]))[1], [])

    def test_late_reclaim_at_lp_uses_original_sweep_low_and_expires(self):
        sweep = (100, 100.75, 99, 100)
        pause = (100, 100.50, 99.75, 100)
        pin = (101.2, 101.4, 99.5, 101)
        for pauses, expected in [(0, 2), (2, 4), (3, None)]:
            rows = daily_rows([*FIXTURE[:5], sweep, *([pause] * pauses), pin])
            signals = scan(rows)[1]
            if expected is None:
                self.assertEqual(signals, [])
            else:
                signal, = signals
                self.assertEqual((signal["confirmation_bar"], signal["time"], signal["stop"]),
                                 (expected, rows[-1]["time"], "98.99"))
                self.assertEqual(signal["close"], signal["support"])

    def test_generic_green_close_and_exact_lp_touch_are_insufficient(self):
        for bar in ((102, 106, 99, 103), (104, 105, 101, 104)):
            self.assertEqual(scan(daily_rows([*FIXTURE[:5], bar]))[1], [])

    def test_execution_shape_boundaries(self):
        cases = [((4,4,1,3), 3, "Bullish Pin"), ((1.5,4,1,3.5), 3, "Mark Up"),
                 ((1.5,4,1,3.5), 2, None), ((2,5,1,4), 4, "Bullish Ice Cream"),
                 ((2,2,2,2), 3, None)]
        for values, normal, expected in cases:
            with self.subTest(values=values, normal=normal):
                self.assertEqual(bullish_bar(Candle.from_row(daily_rows([values])[0]), Decimal(normal)), expected)

    def test_force_strike_recovers_inside_mother_after_inside_bar(self):
        bars = [*FIXTURE[:3], (106,122,104,107), (106,114,104.2,105),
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
            (("68.7", "68.80", "68.01", "68.7"), "68.01", "69.33", "pullback", "68.44", "69.33"),
            # PAM Risk Management!D8 with stop 98.03 and target 100.
            ((99, "99.00", "98.04", 99), "98.04", "100.00", "pullback", "98.68", "100.00"),
        ]
        for values, low, peak, kind, entry, target in cases:
            with self.subTest(entry=entry):
                candle = Candle.from_row(daily_rows([values])[0], on_tick=True)
                plan = long_plan(candle, Decimal(low), Decimal(peak))
                self.assertEqual((plan["entry_type"], plan["entry"], plan["target"]), (kind, entry, target))

    def test_cent_boundaries_do_not_sacrifice_reward_or_buy_below_midpoint(self):
        bar = Candle.from_row(daily_rows([FIXTURE[5]])[0], on_tick=True)
        def plan(peak):
            return long_plan(bar, bar.low, Decimal(peak))
        self.assertEqual(plan("115.00")["entry_type"], "breakout")
        self.assertEqual(plan("114.99")["entry"], "104.99")
        self.assertEqual(plan("107.50")["entry"], "102.50")
        self.assertIsNone(plan("107.49"))
        odd_cent = Candle.from_row(daily_rows([(104,105,100.01,104)])[0], on_tick=True)
        self.assertEqual(long_plan(odd_cent, odd_cent.low, Decimal(120))["entry_floor"], "102.51")

    def test_first_exe_without_room_consumes_the_setup(self):
        rows = daily_rows([*FIXTURE[:2], (104,107.3,102,106), (106,107.4,104,107),
                           (106,107.2,103,104), FIXTURE[5], (101.9,102.2,99.90,102.10)])
        self.assertEqual(scan(rows)[1], [])

    def test_a_reclaimed_pivot_with_no_room_does_not_hide_an_eligible_one(self):
        rows = daily_rows([*FIXTURE[:5], (104,106,102.5,104), (104.5,107,103,106),
                           (106,106.5,103.5,104), (104.5,106,103,104), FIXTURE[5]])
        signal, = scan(rows)[1]
        self.assertEqual((signal["lp_time"], signal["entry"], signal["target"]),
                         (rows[1]["time"], "103.33", "110.00"))

    def test_target_already_reached_between_sweep_and_confirmation(self):
        sweep = (100,111,99,100)  # This high could precede the sweep low.
        pin = (101.2,101.4,99.5,101)
        def signals(intervening_high):
            return scan(daily_rows([*FIXTURE[:5], sweep, (100,intervening_high,100,100), pin]))[1]
        self.assertEqual(len(signals(100.75)), 1)
        self.assertEqual(signals(111), [])

    def test_inside_pin_only_cannot_confirm_a_reclaim(self):
        sweep = (104,105,99,100)
        pin = (101.2,101.4,99.5,101)
        self.assertEqual(scan(daily_rows([*FIXTURE[:5], sweep, pin]))[1], [])

    def test_duplicate_inputs_are_idempotent_and_conflicts_are_rejected(self):
        rows = daily_rows(FIXTURE)
        self.assertEqual(scan(rows), scan(rows[:6] + rows[5:]))
        with self.assertRaises(ValueError):
            scan(rows[:6] + [dict(rows[5], high="108")])
        with self.assertRaisesRegex(ValueError, "daily session"):
            scan(rows[:6] + [dict(rows[6], time=rows[5]["time"]+"T16:00:00")])

    def test_feed_float_noise_does_not_move_buy_or_sell_by_a_cent(self):
        bars = list(BREAKOUT)
        bars[5] = (104, 104.990002, 100.009998, 103.75)
        bars[7] = (104, 104.999999, 103, 104.5)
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
                ledger = run(daily_rows([*BREAKOUT[:6], next_bar]), "performance")["ledger"]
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
            trade, = run(daily_rows([*BREAKOUT[:8], bar]), "performance")["ledger"]["history"]
            self.assertEqual((trade["reason"], trade["exit"]), (reason, bar[0]))

    def test_pullback_limits_opening_gaps_and_proven_post_fill_exits(self):
        cases = [
            # Better opening price within the range. Size and realised R use that fill.
            ((102.50,110,102,108), "target", "102.50"),
            ((102.49,110,102,107), "Opened below entry range", None),
            ((110,112,103,107), "Target reached before entry", None),
            ((105,110,104,106), "Target reached before entry", None),
            ((105,109.99,104,106), "pending", None),
            # A high before a downward fill cannot be credited as a profitable exit.
            ((104,110,103,104), "open", "103.33"),
            ((104,110,103,110), "target", "103.33"),
            ((104,111,99,110), "stop", "103.33"),
        ]
        for next_bar, outcome, fill in cases:
            with self.subTest(next_bar=next_bar):
                ledger = run(daily_rows([*FIXTURE[:6], next_bar]), "performance")["ledger"]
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
                    self.assertEqual((trade["reason"], trade["entry"], trade["planned_entry"], trade["exit"]),
                                     (outcome, Decimal(fill), Decimal("103.33"), 110 if outcome == "target" else 100))
                    if fill == "102.50":
                        self.assertEqual((trade["qty"], trade["realised_r"]), (400, 3))
