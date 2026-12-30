from collections import OrderedDict
from concurrent.futures import Future
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
import math
from threading import Thread
import time
import unittest
from unittest.mock import patch

import selector_summary as summaries
from dashboard import FIXTURE, Handler
from market_scan import evaluate
from selector_panel import decision_key
from watchlist_dashboard import request_selector_summary, scanner_page
from weekly import STRATEGY


class SelectorSummaryTests(unittest.TestCase):
    def setUp(self):
        self.plan = dict(symbol="PRIVATE", frame="weekly", bar=100, state="deferred",
                         evidence=dict(confirmation="Bullish Pin", entry_type="pullback", entry="PRIVATE"),
                         detail="Waiting: five-symbol portfolio limit reached.",
                         risk={"qty": 0, "reserved_symbols": ["PRIVATE"]}, plan_id="PRIVATE", account_id="PRIVATE")
        self.enterContext(patch.object(summaries, "_cache", OrderedDict()))
        self.settings = self.enterContext(patch.object(summaries, "settings", return_value=("secret", "gpt-test")))
        self.submit = self.enterContext(patch.object(summaries._pool, "submit", side_effect=lambda *args: Future()))

    def test_only_public_facts_and_no_tools_in_generation(self):
        text = "The weekly Bullish Pin reclaimed support for a planned pullback entry, deferred because the portfolio is full."
        message = {"type": "message", "content": [{"type": "output_text", "text": text}]}
        with patch.object(summaries, "_post", return_value={"output": [message]}) as post:
            fallback, pending = summaries.summary_status(self.plan)
            self.assertTrue(pending)
            self.assertIn("Bullish Pin", fallback)
            self.assertIn("pullback entry", fallback)
            self.assertIn("Five-symbol portfolio limit reached", fallback)
            fn, *args = self.submit.call_args.args
            self.assertEqual(fn(*args), text)
            key, body = post.call_args.args
            self.assertEqual(key, "secret")
            self.assertFalse(body["store"])
            self.assertNotIn("PRIVATE", json.dumps(body))
            self.assertNotIn("tools", body)
            facts = json.loads(body["input"])
            self.assertIn("Bullish Pin", facts["setup"])
            self.assertIn("pullback entry", facts["setup"])
            self.assertEqual(facts, dict(timeframe="weekly", setup=summaries.setup_description(self.plan),
                                         decision="deferred", reason=self.plan["detail"]))

    def test_deduplicates_across_refreshes_and_tickers_but_updates_changed_decision(self):
        local = summaries.fallback(self.plan)
        self.assertEqual(summaries.summary_status(self.plan), (local, True))
        self.assertEqual(summaries.summary_status(dict(self.plan, symbol="ANOTHER", price=45)), (local, True))
        self.submit.assert_called_once()
        future, _ = next(iter(summaries._cache.values()))
        future.set_result("The portfolio is full, so the weekly plan is on hold.")
        self.assertEqual(summaries.summary_status(self.plan), (future.result(), False))
        self.assertTrue(summaries.summary_status(dict(self.plan, detail="Fresh regular-session quote unavailable."))[1])
        changed = dict(self.plan, evidence=dict(self.plan["evidence"], entry_type="breakout"))
        self.assertNotEqual(decision_key(changed), decision_key(self.plan))
        self.assertTrue(summaries.summary_status(changed)[1])
        self.assertEqual(self.submit.call_count, 3)

    def test_older_setup_or_decision_wording_stays_local_but_allows_a_summary(self):
        unknown = dict(self.plan, detail="PRIVATE broker message.", state="PRIVATE_STATE",
                       evidence=dict(confirmation="PRIVATE formation", entry_type="PRIVATE entry"))
        local, pending = summaries.summary_status(unknown)
        self.assertTrue(pending)
        self.assertIn("PRIVATE broker message.", local)
        facts = json.loads(self.submit.call_args.args[-1])
        self.assertEqual(set(facts), {"timeframe", "setup"})
        self.assertIn("sweep below support", facts["setup"])
        self.assertNotIn("PRIVATE", json.dumps(facts))

    def test_local_fallback_without_key(self):
        self.settings.return_value = ("", "gpt-test")
        self.assertEqual(summaries.summary_status(self.plan), (summaries.fallback(self.plan), False))
        self.submit.assert_not_called()

    def test_reserved_slots_keep_the_local_reason_with_generation_enabled(self):
        plan = dict(self.plan, detail="Waiting for a reserved portfolio slot to open.",
                    risk=dict(code="slots_reserved", held_count=4, reserved_count=1, free_slots=0))
        text, pending = summaries.summary_status(plan)
        self.assertFalse(pending)
        self.assertIn("The plan is deferred. Waiting for a reserved portfolio slot to open.", text)
        self.submit.assert_not_called()

    def test_generated_membership_message_describes_the_rule_without_inventing_a_formation(self):
        member = dict(symbol="SYNC", frame="daily")
        self.assertTrue(summaries.summary_status(member)[1])
        generate, *args = self.submit.call_args.args
        rule = "The daily DR1 watchlist tracks a sweep and reclaim of support. The confirming candle is unavailable locally."
        for text, expected in ((rule, rule), ("The daily plan is deferred.", None),
                               ("A Bullish Pin reclaimed support on the daily chart.", None)):
            message = {"type": "message", "content": [{"type": "output_text", "text": text}]}
            with self.subTest(text=text), patch.object(summaries, "_post", return_value={"output": [message]}):
                self.assertEqual(generate(*args), expected)

    def confirmed_plan(self):
        bars = [[i*86400, low, high, opening, close, 1000]
                for i, (opening, high, low, close) in enumerate(FIXTURE[:7])]
        _, stamp, payload = evaluate(bars, 7*86400)
        evidence = dict(json.loads(payload), strategy=STRATEGY)
        return dict(self.plan, symbol="SYNC", bar=stamp, checked=time.time(), evidence=evidence,
                    **{k: evidence[k] for k in ("entry", "stop", "target")})

    def test_summaries_require_current_local_confirmation_and_matching_membership(self):
        cloud = self.enterContext(patch("watchlist_dashboard.read_selector_watchlists",
                                        return_value={"daily": ["SYNC"], "weekly": ["SYNC"]}))
        snapshot = self.enterContext(patch("watchlist_dashboard.read_snapshot", return_value=None))
        self.enterContext(patch("watchlist_dashboard._last_memberships", None))
        for view in ("all", "daily", "weekly"):
            with self.subTest(view=view):
                self.assertNotIn("data-selector-summary=", scanner_page("SYNC", view))
                self.assertIsNone(request_selector_summary(decision_key(dict(symbol="SYNC", frame=view))))
        self.assertEqual(cloud.call_count, 3)
        self.submit.assert_not_called()

        plan = self.confirmed_plan()
        snapshot.return_value = dict(plans=[plan], removed=[], updated=time.time(), mode="shadow", status="Ready")
        handle = decision_key(plan)
        for view in ("all", "weekly"):
            self.assertIn(f'data-selector-summary="{handle}"', scanner_page("SYNC", view))
        self.assertNotIn("data-selector-summary=", scanner_page("SYNC", "daily"))
        self.assertIn("Bullish Pin", request_selector_summary(handle)["text"])
        plan["checked"] = 0
        self.assertIsNone(request_selector_summary(handle))
        pending = dict(plan, checked=time.time(), state="verifying", detail="Waiting for market screening.")
        snapshot.return_value["verified"] = [pending]
        self.assertIn("Bullish Pin", request_selector_summary(decision_key(pending))["text"])
        plan["checked"] = time.time()
        self.assertIsNone(request_selector_summary(decision_key(pending)))

        # A successful empty broker read also invalidates a still-saved local plan.
        cloud.return_value = {"daily": [], "weekly": []}
        self.assertNotIn("data-selector-summary=", scanner_page("SYNC"))
        self.assertIsNone(request_selector_summary(handle))
        self.assertEqual(self.submit.call_count, 2)

    def test_http_poll_uses_the_current_decision_and_same_origin(self):
        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.enterContext(patch.object(Handler, "log_message"))
        self.plan = self.confirmed_plan()
        snapshot = dict(plans=[self.plan])
        self.enterContext(patch("watchlist_dashboard.read_snapshot", return_value=snapshot))
        self.enterContext(patch("watchlist_dashboard._last_memberships", None))
        self.enterContext(patch("watchlist_dashboard.read_selector_watchlists",
                                return_value={"weekly": [self.plan["symbol"]]}))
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
        # Subtracting this start time from its deadline rounds below 300.
        clock = self.enterContext(patch.object(summaries, "monotonic", return_value=212.05))
        self.assertTrue(summaries.summary_status(self.plan)[1])
        fn, *args = self.submit.call_args.args
        invented_mode = {"type": "output_text", "text": "The weekly pullback entry was deferred in shadow mode."}
        for reply in (RuntimeError(), {"output": []},
                      {"output": [{"type": "message", "content": [invented_mode]}]},
                      {"output": [{"type": "message", "content": [{"type": "output_text", "text": "<x>"}]}]}):
            with self.subTest(reply=reply), patch.object(summaries, "_post", side_effect=[reply]):
                self.assertIsNone(fn(*args))
        future, started = next(iter(summaries._cache.values()))
        future.set_result(None)
        deadline = started + summaries._RETRY_SECONDS
        clock.return_value = math.nextafter(deadline, -math.inf)
        self.assertEqual(summaries.summary_status(self.plan), (summaries.fallback(self.plan), False))
        self.submit.assert_called_once()
        clock.return_value = deadline
        self.assertTrue(summaries.summary_status(self.plan)[1])
        self.assertTrue(summaries.summary_status(self.plan)[1])
        self.assertEqual(self.submit.call_count, 2)


if __name__ == "__main__":
    unittest.main()
