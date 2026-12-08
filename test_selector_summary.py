from collections import OrderedDict
from concurrent.futures import Future
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from threading import Thread
import unittest
from unittest.mock import patch

import selector_summary as summaries
from dashboard import Handler
from selector_panel import decision_key


class SelectorSummaryTests(unittest.TestCase):
    def setUp(self):
        self.plan = dict(symbol="PRIVATE", frame="weekly", state="deferred",
                         detail="Waiting: five-symbol portfolio limit reached.",
                         risk={"qty": 0}, plan_id="PRIVATE", account_id="PRIVATE")
        self.enterContext(patch.object(summaries, "_cache", OrderedDict()))
        self.settings = self.enterContext(patch.object(summaries, "settings", return_value=("secret", "gpt-test")))
        self.submit = self.enterContext(patch.object(summaries._pool, "submit", side_effect=lambda *args: Future()))

    def test_only_public_facts_and_no_tools_in_generation(self):
        text = "The weekly plan is on hold because the portfolio has reached its five-symbol limit."
        message = {"type": "message", "content": [{"type": "output_text", "text": text}]}
        with patch.object(summaries, "_post", return_value={"output": [message]}) as post:
            fallback, pending = summaries.summary_status(self.plan)
            self.assertTrue(pending)
            self.assertIn("Five-symbol portfolio limit reached", fallback)
            fn, *args = self.submit.call_args.args
            self.assertEqual(fn(*args), text)
            key, body = post.call_args.args
            self.assertEqual(key, "secret")
            self.assertFalse(body["store"])
            self.assertNotIn("PRIVATE", json.dumps(body))
            self.assertNotIn("tools", body)
            self.assertEqual(json.loads(body["input"]), dict(timeframe="weekly", decision="deferred",
                                                            reason=self.plan["detail"]))

    def test_deduplicates_across_refreshes_and_tickers_but_updates_changed_decision(self):
        local = summaries.fallback(self.plan)
        self.assertEqual(summaries.summary_status(self.plan), (local, True))
        self.assertEqual(summaries.summary_status(dict(self.plan, symbol="ANOTHER", price=45)), (local, True))
        self.submit.assert_called_once()
        future, _ = next(iter(summaries._cache.values()))
        future.set_result("The portfolio is full, so the weekly plan is on hold.")
        self.assertEqual(summaries.summary_status(self.plan), (future.result(), False))
        self.assertTrue(summaries.summary_status(dict(self.plan, detail="Fresh regular-session quote unavailable."))[1])
        self.assertEqual(self.submit.call_count, 2)

    def test_local_fallback_without_key_or_known_reason(self):
        unknown = dict(self.plan, detail="Private broker message.")
        self.assertEqual(summaries.summary_status(unknown), (summaries.fallback(unknown), False))
        self.settings.assert_not_called()
        self.settings.return_value = ("", "gpt-test")
        self.assertEqual(summaries.summary_status(self.plan), (summaries.fallback(self.plan), False))
        self.submit.assert_not_called()

    def test_http_poll_uses_the_current_decision_and_same_origin(self):
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.enterContext(patch.object(Handler, "log_message"))
        snapshot = dict(plans=[self.plan])
        self.enterContext(patch("watchlist_dashboard.read_snapshot", return_value=snapshot))
        conn = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
        self.addCleanup(conn.close)
        headers = {"X-Selector-Decision": decision_key(self.plan),
                   "Origin": f"http://127.0.0.1:{server.server_port}"}

        def poll(headers):
            conn.request("POST", "/selector-summary", headers=headers)
            response = conn.getresponse()
            return response.status, response.read()

        self.assertEqual(poll(headers | {"Origin": "https://elsewhere.invalid"})[0], 403)
        self.submit.assert_not_called()
        status, body = poll(headers)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), dict(text=summaries.fallback(self.plan), pending=True))
        future, _ = next(iter(summaries._cache.values()))
        sentence = "The weekly plan is on hold because all five portfolio slots are in use."
        future.set_result(sentence)
        self.assertEqual(json.loads(poll(headers)[1]), dict(text=sentence, pending=False))
        self.plan.update(state="submitted")
        self.assertEqual(poll(headers)[0], 403)
        self.submit.assert_called_once()

    def test_failed_or_invalid_generation_is_cached_temporarily(self):
        self.assertTrue(summaries.summary_status(self.plan)[1])
        fn, *args = self.submit.call_args.args
        invented_mode = {"type": "output_text", "text": "The weekly decision was deferred in shadow mode."}
        for reply in (RuntimeError(), {"output": []},
                      {"output": [{"type": "message", "content": [invented_mode]}]},
                      {"output": [{"type": "message", "content": [{"type": "output_text", "text": "<x>"}]}]}):
            with self.subTest(reply=reply), patch.object(summaries, "_post", side_effect=[reply]):
                self.assertIsNone(fn(*args))
        future, started = next(iter(summaries._cache.values()))
        future.set_result(None)
        self.assertEqual(summaries.summary_status(self.plan), (summaries.fallback(self.plan), False))
        self.submit.assert_called_once()
        with patch.object(summaries, "monotonic", return_value=started + summaries._RETRY_SECONDS):
            self.assertTrue(summaries.summary_status(self.plan)[1])


if __name__ == "__main__":
    unittest.main()
