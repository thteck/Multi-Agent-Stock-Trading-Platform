"""Financial reconciliation and timeline checks for the training diagnostics."""
import json
import unittest
from copy import deepcopy

from learning_diagnostics import diagnose
from learning_replay import Replay
from tests.test_learning_replay import bar, prepare


SCREENS = dict(research=True, min_price=5, min_dollar_volume=1000000, max_spread_bps=100,
               event_buffer=1, max_positions=5, max_open_risk=.03, slippage_bps=5)


def skip(_):
    return 0, 2


def fixture():
    return Replay(prepare({
        "AAA": [dict(bar(1, stop=90), sector="A"), bar(2, high=121)],
        "BBB": [dict(bar(1, stop=90, pullback=True), sector="B", confirmed_frame="daily"),
                bar(2, low=89)],
    }).days, {"2025-04-01": "bull", "2025-04-02": "bear"})


class DiagnosticsTests(unittest.TestCase):
    def test_net_costs_winners_and_signal_groups_reconcile(self):
        window = fixture()
        snapshot = deepcopy(window._sessions)
        report = diagnose([window], [None], 5, SCREENS)
        self.assertEqual(report["totals"], dict(closed=2, wins=1, gross=1000., costs=41., net=959., avg_r=.4795))
        self.assertEqual((report["fees"], report["slippage"]), (20.5, 20.5))
        groups = report["groups"]
        self.assertEqual(groups["regime"], {"bull": report["totals"]})
        self.assertEqual(groups["pattern"]["Bullish Pin"]["wins"], 1)
        self.assertEqual(groups["entry"]["breakout"], groups["frame"]["weekly"])
        self.assertEqual(groups["entry"]["pullback"], groups["frame"]["daily"])
        self.assertEqual(groups["sector"]["B"], groups["exit"]["stop"])
        self.assertEqual(report["cohorts"]["Winners"]["cost_r"], .022)
        self.assertEqual(report["cohorts"]["Losers"]["avg_r"], -1.019)
        self.assertEqual(window._sessions, snapshot)
        self.assertEqual(report, json.loads(json.dumps(report, allow_nan=False)))

    def test_open_legs_are_separate_from_closed_costs(self):
        window = Replay(prepare({"A": [bar(1, stop=90), bar(2, high=110, close=107)]}).days)
        report = diagnose([window], [None], 5, SCREENS)
        self.assertEqual((report["open_count"], report["open_net"]), (1, 690.))
        self.assertEqual(report["totals"]["costs"], 0.)
        self.assertIsNone(report["totals"]["avg_r"])
        self.assertEqual(report["fees"] + report["slippage"], 10.)

    def test_sensitivity_does_not_modify_validation_or_reference_results(self):
        def weekly_only(features):
            return features[1], 2

        window = fixture()
        before = window.run(weekly_only, 5, execution=SCREENS)
        report = diagnose([window], [weekly_only], 5, SCREENS)
        self.assertEqual(window.run(weekly_only, 5, execution=SCREENS), before)
        self.assertEqual(report["sampled"], 2)
        self.assertEqual(report["changes"]["weekly"], 2)
        self.assertEqual(report["changes"]["pullback"], 0)
        self.assertEqual(report["missed"]["Policy skip"], dict(blocked=1, resolved=1, wins=0, avg_r=-1.019))
        self.assertEqual(report, diagnose([window], [weekly_only], 5, SCREENS))
        self.assertNotEqual(report["signature"], diagnose([window], [skip], 5, SCREENS)["signature"])

    def test_blocked_brackets_obey_later_bars_gaps_and_cancellations(self):
        window = Replay(prepare({
            "A": [bar(1, high=125, stop=90), bar(2), bar(3, opening=80, low=80)],
            "B": [bar(1, stop=90), bar(2, opening=89, low=89), bar(3, high=125)],
            "C": [bar(1, stop=90), bar(10, high=125)],
        }).days)
        report = diagnose([window], [skip], 0, dict(SCREENS, slippage_bps=0))
        self.assertEqual(report["missed"]["Policy skip"], dict(blocked=3, resolved=1, wins=0, avg_r=-2.))
        split = diagnose([window.period(0, 2), window.period(2, 4)], [skip, skip], 0, SCREENS)
        self.assertEqual(split["missed"]["Policy skip"]["resolved"], 0)
        self.assertIsNone(split["missed"]["Policy skip"]["avg_r"])

    def test_screen_and_capacity_blocks_are_distinct_from_policy_skips(self):
        window = Replay(prepare({
            "A": [dict(bar(1, stop=90), avg_dollar_volume=1000), bar(2, high=121)],
            "B": [bar(1, stop=90), bar(2, high=121)],
            "C": [bar(1, stop=90), bar(2, high=121)],
        }).days)
        report = diagnose([window], [None], 5, dict(SCREENS, max_positions=1))
        self.assertEqual(report["decisions"], 1)
        self.assertEqual(report["screen_reasons"], {"Screen: low dollar volume": 1})
        self.assertEqual(set(report["missed"]), {"Quality screen", "Portfolio limits"})
        for values in report["missed"].values():
            self.assertEqual(values, dict(blocked=1, resolved=1, wins=1, avg_r=1.978))


if __name__ == "__main__":
    unittest.main()
