import base64
import json
import unittest
from unittest.mock import patch

import openai_review as review
from test_openai_review import evidence, reply


def attributes(span):
    return {item["key"]: item["value"] for item in span["attributes"]}


class LangfuseReviewTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(review, "langfuse_settings", return_value=(
            "https://jp.cloud.langfuse.com", "pk-test", "sk-test")))
        self.openai = self.enterContext(patch.object(review, "tracing_enabled", return_value=False))
        self.export = self.enterContext(patch.object(review.ReviewTrace, "finish"))
        self.model = self.enterContext(patch.object(review, "_request", side_effect=reply))
        self.connect = self.enterContext(patch("langfuse_trace.HTTPSConnection"))
        self.conn = self.connect.return_value
        self.response = self.conn.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = b'{}'

    def generate(self, mode="team"):
        return review.generate(evidence(), "private-model-key", "gpt-6-luna", mode)

    def test_selector_exports_decisions_as_events_without_model_calls(self):
        from langfuse_trace import export_selector
        result = export_selector(review.langfuse_settings(), "paper", 100, 101, [
            ("a" * 16, "daily", "removed", "Price is more than 2% above this entry."),
            ("b" * 16, "weekly", "deferred", "All five trade slots are occupied.")])
        root, daily, weekly = self.spans()
        self.assertEqual(root["traceId"], result["langfuse_trace_id"])
        self.assertEqual(daily["parentSpanId"], root["spanId"])
        self.assertEqual(weekly["parentSpanId"], root["spanId"])
        self.assertEqual(attributes(daily)["langfuse.observation.type"], {"stringValue": "event"})
        self.assertEqual(attributes(weekly)["langfuse.observation.metadata.plan_id"],
                         {"stringValue": "b" * 16})
        self.model.assert_not_called()

    def spans(self):
        method, path, body, headers = self.conn.request.call_args.args
        self.assertEqual((method, path), ("POST", "/api/public/otel/v1/traces"))
        token = base64.b64encode(b"pk-test:sk-test").decode()
        self.assertEqual(headers["Authorization"], "Basic " + token)
        for private in ("PRIVATE", "pk-test", "sk-test", token, "private-model-key",
                        "Bullish Pin", "Triggered", "Weekly confirmation required.", review._ANALYSE):
            self.assertNotIn(private, str(body))
        return json.loads(body)["resourceSpans"][0]["scopeSpans"][0]["spans"]

    def test_team_with_only_langfuse_enabled(self):
        result = self.generate()
        self.assertEqual(result["trace_status"], "disabled")
        self.export.assert_not_called()
        self.assertEqual(result["langfuse_status"], "accepted")
        self.connect.assert_called_once()
        self.assertEqual(self.connect.call_args.args[0], "jp.cloud.langfuse.com")
        root, *roles = self.spans()
        self.assertEqual(root["traceId"], result["langfuse_trace_id"])
        self.assertRegex(root["traceId"], "^[0-9a-f]{32}$")
        self.assertEqual(attributes(root)["langfuse.observation.type"], {"stringValue": "agent"})
        self.assertEqual([s["name"] for s in roles], ["Daily Analyst", "Weekly Analyst", "Strategy Reviewer"])
        self.assertEqual(len({s["spanId"] for s in [root, *roles]}), 4)
        for span in roles:
            self.assertEqual(span["traceId"], root["traceId"])
            self.assertEqual(span["parentSpanId"], root["spanId"])
            self.assertLessEqual(int(root["startTimeUnixNano"]), int(span["startTimeUnixNano"]))
            self.assertLessEqual(int(span["endTimeUnixNano"]), int(root["endTimeUnixNano"]))
            attrs = attributes(span)
            self.assertEqual(attrs["langfuse.observation.type"], {"stringValue": "generation"})
            self.assertEqual(attrs["gen_ai.usage.input_tokens"], {"intValue": "10"})
            self.assertEqual(attrs["gen_ai.usage.output_tokens"], {"intValue": "5"})

    def test_redacted_single_agent_error_survives_openai_export_failure(self):
        self.openai.return_value = True
        self.export.side_effect = OSError("PRIVATE")
        self.model.side_effect = RuntimeError("PRIVATE")
        with self.assertRaises(RuntimeError) as raised:
            self.generate("single")
        info = raised.exception.trace_info
        self.assertEqual((info["trace_status"], info["langfuse_status"]), ("unavailable", "accepted"))
        self.assertNotIn("PRIVATE", str(info))
        root, role = self.spans()
        self.assertEqual(role["name"], "Single Analyst")
        for span in (root, role):
            self.assertEqual(span["status"]["code"], 2)

    def test_failed_delivery_preserves_review_and_openai_export_without_retries(self):
        self.openai.return_value = True
        self.export.return_value = {"trace_status": "accepted"}
        for status, body, failure in ((307, b"{}", None),
                                      (200, b'{"partialSuccess":{"rejectedSpans":"1"}}', None),
                                      (200, b"{}", OSError("PRIVATE"))):
            with self.subTest(status=status, body=body):
                self.response.status = status
                self.response.read.return_value = body
                self.conn.request.side_effect = failure
                result = self.generate("single")
                self.assertEqual(result["status"], "ready")
                self.assertEqual(result["trace_status"], "accepted")
                self.assertEqual(result["langfuse_status"], "unavailable")
                self.assertNotIn("PRIVATE", str(result))
        self.assertEqual(self.model.call_count, 3)
        self.assertEqual(self.conn.request.call_count, 3)
