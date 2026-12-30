import base64
import json
import unittest
from unittest.mock import patch

import openai_review as review
from tests.test_openai_review import evidence, reply


def attributes(span):
    return {item["key"]: item["value"] for item in span["attributes"]}


def model_response(key, body):
    if body["tool_choice"] == "required":
        output = dict(type="function_call", name=body["tools"][0]["name"], call_id="PRIVATE", arguments="{}")
    else:
        fields = body["text"]["format"]["schema"]["required"]
        answer, _ = reply(None, None, None, None, fields, None)
        output = dict(type="message", content=[dict(type="output_text", text=json.dumps(answer))])
    return dict(status="completed", output=[output], usage=dict(input_tokens=10, output_tokens=5))


class LangfuseReviewTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(review, "langfuse_settings", return_value=(
            "https://jp.cloud.langfuse.com", "pk-test", "sk-test")))
        self.openai = self.enterContext(patch.object(review, "tracing_enabled", return_value=False))
        self.export = self.enterContext(patch.object(review.ReviewTrace, "finish"))
        self.model = self.enterContext(patch.object(review, "_post", side_effect=model_response))
        self.connect = self.enterContext(patch("langfuse_trace.HTTPSConnection"))
        self.conn = self.connect.return_value
        self.response = self.conn.getresponse.return_value
        self.response.status = 200
        self.response.read.return_value = b'{}'

    def generate(self, mode="team"):
        return review.generate(evidence(), "private-model-key", "gpt-6-luna", mode)

    def spans(self):
        method, path, body, headers = self.conn.request.call_args.args
        self.assertEqual((method, path), ("POST", "/api/public/otel/v1/traces"))
        token = base64.b64encode(b"pk-test:sk-test").decode()
        self.assertEqual(headers["Authorization"], "Basic " + token)
        for private in ("PRIVATE", "pk-test", "sk-test", token, "private-model-key",
                        "Bullish Pin", "Triggered", "Weekly confirmation required.", review._ANALYSE):
            self.assertNotIn(private, str(body))
        return json.loads(body)["resourceSpans"][0]["scopeSpans"][0]["spans"]

    def test_review_agents_own_their_actual_tool_and_two_model_calls(self):
        cases = {"team": {"Daily Analyst": "read_daily_bar", "Weekly Analyst": "read_weekly_bar",
                          "Strategy Reviewer": "inspect_strategy_decision"},
                 "single": {"Single Analyst": "inspect_replay"}}
        for mode, expected in cases.items():
            with self.subTest(mode=mode):
                result = self.generate(mode)
                self.assertEqual((result["trace_status"], result["langfuse_status"]), ("disabled", "accepted"))
                self.export.assert_not_called()
                self.assertEqual(self.connect.call_args.args[0], "jp.cloud.langfuse.com")
                spans = self.spans()
                root, = (s for s in spans if not s.get("parentSpanId"))
                self.assertEqual(root["traceId"], result["langfuse_trace_id"])
                self.assertRegex(root["traceId"], r"^[0-9a-f]{32}$")
                self.assertEqual(len({s["spanId"] for s in spans}), len(spans))
                self.assertEqual({s["traceId"] for s in spans}, {root["traceId"]})
                by_id = {s["spanId"]: s for s in spans}
                for s in spans:
                    if s is not root:
                        parent = by_id[s["parentSpanId"]]
                        self.assertLessEqual(int(parent["startTimeUnixNano"]), int(s["startTimeUnixNano"]))
                        self.assertLessEqual(int(s["endTimeUnixNano"]), int(parent["endTimeUnixNano"]))
                roles = {s["name"]: s for s in spans if s.get("parentSpanId") == root["spanId"]}
                self.assertEqual(set(roles), set(expected))
                for name, role in roles.items():
                    self.assertEqual(attributes(role)["langfuse.observation.type"], {"stringValue": "agent"})
                    children = sorted((s for s in spans if s.get("parentSpanId") == role["spanId"]),
                                      key=lambda s: int(s["startTimeUnixNano"]))
                    sequence = []
                    for child in children:
                        attrs = attributes(child)
                        kind = attrs["langfuse.observation.type"]["stringValue"]
                        if kind in ("generation", "tool"):
                            sequence.append(child["name"])
                        if kind == "generation":
                            self.assertEqual(attrs["gen_ai.request.model"], {"stringValue": "gpt-6-luna"})
                            self.assertEqual(attrs["gen_ai.usage.input_tokens"], {"intValue": "10"})
                            self.assertEqual(attrs["gen_ai.usage.output_tokens"], {"intValue": "5"})
                    self.assertEqual(sequence, ["Request evidence tool", expected[name], "Generate review answer"])
                    self.assertIn("Validate answer schema", [c["name"] for c in children])
                    request = next(c for c in children if c["name"] == "Request evidence tool")
                    tool = next(c for c in children if c["name"] == expected[name])
                    output = json.loads(attributes(request)["langfuse.observation.output"]["stringValue"])
                    call, = output["tool_calls"]
                    self.assertEqual((call["id"], call["function"]["name"]), (tool["spanId"], expected[name]))
                self.assertEqual(sum("langfuse.observation.output" in attributes(s) for s in spans), len(expected))
        self.assertEqual((self.connect.call_count, self.model.call_count), (2, 8))

    def test_redacted_single_agent_error_survives_openai_export_failure(self):
        self.openai.return_value = True
        self.export.side_effect = OSError("PRIVATE")
        self.model.side_effect = RuntimeError("PRIVATE")
        with self.assertRaises(RuntimeError) as raised:
            self.generate("single")
        info = raised.exception.trace_info
        self.assertEqual((info["trace_status"], info["langfuse_status"]), ("unavailable", "accepted"))
        self.assertNotIn("PRIVATE", str(info))
        spans = self.spans()
        self.assertCountEqual([s["name"] for s in spans],
                              ["DR1 single analyst review", "Single Analyst", "Request evidence tool"])
        for span in spans:
            self.assertEqual(span["status"]["code"], 2)

    def test_rejected_tool_request_reports_failure_without_claiming_execution(self):
        def untrusted_tool(key, body):
            response = model_response(key, body)
            response["output"][0]["name"] = "PRIVATE-injected-tool"
            return response

        self.model.side_effect = untrusted_tool
        with self.assertRaises(review.InvalidReview):
            self.generate()
        self.model.assert_called_once()
        spans = self.spans()
        self.assertFalse(any(attributes(s)["langfuse.observation.type"]["stringValue"] == "tool"
                             for s in spans))
        self.assertFalse(any("langfuse.observation.output" in attributes(s) for s in spans))
        failed = {s["name"] for s in spans if s["status"]["code"] == 2}
        self.assertEqual(failed, {"DR1 strategy review", "Daily Analyst", "Validate tool request"})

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
        self.assertEqual(self.model.call_count, 6)
        self.assertEqual(self.conn.request.call_count, 3)
