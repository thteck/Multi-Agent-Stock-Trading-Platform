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
        self.worker.status.return_value = {"state": "empty", "message": "Prepare <data> first."}
        self.enterContext(patch.dict("sys.modules", learning=self.worker))
        self.enterContext(patch.object(Handler, "log_message"))
        self.enterContext(patch("dashboard.account_overview", side_effect=AssertionError("Broker read")))

    def request(self, path="/learning", *, action=None, token="", host="localhost:8765",
                origin="http://localhost:8765", site="same-origin"):
        method = "POST" if action is not None else "GET"
        request = (f"{method} {path} HTTP/1.0\r\nHost: {host}\r\nOrigin: {origin}\r\nSec-Fetch-Site: {site}\r\n"
                   f"X-Learning-Token: {token}\r\nX-Learning-Action: {action}\r\n\r\n")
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

    def test_empty_status_has_offline_instructions_and_no_side_effects(self):
        status, page = self.request("/learning?action=start")
        self.assertEqual(status, 200)
        self.assertIn('href="/learning" aria-current="page"', page)
        self.assertIn("python learning.py prepare --market", page)
        self.assertNotIn("--symbols", page)
        self.assertNotIn("--sample", page)
        self.assertIn("--mode search --limit 0", page)
        self.assertIn("Prepare &lt;data&gt; first.", page)
        self.assertIn('data-actions=""', page)
        self.assertNotIn("http-equiv=\"refresh\"", page)
        self.worker.control.assert_not_called()

    def test_commands_available_across_states_and_outside_polling_fragment(self):
        for state in ("empty", "ready", "running", "stopped", "completed"):
            with self.subTest(state=state):
                self.worker.status.return_value = {"state": state}
                _, page = self.request()
                guide = page.split('<details class="learning-commands"', 1)[1].split("</details>", 1)[0]
                self.assertEqual(guide.startswith(" open>"), state == "empty")
                self.assertRegex(guide, r"prepare --market --start \d{4}-\d\d-\d\d --end \d{4}-\d\d-\d\d")
                self.assertIn(r".\.venv\Scripts\python.exe", guide)
                for action in ("train", "status", "pause", "resume", "stop", "test"):
                    self.assertIn(f"<code>python learning.py {action}</code>", guide)
                self.assertEqual(guide.count(">Copy</button>"), 7)
                self.assertIn("final test freezes this run", guide)
                self.assertIn("higher test Sharpe", guide)
                self.assertNotIn("Terminal commands", self.request("/learning/status")[1])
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
        self.assertIn('data-actions="pause stop"', page)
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
        self.assertIn('data-actions="pause stop"', fragment)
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

    def test_controls_require_origin_host_token_and_known_action(self):
        for path in ("/learning", "/learning/status"):
            self.assertEqual(self.request(path, host="elsewhere:8765")[0], 403)
            self.assertEqual(self.request(path, site="cross-site")[0], 403)
        self.worker.status.assert_not_called()
        token = re.search(r'data-token="([^"]+)"', self.request()[1])[1]
        for change in (dict(host="elsewhere:8765"), dict(origin="http://localhost:9000"), dict(origin=""),
                       dict(site="cross-site"), dict(token=""), dict(token="é"), dict(action="test")):
            params = dict(action="start", token=token)
            params.update(change)
            self.assertEqual(self.request(**params)[0], 403)
        self.worker.control.assert_not_called()
        for action in ("start", "pause", "resume", "stop"):
            status, result = self.request(action=action, token=token)
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(result)["ok"])
            self.worker.control.assert_called_with(action)
        self.worker.control.side_effect = ValueError("Run finished.")
        status, result = self.request(action="resume", token=token)
        self.assertEqual(status, 409)
        self.assertEqual(json.loads(result)["error"], "Run finished.")


if __name__ == "__main__":
    unittest.main()
