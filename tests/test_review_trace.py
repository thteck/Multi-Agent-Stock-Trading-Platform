from datetime import datetime
import json
import unittest
from unittest.mock import patch

from review_trace import ReviewTrace


@patch("review_trace.HTTPSConnection")
class ReviewTraceTests(unittest.TestCase):
    def test_export_once_with_named_agent_spans(self, https):
        roles = ("Daily Analyst", "Weekly Analyst", "Strategy Reviewer")
        trace = ReviewTrace("team")
        for role in roles:
            with trace.step(role):
                pass
        conn = https.return_value
        conn.getresponse.return_value.status = 202
        result = trace.finish("test-secret")
        self.assertEqual(trace.finish("test-secret"), result)
        https.assert_called_once_with("api.openai.com", timeout=5)
        method, path, body, headers = conn.request.call_args.args
        self.assertEqual((method, path, headers["OpenAI-Beta"]), ("POST", "/v1/traces/ingest", "traces=v1"))
        self.assertEqual(headers["Authorization"], "Bearer test-secret")
        self.assertNotIn("test-secret", body)
        run, *spans = json.loads(body)["data"]
        self.assertEqual(result, dict(trace_status="accepted", trace_id=run["id"]))
        self.assertEqual(run["workflow_name"], "DR1 strategy review")
        self.assertRegex(run["id"], "^trace_[0-9a-f]{32}$")
        self.assertEqual(len({s["id"] for s in spans}), len(roles))
        for role, span in zip(roles, spans):
            self.assertEqual(span["span_data"]["name"], role)
            self.assertEqual(span["span_data"]["type"], "agent")
            self.assertEqual(span["trace_id"], run["id"])
            self.assertRegex(span["id"], "^span_[0-9a-f]{24}$")
            self.assertLessEqual(datetime.fromisoformat(span["started_at"]),
                                 datetime.fromisoformat(span["ended_at"]))
            self.assertIsNone(span["error"])
        conn.close.assert_called_once()

    def test_reject_arbitrary_names_redact_errors_and_do_not_follow_redirects(self, https):
        trace = ReviewTrace("single")
        with self.assertRaises(ValueError), trace.step("private"):
            pass
        with self.assertRaises(RuntimeError), trace.step("Single Analyst"):
            raise RuntimeError("private")
        conn = https.return_value
        conn.getresponse.return_value.status = 307
        self.assertEqual(trace.finish("key")["trace_status"], "unavailable")
        body = conn.request.call_args.args[2]
        self.assertNotIn("private", body)
        run, span = json.loads(body)["data"]
        self.assertEqual(span["error"]["message"], "Agent step failed.")
        self.assertEqual(run["workflow_name"], "DR1 single analyst review")
        conn.request.assert_called_once()

    def test_network_failure_is_contained(self, https):
        trace = ReviewTrace("team")
        with trace.step("Daily Analyst"):
            pass
        https.return_value.request.side_effect = OSError("private")
        self.assertEqual(trace.finish("key"), dict(trace_status="unavailable", trace_id=trace.trace_id))
        https.return_value.close.assert_called_once()
