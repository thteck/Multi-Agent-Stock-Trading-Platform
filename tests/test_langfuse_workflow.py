from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier, Event
import unittest
from unittest.mock import patch

import langfuse_trace as tracing


CONFIG = ("https://example.invalid", "test-public", "test-secret")


class WorkflowTests(unittest.TestCase):
    def test_caller_output_counts_each_started_tool_once(self):
        together = Barrier(2)

        @tracing.observe("lookup")
        def lookup(value):
            together.wait(timeout=3)
            return value

        with patch.object(tracing, "_send", return_value={"langfuse_status": "accepted"}) as send:
            with tracing.workflow("scan", config=CONFIG):
                with tracing.observe("analyst", "agent"):
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        results = list(pool.map(tracing.with_context(lookup), ("PRIVATE", "PRIVATE")))
                        self.assertEqual(results, ["PRIVATE", "PRIVATE"])
                with self.assertRaises(ValueError), tracing.observe("outer_tool"):
                    with tracing.observe("failed_tool"):
                        raise ValueError("PRIVATE")
                with tracing.observe("skipped", "event"):
                    pass

        spans = send.call_args.args[-1]
        self.assertNotIn("PRIVATE", repr(spans))
        called = []
        for span in spans:
            for attr in span["attributes"]:
                if attr["key"] == "langfuse.observation.output":
                    for call in json.loads(attr["value"]["stringValue"])["tool_calls"]:
                        self.assertEqual(call["type"], "function")
                        called.append((span["spanId"], call["id"], call["function"]["name"]))
        tools = [s for s in spans if s["name"] in ("lookup", "outer_tool", "failed_tool")]
        self.assertEqual(len(tools), 4)
        self.assertCountEqual(called, [(s["parentSpanId"], s["spanId"], s["name"]) for s in tools])

    def test_parallel_workers_keep_their_parent_and_independent_workflows_restore_it(self):
        def invoke(name):
            with tracing.observe(name, "agent"):
                together.wait(timeout=3)
                tracing.call_tool("lookup", lambda: None)

        together = Barrier(2)
        with patch.object(tracing, "_send", return_value={"langfuse_status": "accepted"}) as send:
            with tracing.workflow("outer", config=CONFIG):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    list(pool.map(tracing.with_context(invoke), ("daily", "weekly")))
                with tracing.workflow("independent", config=CONFIG, independent=True):
                    tracing.call_tool("inner", lambda: None)
                tracing.call_tool("final", lambda: None)

        inner, outer = [c.args[-1] for c in send.call_args_list]
        self.assertNotEqual(inner[0]["traceId"], outer[0]["traceId"])
        names = {s["spanId"]: s["name"] for s in outer}
        self.assertCountEqual([(names[s["parentSpanId"]], s["name"]) for s in outer[1:]],
                              [("outer", "daily"), ("outer", "weekly"), ("daily", "lookup"),
                               ("weekly", "lookup"), ("outer", "final")])
        self.assertEqual(inner[1]["parentSpanId"], inner[0]["spanId"])

    def test_empty_work_and_disabled_nested_work_do_not_export(self):
        with patch.object(tracing, "_send") as send:
            with tracing.workflow("idle", config=CONFIG):
                pass
            with tracing.workflow("disabled", config=None), tracing.workflow("nested", config=CONFIG):
                tracing.call_tool("lookup", lambda: None)
            send.assert_not_called()

    def test_background_export_has_finished_spans_and_redacts_errors(self):
        sent = Event()
        batches = []
        def transmit(config, scope, trace_id, spans):
            batches.append(spans)
            sent.set()
            return {"langfuse_status": "accepted"}

        with patch.object(tracing, "_send", side_effect=transmit):
            with self.assertRaisesRegex(ValueError, "private"), tracing.workflow("scan", config=CONFIG, background=True):
                with tracing.observe("scan_daily", plan_id="private"):
                    raise ValueError("private")
            self.assertTrue(sent.wait(3))
        root, tool = batches[0]
        self.assertEqual(tool["parentSpanId"], root["spanId"])
        self.assertTrue(all(s["status"]["code"] == 2 and s["endTimeUnixNano"] for s in (root, tool)))
        self.assertNotIn("private", repr(batches))
