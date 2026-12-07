import json
import re
import threading
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from dashboard import Handler
from review_cases import demo
import review_panel


@patch.dict("os.environ", LANGFUSE_TRACING_ENABLED="false")
class PanelTests(unittest.TestCase):
    def test_auto_only_for_fresh_decisions_and_escaped_evidence(self):
        case = demo()
        case["evidence"]["symbol"] = "<x>"
        panel = review_panel.render(case)
        self.assertIn('data-auto="1"', panel)
        self.assertIn("&lt;x&gt;", panel)
        for label in ("Waiting for close", "Daily with weekly confirmation", "Support $",
                      "Available from (UTC)", "Queue", "paper simulation"):
            self.assertIn(label, panel)
        case["evidence"]["decision"]["action"] = "No entry"
        self.assertIn('data-auto="0"', review_panel.render(case))
        self.assertNotIn("data-review=", review_panel.render(None))

    def test_local_demo_post_uses_issued_snapshot_only(self):
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        host = f"127.0.0.1:{server.server_port}"
        conn = HTTPConnection(host, timeout=5)
        self.addCleanup(conn.close)
        self.enterContext(patch.object(Handler, "log_message"))
        explain = self.enterContext(patch("openai_review.explain", return_value={"status": "pending"}))

        def request(method, path, headers):
            conn.request(method, path, headers=headers)
            response = conn.getresponse()
            return response.status, response.read().decode()

        status, page = request("GET", "/review-demo", {})
        self.assertEqual(status, 200)
        self.assertIn('data-auto="0"', page)
        self.assertIn("Viewing a trace requires access", page)
        self.assertIn("https://platform.openai.com/logs/trace?trace_id=", page)
        self.assertIn("Langfuse also records the model and token counts", page)
        self.assertIn("View trace on Langfuse", page)
        token = re.search(r'data-review="([^"]+)"', page)[1]
        headers = {"Origin": "http://" + host, "X-Strategy-Review": token}
        for override in ({"Origin": "null"}, {"X-Strategy-Review": "unknown"},
                         {"Host": "elsewhere", "Origin": "http://elsewhere"},
                         {"Sec-Fetch-Site": "cross-site"}):
            self.assertEqual(request("POST", "/strategy-review", headers | override)[0], 403)
        self.assertEqual(request("GET", "/", {"Sec-Fetch-Site": "cross-site"})[0], 403)
        explain.assert_not_called()
        status, result = request("POST", "/strategy-review", headers)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(result), dict(status="pending"))
        explain.assert_called_once_with(demo()["evidence"])
        for state in ("ready", "invalid", "unavailable"):
            explain.return_value = dict(status=state, trace_status="accepted", trace_id="trace_" + "a" * 32,
                                        langfuse_status="accepted", langfuse_trace_id="a" * 32,
                                        langfuse_host="jp.cloud.langfuse.com")
            status, result = request("POST", "/strategy-review", headers)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(result), explain.return_value)
        with patch("review_panel.time.monotonic", return_value=float("inf")):
            self.assertIsNone(review_panel.request_review(token))
