"""Exercise the learning HTTP boundary without starting a worker or opening a socket."""
import json
import re
import unittest
from io import BytesIO
from unittest.mock import Mock, patch

from dashboard import Handler


class LearningDashboardTests(unittest.TestCase):
    def setUp(self):
        self.worker = Mock()
        self.worker.ROOT = Mock()
        self.worker.ROOT.__truediv__ = Mock(return_value=Mock())
        self.worker.status.return_value = {"state": "empty", "message": "Prepare <data> first."}
        self.enterContext(patch.dict("sys.modules", learning=self.worker))
        self.enterContext(patch.object(Handler, "log_message"))
        self.enterContext(patch("dashboard.account_overview", side_effect=AssertionError("Broker read")))

    def request(self, path="/learning", *, action=None, token="", host="localhost:8765",
                origin="http://localhost:8765", site="same-origin", run_id=0, cycle=0):
        method = "POST" if action is not None else "GET"
        request = (f"{method} {path} HTTP/1.0\r\nHost: {host}\r\nOrigin: {origin}\r\nSec-Fetch-Site: {site}\r\n"
                   f"X-Learning-Token: {token}\r\nX-Learning-Action: {action}\r\n"
                   f"X-Learning-Run: {run_id}\r\nX-Learning-Cycle: {cycle}\r\n\r\n")
        connection = Mock()
        connection.makefile.return_value = BytesIO(request.encode("latin1"))
        response = bytearray()
        connection.sendall.side_effect = response.extend
        Handler(connection, ("127.0.0.1", 0), Mock(server_port=8765))
        headers, body = response.decode().split("\r\n\r\n", 1)
        status = int(headers.split()[1])
        if status == 200:
            self.assertIn("Cache-Control: no-store", headers)
        return status, body

    def test_controls_replace_commands_and_get_has_no_side_effects(self):
        status, page = self.request("/learning?action=start")
        self.assertEqual(status, 200)
        self.assertIn('href="/learning" aria-current="page"', page)
        self.assertIn("Prepare &lt;data&gt; first.", page)
        self.assertIn('data-actions="start"', page)
        for value in ("Start", "Pause", "Test"):
            self.assertIn(f">{value}</button>", page)
        for value in ("Terminal commands", "python learning.py", "clipboard", ">Stop</button>", ">Copy</button>"):
            self.assertNotIn(value, page)
        self.assertIn("permanently freezes training", page)
        self.worker.control.assert_not_called()
        self.worker.prepare_and_start.assert_not_called()
        self.worker.final_test.assert_not_called()

    def test_action_availability_follows_the_checkpoint(self):
        for state, actions in (("empty", "start"), ("ready", "start"), ("running", "pause"),
                               ("paused", "resume test"), ("stopped", "resume test"),
                               ("completed", "start test"), ("error", "resume")):
            with self.subTest(state=state):
                run = dict(state=state, id=7, cycles=2, best=dict(method="PPO", eligible=True))
                self.worker.status.return_value = run
                _, page = self.request()
                self.assertIn(f'data-actions="{actions}"', page)
                self.assertIn('data-run="7" data-cycle="2"', page)
                if "resume" in actions:
                    self.assertIn(">Resume</button>", page)
                run["best"].update(method="DR1")
                self.assertNotIn(' test"', self.request("/learning/status")[1])
        self.worker.control.assert_not_called()

    def test_rank_fixed_rules_and_continue_after_minimum(self):
        rule = dict(sharpe=.52, roi=.08, drawdown=.06, fills=25, closed=23, method="DR1", cycle=0,
                    target_r=2.5, risk=.5, entry_rule="weekly", eligible=True)
        thin = dict(rule, sharpe=1.8, closed=2, eligible=False, risk=1, entry_rule="daily", target_r=2.)
        best = dict(rule, method="Fixed", arrangement="Weekly <DR1> · 1:2.5")
        last = dict(thin, cycle=1, method="RL", arrangement="Skip or enter <script>")
        run = dict(state="running", mode="search", min_trades=10, baseline=rule, current=last, best=best,
                   target=.52, comparisons=[rule, thin], history=[last])
        self.worker.status.return_value = run
        status, page = self.request("/learning/status")
        self.assertEqual(status, 200)
        self.assertIn('data-actions="pause"', page)
        for value in ("Minimum reached", "Minimum Sharpe 0.52", "keeps searching", "Entry rule search",
                      "Weekly &lt;DR1&gt;", "Skip or enter &lt;script&gt;", "Selected arrangement"):
            self.assertIn(value, page)
        table = page.split("<h2>Entry rules and risk-to-reward ratios</h2>")[1].split("</table>")[0]
        self.assertLess(table.index("Daily DR1"), table.index("Weekly DR1"))
        for value in ("$500", "$1,000", "1:2.5", "Too few trades", "Eligible", "at least 10"):
            self.assertIn(value, table)
        run["best"] = dict(best, sharpe=.519)
        self.assertIn("Below minimum", self.request("/learning/status")[1])
        run["best"] = thin
        self.assertIn("Awaiting an eligible result", self.request("/learning/status")[1])
        self.worker.control.assert_not_called()

    def test_running_validation_charts_and_final_test_are_separate(self):
        base = dict(sharpe=.57, roi=.08, drawdown=.06, fills=25, method="DR1", cycle=0, curve=[100000, 108000])
        first = dict(base, sharpe=1.2, train_sharpe=.8, method="RL", cycle=1, curve=[100000, 110000], roi=.1)
        last = dict(base, sharpe=None, train_sharpe=None, method="Bayesian", cycle=2)
        run = dict(state="running", cycles=2, limit=50, elapsed=3750, source="Input <source>", symbols=100,
                   target=1.5, cost_bps=5, max_drawdown=.15, mode="combined", start="2020-01-01", end="2024-12-31",
                   validation_start="2023-01-01", validation_end="2023-12-31", full_gross_sharpe=.63,
                   baseline=base, best=first, current=last, history=[first, last], excluded=3, dsr=.674)
        self.worker.status.return_value = run
        status, fragment = self.request("/learning/status")
        self.assertEqual(status, 200)
        self.assertIn('data-actions="pause"', fragment)
        self.assertNotIn("data-token", fragment)
        self.assertNotIn("<script>", fragment)
        self.assertNotIn("<h2>Final test</h2>", fragment)
        self.assertEqual(fragment.count('role="img"'), 2)
        for value in ("Input &lt;source&gt;", "1:02:30 compute time", "2 of 50 cycles", "2023-01-01 to 2023-12-31",
                      "0.57", "1.20", "10.00%", "6.00%", "5 bps", "15.00%", "RL", "Bayesian", "0.63",
                      "+0.63", "3 excluded", "67.40%", "independent trials", "walk-forward windows"):
            self.assertIn(value, fragment)
        self.assertNotIn("None", fragment)
        run.update(state="stopped", test=dict(first, sharpe=-.76), test_baseline=base)
        _, final = self.request("/learning/status")
        self.assertIn('data-actions=""', final)
        before, after = final.split("<h2>Final test</h2>")
        self.assertNotIn("-0.76", before)
        self.assertIn("-0.76", after)
        self.worker.control.assert_not_called()

    def test_constant_curves_and_undefined_ratios(self):
        flat = dict(sharpe=None, train_sharpe=None, roi=0, drawdown=0, fills=0, method="RL", cycle=1,
                    curve=[100000, 100000])
        self.worker.status.return_value = dict(state="paused", baseline=flat, history=[flat], current=flat)
        status, body = self.request("/learning/status")
        self.assertEqual(status, 200)
        self.assertIn("Waiting for measurable results.", body)
        self.assertNotRegex(body.lower(), r'(?:cx|cy|d)="[^"]*(?:nan|inf)')

    def test_archived_run_offers_exact_cached_market_dates_but_no_resume(self):
        self.worker.status.return_value = dict(state="running", compatible=False, message="Training locally.",
                                               source="US listings", start="2021-12-15", end="2026-12-14")
        status, page = self.request()
        self.assertEqual(status, 200)
        self.assertIn('data-actions="start" data-state="archived"', page)
        self.assertIn("saved run is read-only", page)
        self.assertNotIn("Training locally.", page)
        self.assertIn("cached US market prices from 2021-12-15 to 2026-12-14", page)
        self.assertNotIn("Terminal commands", page)
        self.worker.control.assert_not_called()

    def test_automatic_preparation_progress_error_and_retry(self):
        import learning_dashboard as ui
        self.enterContext(patch.object(ui, "_failure", None))
        token = re.search(r'data-token="([^"]+)"', self.request()[1])[1]
        params = dict(action="start", token=token)
        self.worker.prepare_and_start.side_effect = ValueError("Bad <prices>")
        with patch("learning_dashboard.threading.Thread") as thread:
            self.assertEqual(self.request(**params)[0], 200)
            try:
                kwargs = thread.call_args.kwargs["args"][-1]
                kwargs["progress"]("Checking 500 histories")
                _, current = self.request("/learning/status")
                self.assertIn("Checking 500 histories", current)
                self.assertIn('data-actions="" data-state="preparing"', current)
                self.assertEqual(self.request(**params)[0], 409)
            finally:
                ui._background(*thread.call_args.kwargs["args"])
            _, failed = self.request("/learning/status")
            self.assertIn('data-actions="start"', failed)
            self.assertIn("Bad &lt;prices&gt;", failed)
            self.assertNotIn("Checking 500 histories", failed)
            self.worker.prepare_and_start.assert_called_once_with(expected_run=0, cached_dates=None,
                                                                 progress=ui._report_progress)

    def test_research_diagnostics_report_training_and_validation_independently(self):
        from learning_diagnostics import diagnose
        from tests.test_learning_diagnostics import SCREENS, fixture

        window = fixture()
        preflight = diagnose([window], [None], 5, SCREENS)
        validation = diagnose([window], [lambda x: (x[1], 2)], 5, SCREENS)
        validation["groups"]["sector"] = {"<test>": validation["totals"]}
        validation["screen_reasons"] = {"Screen <event>": 1}
        validation["exit_actions"] = {"trail": 2}
        base = dict(method="DR1", cycle=0, entry_rule="combined", sharpe=.3, train_sharpe=.1,
                    roi=.03, drawdown=.10, fills=30, closed=26, eligible=True, curve=[100000, 103000])
        first = dict(base, method="Hierarchical", cycle=1, seed=42, sharpe=.91, updates=5,
                     sortino=1.46, excess_return=-.012, benchmark_days=15, net_r_per_trade=.05,
                     utilization=.53, max_loss_streak=4, recovery_days=19, analysis=validation,
                     diagnostics=dict(hyperparameters={"clip": .13, "<key>": "<value>"}))
        latest = dict(first, cycle=2, updates=10, sharpe=.76)
        run = dict(SCREENS, state="ready", mode="search", enhanced=True, baseline=base, preflight=preflight,
                   coverage={"<sector>": dict(known=22, total=76)}, updates=100, validate_every=5)
        self.worker.status.return_value = run
        _, ready = self.request("/learning/status")
        self.assertIn('data-preserve="diagnostics-DR1 before training" open', ready)
        self.assertNotIn("Latest validation", ready)
        run.update(state="running", current=latest, best=first, history=[first, latest],
                   method_stats={"Hierarchical": dict(trials=2, eligible=2)})
        status, fragment = self.request("/learning/status")
        self.assertEqual(status, 200)
        for value in ("100 planned updates", "Validate every 5 updates", "Input coverage",
                      "&lt;sector&gt;", "22 / 76", "Validation risk and efficiency", "Sortino", "1.46",
                      "-1.20%", "53.00%", 'data-preserve="Validation Sharpe by method-4"',
                      "Strategy diagnostics · Latest validation", "Strategy diagnostics · Selected validation",
                      "Strategy diagnostics · DR1 before training", 'data-preserve="group-Latest validation"',
                      'data-group="pattern"', "Timeframe", "Bullish Pin", "pullback", "bull", "&lt;test&gt;",
                      "Winners and losers", "Screen &lt;event&gt;", "Exit decisions", "trail 2",
                      "Missed opportunities", "Policy skip", "Feature sensitivity", "2 / 2", "100.00%",
                      "Repeats / scored", "1 / 2", "-0.15", "clip 0.13", "&lt;key&gt; &lt;value&gt;"):
            self.assertIn(value, fragment)
        for value in ("<test>", "<event>", "<value>", "None", "<script>"):
            self.assertNotIn(value, fragment)
        self.worker.control.assert_not_called()

    def test_enhanced_diagnostics_show_whole_run_and_recent_samples_separately(self):
        base = dict(method="DR1", cycle=0, entry_rule="combined", sharpe=.3, train_sharpe=.1,
                    roi=.03, drawdown=.10, fills=30, closed=26, eligible=True, curve=[100000, 103000])
        fold = dict(training=.66, validation=.75, train_roi=.11, validation_roi=.06,
                    train_drawdown=.12, validation_drawdown=.06, train_closed=184, closed=17, reward=.46,
                    max_held=5, train_risk_skips=21)
        first = dict(base, method="PPO", cycle=1, seed=42, sharpe=.81, folds=[fold] * 4,
                     diagnostics=dict(entropy=.62, learning_rate=.0015, decisions=128, stale_steps=12, stagnant=True))
        second = dict(first, method="Ensemble", cycle=2, seed=43, diagnostics={}, sharpe=None)
        latest = dict(first, cycle=3, seed=43, eligible=False, sharpe=.5,
                      folds=[fold, fold, fold, dict(fold, train_drawdown=.1825, rejections=["Training drawdown"])],
                      rejections=["Training drawdown", "Bad <reason>"], diagnostics=dict(entropy=None),
                      actions={"$500 · 2R": 13, "Skip": 3}, risk_skips=7,
                      regimes={"bull": dict(days=25, roi=.09, sharpe=1.1),
                               "unknown": dict(days=1, roi=0, sharpe=None)},
                      examples=[dict(symbol="<A>", date="2025-03-05", regime="bull", action="Skip",
                                     reason="low <script> & high")])
        run = dict(state="running", mode="search", compatible=True, enhanced=True, baseline=base, current=latest,
                   best=first, history=[first, second, latest], seeds=[42, 43], folds_count=4, cost_bps=5,
                   max_drawdown=.15, max_positions=5, max_open_risk=.03, slippage_bps=2,
                   method_stats={"PPO": dict(trials=27, eligible=4, rejections={"Training drawdown": 19},
                                             seeds={"42": dict(trials=14, eligible=3),
                                                    "43": dict(trials=13, eligible=1)}),
                                 "Ensemble": dict(trials=14, eligible=0, rejections={})})
        self.worker.status.return_value = run
        status, page = self.request("/learning/status")
        self.assertEqual(status, 200)
        for text in ("4 consecutive walk-forward windows", "Slippage 2 bps", "Open risk limit 3.00%",
                     "Validation Sharpe by method", "Eligibility by method", "4 / 27", "Training drawdown (19)",
                     "Training by seed", "Seeds 42, 43", "Stagnation detected in 1 of 3 groups", "62.00%",
                     "0.0015", "Walk-forward stability", "18.25%", "learning-bar over-limit",
                     "Validation actions", "16 decisions", "Market regimes · Cycle 3", "Bull", "9.00%",
                     "Seed 42 3/14", "Portfolio limits blocked 7 orders", "Peak positions in training",
                     "Decision examples · Cycle 3", "&lt;A&gt;", "low &lt;script&gt; &amp; high",
                     "Bad &lt;reason&gt;", 'data-preserve="Validation Sharpe by method-1"'):
            self.assertIn(text, page)
        self.assertNotIn("<script>", page)
        self.assertNotIn("None", page)
        self.assertEqual(page.count('role="img"'), 3)
        self.worker.control.assert_not_called()

    def test_controls_require_origin_host_token_and_known_action(self):
        for path in ("/learning", "/learning/status"):
            self.assertEqual(self.request(path, host="elsewhere:8765")[0], 403)
            self.assertEqual(self.request(path, site="cross-site")[0], 403)
        self.worker.status.assert_not_called()
        token = re.search(r'data-token="([^"]+)"', self.request()[1])[1]
        for change in (dict(host="elsewhere:8765"), dict(origin="http://localhost:9000"), dict(origin=""),
                       dict(site="cross-site"), dict(token=""), dict(token="é"), dict(action="stop")):
            params = dict(action="start", token=token)
            params.update(change)
            self.assertEqual(self.request(**params)[0], 403)
        self.worker.control.assert_not_called()
        for state, action in (("ready", "start"), ("running", "pause"), ("paused", "resume")):
            self.worker.status.return_value = dict(state=state)
            status, result = self.request(action=action, token=token)
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(result)["ok"])
            self.worker.control.assert_called_with(action, expected_run=0)
        self.worker.control.side_effect = ValueError("Run finished.")
        status, result = self.request(action="resume", token=token)
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(result)["error"], "Run finished.")

    def test_test_requires_current_run_eligible_paused_checkpoint_and_starts_only_once(self):
        from learning_dashboard import _background
        token = re.search(r'data-token="([^"]+)"', self.request()[1])[1]
        params = dict(action="test", token=token, run_id=3, cycle=5)
        run = dict(state="paused", id=3, cycles=5, best=dict(method="DR1", eligible=True))
        self.worker.status.return_value = run
        self.assertEqual(self.request(**params)[0], 409)
        run["best"]["method"] = "Hierarchical"
        for key in ("run_id", "cycle"):
            self.assertEqual(self.request(**dict(params, **{key: 4}))[0], 409)
        with patch("learning_dashboard.threading.Thread") as thread:
            self.assertEqual(self.request(**params)[0], 200)
            try:
                thread.return_value.start.assert_called_once()
                self.assertEqual(self.request(**params)[0], 409)
                self.assertIn('data-state="testing"', self.request("/learning/status")[1])
            finally:
                _background(*thread.call_args.kwargs["args"])
        self.worker.final_test.assert_called_once_with(expected_run=3, expected_cycle=5)
        run.update(state="completed", test={"method": "Hierarchical"})
        self.assertEqual(self.request(**params)[0], 409)


if __name__ == "__main__":
    unittest.main()
