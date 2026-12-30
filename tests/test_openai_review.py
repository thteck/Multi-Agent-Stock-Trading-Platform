import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import openai_review as review


def evidence():
    return dict(
        symbol="PRIVATE", ledger="PRIVATE",
        daily=dict(status="Triggered", bar_date="2025-04-09", close="101",
                   signal=dict(confirmation="Bullish Pin", support="95", sweep_low="94",
                               entry_type="breakout", entry="102", stop="93", target="120",
                               unrelated="PRIVATE")),
        weekly=dict(status="No signal", bar_date="2025-04-04",
                    current_week_status="Waiting for close", close="100", signal=None),
        decision=dict(action="Skip", reason="Weekly confirmation required.", unrelated="PRIVATE"))


def reply(key, model, prompt, data, fields, role):
    answers = dict(daily="Triggered", daily_detail="sweep", weekly="No signal",
                   weekly_detail="close", analysts="supported", lead="timing",
                   later="daily", comparison="different")
    return {f: answers[f] for f in fields}, dict(input_tokens=10, output_tokens=5)


class OpenAIReviewTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(review, "langfuse_settings", return_value=None))
        self.tracing = self.enterContext(patch.object(review, "tracing_enabled", return_value=True))
        self.export = self.enterContext(patch.object(review.ReviewTrace, "finish", return_value={
            "trace_status": "accepted", "trace_id": "trace_" + "a" * 32}))

    @patch.object(review, "_request", side_effect=reply)
    def test_opt_out_and_failed_export_preserve_review(self, call):
        self.tracing.return_value = False
        self.assertEqual(review.generate(evidence(), "fake", "model")["trace_status"], "disabled")
        self.export.assert_not_called()
        self.tracing.return_value = True
        self.export.side_effect = RuntimeError("PRIVATE")
        result = review.generate(evidence(), "fake", "model")
        self.assertEqual((result["status"], result["trace_status"]), ("ready", "unavailable"))
        self.assertNotIn("PRIVATE", str(result))
        self.assertEqual(call.call_count, 6)

    @patch.object(review, "_request", side_effect=reply)
    def test_team_has_scoped_specialists_and_reviewer_checks_original(self, call):
        result = review.generate(evidence(), "fake", "model")
        inputs = [c.args[3] for c in call.call_args_list]
        self.assertNotIn("PRIVATE", str(inputs))
        self.assertEqual(set(inputs[0]), {"daily"})
        self.assertEqual(set(inputs[1]), {"weekly"})
        self.assertEqual(inputs[2]["daily"], inputs[0]["daily"])
        self.assertEqual(inputs[2]["analysts"]["weekly"], result["weekly"])
        self.assertIn("94 against support at 95", result["daily"])
        self.assertIn("still open", result["reviewer"])
        self.assertEqual(result["input_tokens"], 30)
        solo = review.generate(evidence(), "fake", "model", "single")
        self.assertEqual(solo["output_tokens"], 5)
        self.assertEqual(solo["reviewer"], result["reviewer"])

    def test_fail_closed_on_wrong_date_agreement_or_model_text(self):
        for field, value in (("later", "same"), ("comparison", "both"), ("weekly", "Triggered"),
                             ("analysts", "unsupported"), ("lead", "buy now")):
            def incorrect(*args):
                answer, usage = reply(*args)
                if field in answer:
                    answer[field] = value
                return answer, usage
            with self.subTest(field=field), patch.object(review, "_request", incorrect):
                with self.assertRaises(review.InvalidReview):
                    review.generate(evidence(), "fake", "model")

    @patch.object(review, "HTTPSConnection")
    def test_request_rejects_redirect_and_refusal(self, connect):
        conn = connect.return_value
        response = conn.getresponse.return_value
        response.status = 301
        with self.assertRaises(RuntimeError) as err:
            review.generate(evidence(), "fake", "gpt-6-luna")
        self.assertEqual(err.exception.http_status, 301)
        connect.assert_called_once_with("api.openai.com", timeout=25)
        body = json.loads(conn.request.call_args.args[2])
        self.assertFalse(body["store"])
        self.assertEqual([t["name"] for t in body["tools"]], ["read_daily_bar"])
        self.assertTrue(body["tools"][0]["strict"])
        self.assertNotIn("PRIVATE", body["input"])
        response.status = 200
        response.read.return_value = json.dumps(dict(status="completed", output=[
            dict(type="message", content=[dict(type="refusal")])]))
        with self.assertRaises(review.InvalidReview):
            review.generate(evidence(), "fake", "model")

    @patch.object(review, "HTTPSConnection")
    def test_role_tool_exchange_uses_scoped_evidence_and_counts_both_turns(self, connect):
        conn = connect.return_value
        response = conn.getresponse.return_value
        response.status = 200
        sources = {}

        def read_response(limit):
            body = json.loads(conn.request.call_args.args[2])
            tool, = body["tools"]
            name = tool["name"]
            history = body["input"]
            self.assertFalse(body["store"])
            self.assertNotIn("PRIVATE", str(body))
            if body["tool_choice"] == "required":
                self.assertFalse(body["parallel_tool_calls"])
                self.assertIn("reasoning.encrypted_content", body["include"])
                self.assertEqual(len(history), 1)
                output = [dict(type="reasoning", encrypted_content="opaque", summary=[]),
                          dict(type="function_call", name=name, call_id="call_1", arguments="{}")]
            else:
                self.assertEqual(body["tool_choice"], "none")
                self.assertEqual(history[1]["encrypted_content"], "opaque")
                self.assertEqual(history[-1]["call_id"], history[-2]["call_id"])
                self.assertEqual(history[-1]["type"], "function_call_output")
                sources[name] = json.loads(history[-1]["output"])
                self.assertTrue(body["text"]["format"]["strict"])
                fields = body["text"]["format"]["schema"]["required"]
                answer, _ = reply(None, None, None, None, fields, None)
                output = [dict(type="message", content=[dict(type="output_text", text=json.dumps(answer))])]
            return json.dumps(dict(status="completed", output=output,
                                   usage=dict(input_tokens=10, output_tokens=5))).encode()

        response.read.side_effect = read_response
        team = review.generate(evidence(), "fake", "model")
        solo = review.generate(evidence(), "fake", "model", "single")
        self.assertEqual(conn.request.call_count, 8)
        self.assertEqual((team["input_tokens"], team["output_tokens"]), (60, 30))
        self.assertEqual((solo["input_tokens"], solo["output_tokens"]), (20, 10))
        self.assertEqual(set(sources["read_daily_bar"]), {"daily"})
        self.assertEqual(set(sources["read_weekly_bar"]), {"weekly"})
        self.assertEqual(set(sources["inspect_replay"]), {"daily", "weekly", "decision"})
        reviewer = sources["inspect_strategy_decision"]
        self.assertEqual(reviewer["analysts"]["weekly"], team["weekly"])
        for frame in review.FRAMES:
            self.assertEqual(reviewer[frame], sources["read_" + frame + "_bar"][frame])

    @patch.object(review, "_post")
    def test_invalid_calls_stop_before_returning_evidence(self, post):
        valid = dict(type="function_call", name="read_daily_bar", call_id="call_1", arguments="{}")
        for calls in ([dict(valid, name="read_weekly_bar")], [dict(valid, name="submit_order")],
                      [dict(valid, arguments='{"symbol":"other"}')], [valid, valid], []):
            with self.subTest(calls=calls):
                post.reset_mock()
                post.return_value = dict(status="completed", output=calls, usage=dict(input_tokens=1, output_tokens=1))
                with self.assertRaises(review.InvalidReview):
                    review.generate(evidence(), "fake", "model")
                post.assert_called_once()

    @patch.object(review, "_request", side_effect=reply)
    @patch.object(review, "settings", return_value=("test-secret", "model"))
    def test_cache_deduplicates_pending_success_and_failure(self, config, call):
        with tempfile.TemporaryDirectory() as tmp, patch.object(review, "CACHE", Path(tmp)/"db"), \
                patch.object(review, "_pool") as pool:
            data = evidence()
            status = lambda: review.explain(data)["status"]
            self.assertEqual(status(), "pending")
            self.assertEqual(status(), "pending")
            pool.submit.assert_called_once()
            fn, *args = pool.submit.call_args.args
            fn(*args)
            self.assertEqual(status(), "ready")
            self.assertEqual(review.explain(data)["trace_id"], "trace_" + "a" * 32)
            self.export.assert_called_once()
            self.assertEqual(call.call_count, 3)
            data["daily"]["close"] = "102"
            call.side_effect = RuntimeError("test-secret")
            self.assertEqual(status(), "pending")
            fn, *args = pool.submit.call_args.args
            fn(*args)
            self.assertEqual(status(), "unavailable")
            self.assertEqual(review.explain(data)["trace_status"], "accepted")
            self.assertEqual(self.export.call_count, 2)
            self.assertEqual(call.call_count, 4)
            self.assertNotIn(b"test-secret", review.CACHE.read_bytes())
            config.return_value = ("", "")
            self.assertEqual(status(), "disabled")
