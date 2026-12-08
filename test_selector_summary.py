from collections import OrderedDict
from concurrent.futures import Future
import json
import unittest
from unittest.mock import patch

import selector_summary as summaries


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

    def test_failed_or_invalid_generation_is_cached_temporarily(self):
        self.assertTrue(summaries.summary_status(self.plan)[1])
        fn, *args = self.submit.call_args.args
        for reply in (RuntimeError(), {"output": []},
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
