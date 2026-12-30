import json
import time
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from alpaca import AlpacaError
from watchlist_monitor import monitor_lock
from selector_monitor import SelectorMonitor, run_selector
from weekly import STRATEGY


class WatchlistMonitorTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("watchlist_monitor.report"))
        self.report = self.enterContext(patch("selector_monitor.report"))
        self.selection = SimpleNamespace(version=STRATEGY)
        self.enterContext(patch("selector_monitor.market_selection", return_value=self.selection))
        self.sessions = self.enterContext(patch("selector_monitor.confirmation_sessions",
                                                return_value={"daily": "1970-01-01", "weekly": "1970-01-01"}))
        self.enterContext(patch("selector_monitor.read_snapshot", return_value=None))
        self.write = self.enterContext(patch("selector_monitor.write_snapshot"))
        self.enterContext(patch("selector_monitor.langfuse_settings", return_value=None))
        executor = self.enterContext(patch("selector_monitor.PaperExecutor")).return_value
        executor.capacity = dict(held_count=0, reserved_count=0, reserved_symbols=[], free_slots=5)
        self.select = executor.select
        self.select.return_value = []
        self.publish = self.enterContext(patch("selector_monitor.publish_selector_watchlists"))
        self.cloud = self.enterContext(patch("selector_monitor.read_selector_watchlists", return_value={}))
        self.enterContext(patch("selector_monitor.SYNC_DISABLED")).is_file.return_value = False

    def monitor(self):
        return SelectorMonitor("shadow", False, None)

    def test_blocked_primary_save_pauses_activity_and_retries_only_the_snapshot(self):
        worker = SelectorMonitor("paper", False, None)
        worker.screen_ready = worker.watchlist_ready = True
        worker.eligible = {"ABC"}
        raw = json.dumps(dict(strategy=STRATEGY, entry="100", target="110", stop="95"))
        worker.observe("ABC", {"weekly": ("match", 100, raw, [], None, False)}, self.selection, 100)
        self.select.return_value = [dict(frame="weekly", symbol="ABC", bar=100, state="removed",
                                         detail="A newer completed candle superseded this setup.")]
        self.write.side_effect = [PermissionError("locked"), PermissionError("locked"), None, None]
        worker.check_execution(100)
        pending = worker.pending_snapshot
        self.assertEqual(pending["removed"][0]["symbol"], "ABC")
        self.assertFalse(worker.recorded_removals)
        self.assertEqual(self.report.call_args.args[0], "selector_save_failed")
        worker.refresh_watchlist(150)
        self.cloud.assert_not_called()
        worker.check_execution(159)
        self.write.assert_called_once()
        worker.check_execution(160)
        worker.check_execution(220)
        self.assertIsNone(worker.pending_snapshot)
        self.assertEqual(self.report.call_args.args[0], "selector_save_recovered")
        self.assertEqual(worker.recorded_removals, {("weekly", "ABC", 100)})
        self.assertEqual(self.write.call_count, 3)
        self.assertTrue(all(c.args[0] is pending for c in self.write.call_args_list))
        self.select.assert_called_once()
        self.publish.assert_not_called()
        self.select.return_value = []
        worker.check_execution(280)
        self.assertEqual(self.select.call_count, 2)
        self.assertEqual(self.select.call_args.kwargs["cancel_retired"], (("weekly", "ABC", 100),))
        self.publish.assert_called_once()

    def test_optional_trace_failure_preserves_committed_decision_and_sync(self):
        worker = SelectorMonitor("paper", False, None)
        worker.screen_ready = worker.watchlist_ready = True
        worker.checked_for_sync["daily"].add("ABC")
        self.write.side_effect = [None, PermissionError("locked")]
        with patch("selector_monitor.workflow", return_value=nullcontext({"langfuse_trace_id": "a"*32})):
            worker.check_execution(100)
        self.assertIsNone(worker.pending_snapshot)
        self.select.assert_called_once()
        self.assertNotIn("langfuse_trace_id", self.write.call_args_list[0].args[0])
        self.assertIn("langfuse_trace_id", self.write.call_args_list[1].args[0])
        self.assertEqual(self.report.call_args_list[0].args[0], "selector_trace_save_failed")
        self.publish.assert_called_once()

    def test_once_returns_failure_without_repeating_a_failed_save_or_selector(self):
        self.write.side_effect = PermissionError("locked")
        with (patch("selector_monitor.monitor_lock", return_value=nullcontext()),
              patch("watchlist_monitor.universe", return_value=set()),
              patch("watchlist_monitor.stock_fundamentals", return_value={})):
            self.assertEqual(run_selector("paper", once=True), 1)
        self.write.assert_called_once()
        self.select.assert_called_once()
        self.publish.assert_not_called()

    def test_once_waits_for_all_screened_names_and_routes_both_frames_to_selector(self):
        symbols = {f"NAME{i}" for i in range(12)}
        calls = Mock()
        calls.attach_mock(self.publish, "publish")
        calls.attach_mock(self.select, "rank")
        raw = json.dumps(dict(strategy=STRATEGY, entry="100", target="110", stop="95"))
        match = ("match", 100, raw, [], None, False)
        with (patch("selector_monitor.monitor_lock", return_value=nullcontext()),
              patch("watchlist_monitor.universe", return_value=symbols),
              patch("watchlist_monitor.stock_fundamentals", return_value={s:(3e9,100) for s in symbols}),
              patch("selector_monitor.inspect_frames", return_value=dict(daily=match,weekly=match)),
              patch("sqlite3.connect", side_effect=AssertionError("Unexpected SQLite access"))):
            self.assertEqual(run_selector("paper", once=True), 0)
        self.select.assert_called_once()
        self.assertEqual(self.select.call_args.kwargs, dict(shadow=False, allow_entries=True, cancel_retired=()))
        self.assertEqual(len(self.select.call_args.args[0]), 24)
        self.assertEqual(calls.method_calls[-1][0], "rank")
        for frame in ("daily", "weekly"):
            batches = [c.kwargs["checked_symbols"][frame] for c in self.publish.call_args_list]
            self.assertEqual(set.union(*batches), symbols)
            self.assertEqual(sum(map(len, batches)), len(symbols))

    def test_startup_prioritizes_remote_confirmations_without_creating_local_plans(self):
        self.cloud.side_effect = [{"weekly": ["PARR"]}, AlpacaError("offline"), {"daily": ["NEXT"]}]
        worker = self.monitor()
        worker.eligible = {"AAA", "PARR", "NEXT"}
        worker.fundamentals = {s: (3e9, 100) for s in worker.eligible}
        worker.screen_ready = True
        worker.refresh_watchlist(100)
        self.assertEqual(worker.due(100, self.selection)[0], "PARR")
        worker.refresh_watchlist(159)
        self.cloud.assert_called_once()
        worker.refresh_watchlist(160)
        self.assertEqual(worker.members, {"PARR"})
        worker.refresh_watchlist(220)
        self.assertEqual(worker.members, {"NEXT"})
        self.assertFalse(worker.lists.active)
        self.select.assert_not_called()
        self.publish.assert_not_called()

    def test_startup_reviews_cloud_before_screen_and_only_removes_verified_inactive_frame(self):
        worker = SelectorMonitor("paper", False, None)
        self.cloud.return_value = {"daily": ["FIZZ", "ZM"], "weekly": ["FIZZ"]}
        raw = json.dumps(dict(strategy=STRATEGY, entry="100", target="110", stop="95"))
        clear = ("clear", 100, None, [], None, False)
        match = ("match", 100, raw, [], None, False)
        missing = ("unavailable", None, None, [], None, False)

        def inspect(row, selection):
            self.assertTrue(row[3])  # Never use synthetic clears from an unscreened scan.
            return {"daily": clear if row[0] == "FIZZ" else missing, "weekly": match}

        with patch("selector_monitor.inspect_frames", side_effect=inspect) as read:
            worker.refresh_watchlist(100)
        self.assertEqual(read.call_count, 2)
        self.publish.assert_called_once_with({"plans": []}, checked_symbols={"daily": {"FIZZ"}, "weekly": set()})
        worker.check_execution(101, allow_entries=False)
        saved = self.write.call_args.args[0]
        self.assertEqual(saved["plans"], [])
        self.assertEqual(saved["removed"], [])
        preview, = saved["verified"]
        self.assertEqual((preview["frame"], preview["symbol"], preview["state"]), ("weekly", "FIZZ", "verifying"))
        self.assertFalse(worker.checked)
        self.select.assert_not_called()

    def test_before_screen_failure_and_stale_or_incomplete_prices_cannot_remove_members(self):
        self.cloud.return_value = {"daily": ["FIZZ"], "weekly": ["FIZZ"]}
        self.sessions.side_effect = [AlpacaError("no calendar"), {"daily": "1970-01-02", "weekly": "1970-01-01"}]
        worker = self.monitor()
        with patch("selector_monitor.inspect_frames", return_value={
                "daily": ("clear", 100, None, [], None, False),
                "weekly": ("insufficient", 100, None, [], None, False)}) as read:
            worker.refresh_watchlist(100)
            read.assert_not_called()
            worker.refresh_watchlist(160)
            read.assert_called_once()
        self.publish.assert_not_called()
        self.assertFalse(worker.verified)
        self.assertFalse(worker.lists.removed)

    def test_pre_screen_sync_failure_rechecks_before_retry_and_respects_disabled_sync(self):
        worker = self.monitor()
        self.cloud.return_value = {"daily": ["FIZZ"]}
        self.publish.side_effect = [AlpacaError("offline"), None]
        with patch("selector_monitor.inspect_frames", return_value={
                "daily": ("clear", 100, None, [], None, False)}) as read:
            worker.refresh_watchlist(100)
            self.assertIn("watchlist_sync", worker.failures)
            worker.refresh_watchlist(160)
            self.assertNotIn("watchlist_sync", worker.failures)
            with patch("selector_monitor.SYNC_DISABLED") as disabled:
                disabled.is_file.return_value = True
                worker.refresh_watchlist(220)
            self.assertEqual(read.call_count, 3)
        self.assertEqual(self.publish.call_count, 2)
        self.select.assert_not_called()

    def test_screen_recovery_rescans_members_and_removes_known_screen_failures(self):
        worker = self.monitor()
        worker.members = {"FIZZ", "ZM"}
        worker.watchlist_ready = True
        worker.observe("FIZZ", {"daily": ("clear", 100, None, [], None, False)}, self.selection, 100)
        with (patch("watchlist_monitor.universe", return_value=worker.members),
              patch("watchlist_monitor.stock_fundamentals", return_value={"FIZZ": (3e9, 30), "ZM": (1, 10)})):
            worker.refresh_screen(110)
        self.assertIn("FIZZ", worker.due(111, self.selection))
        worker.check_execution(112)
        self.publish.assert_called_once()
        self.assertEqual(self.publish.call_args.kwargs["checked_symbols"], {"daily": {"ZM"}, "weekly": {"ZM"}})

    def test_routine_screen_keeps_current_checks_for_account_reconciliation(self):
        worker = SelectorMonitor("paper", False, None)
        worker.screen_ready = worker.watchlist_ready = True
        worker.eligible = {"FIZZ"}
        worker.checked = {"FIZZ": (100, STRATEGY)}
        with (patch("watchlist_monitor.universe", return_value={"FIZZ"}),
              patch("watchlist_monitor.stock_fundamentals", return_value={"FIZZ": (3e9, 30)})):
            worker.refresh_screen(110)
        self.assertEqual(worker.due(111, self.selection), [])
        worker.check_execution(112)
        self.select.assert_called_once_with([], shadow=False, allow_entries=True, cancel_retired=())

    def test_pending_review_rotates_failed_names_and_skips_previously_retired_matches(self):
        worker = self.monitor()
        self.cloud.return_value = {"daily": ["A", "B", "C", "D", "E"]}
        worker.lists.removed["daily", "E", 100] = {"removed_at": 101}

        def inspect(row, selection):
            if row[0] == "E":
                return {"daily": ("match", 100, None, [], None, False)}
            return {"daily": ("unavailable", None, None, [], None, False)}

        with patch("selector_monitor.inspect_frames", side_effect=inspect) as read:
            worker.refresh_watchlist(100)
            self.assertEqual(read.call_count, 4)
            self.publish.assert_not_called()
            worker.refresh_watchlist(160)
        self.publish.assert_called_once_with({"plans": []}, checked_symbols={"daily": {"E"}, "weekly": set()})
        self.assertFalse(worker.verified)

    def test_outdated_screened_frame_cannot_add_or_clear_a_membership(self):
        worker = self.monitor()
        worker.screen_ready = worker.watchlist_ready = True
        worker.eligible = {"FIZZ"}
        self.sessions.return_value = {"daily": "1970-01-02", "weekly": "1970-01-01"}
        raw = json.dumps(dict(strategy=STRATEGY, entry="100", target="110", stop="95"))
        for state in ("match", "clear"):
            worker.observe("FIZZ", {"daily": (state, 100, raw, [], None, False)}, self.selection, 100)
        worker.check_execution(101)
        self.assertFalse(worker.lists.active)
        self.assertFalse(worker.lists.removed)
        self.publish.assert_not_called()
        self.select.assert_not_called()

    def test_account_check_failure_does_not_block_retry_of_an_analyst_confirmation(self):
        worker = self.monitor()
        worker.screen_ready = worker.watchlist_ready = True
        worker.eligible = {"PARR"}
        raw = json.dumps(dict(strategy=STRATEGY, entry="100", target="110", stop="95"))
        new = worker.observe("PARR", {"weekly": ("match", 100, raw, [], None, False)}, self.selection, 100)
        self.assertEqual(new, ["weekly"])
        self.publish.side_effect = [AlpacaError("timeout"), None]
        scope = {"daily": set(), "weekly": {"PARR"}}
        worker.publish_completed_scan({"plans": list(worker.lists.active.values())}, scope)
        self.select.side_effect = AlpacaError("account unavailable")
        worker.check_execution(160, force=True)
        self.assertIn("selector", worker.failures)
        self.assertNotIn("watchlist_sync", worker.failures)
        self.assertEqual(self.publish.call_count, 2)
        self.assertEqual(self.publish.call_args.kwargs["checked_symbols"], scope)

    def test_sync_retries_checked_frames_while_unavailable_frames_stay_untouched(self):
        worker = self.monitor()
        worker.screen_ready = worker.watchlist_ready = True
        worker.eligible = {"AAPL", "MSFT"}
        worker.observe("AAPL", {"daily": ("clear", 100, None, [], None, False),
                               "weekly": ("unavailable", None, None, [], None, False)}, self.selection, 100)
        self.publish.side_effect = [AlpacaError("offline"), None]
        worker.check_execution(100, force=True)
        self.assertIn("watchlist_sync", worker.failures)
        worker.check_execution(160, force=True)
        self.assertNotIn("watchlist_sync", worker.failures)
        worker.check_execution(220, force=True)
        self.assertEqual(self.publish.call_count, 2)
        for call in self.publish.call_args_list:
            self.assertEqual(call.kwargs["checked_symbols"], {"daily": {"AAPL"}, "weekly": set()})

    def test_selector_removal_between_scans_updates_only_its_timeframe(self):
        worker = self.monitor()
        worker.screen_ready = worker.watchlist_ready = True
        worker.eligible = {"AAPL"}
        raw = json.dumps(dict(strategy=STRATEGY, entry="100", target="110", stop="95"))
        worker.observe("AAPL", {"weekly": ("match", 100, raw, [], None, False)}, self.selection, 100)
        worker.check_execution(100, force=True)
        self.publish.reset_mock()
        self.select.return_value = [dict(frame="weekly", symbol="AAPL", bar=100, state="removed",
                                         detail="Price is more than 2% above this entry.")]
        worker.check_execution(160, force=True)
        self.publish.assert_called_once()
        self.assertEqual(self.publish.call_args.args[0]["plans"], [])
        self.assertEqual(self.publish.call_args.kwargs["checked_symbols"], {"daily": set(), "weekly": {"AAPL"}})

    def test_watchlist_only_is_read_only_and_membership_failure_blocks_entries(self):
        monitor = SelectorMonitor("shadow", True, None)
        with patch("selector_monitor.load_watchlist", side_effect=[
                dict(symbols=["AAPL"]), AlpacaError("offline"), dict(symbols=["MSFT"])]) as load:
            monitor.refresh_watchlist(100)
            monitor.refresh_watchlist(159)
            load.assert_called_once()
            monitor.refresh_watchlist(160)
            self.assertFalse(monitor.watchlist_ready)
            self.assertEqual(monitor.members, {"AAPL"})
            monitor.refresh_watchlist(220)
            self.assertEqual(monitor.members, {"MSFT"})
            self.assertFalse(monitor.screen_ready)

    def test_each_selection_pass_records_its_decision_without_market_or_account_values(self):
        from langfuse_trace import workflow
        monitor = self.monitor()
        signal = dict(strategy=STRATEGY, entry="199.57", stop="180", target="240")
        monitor.screen_ready = True
        monitor.eligible = {"PRIVATE"}
        match = ("match", 100, json.dumps(signal), [], None, False)
        with patch("langfuse_trace._send", return_value={"langfuse_status": "accepted"}) as scan_export:
            with workflow("DR1 market scan", config=("https://example.invalid", "pk", "sk")):
                monitor.observe("PRIVATE", {"daily": match}, self.selection, 99)
        _, analyst, update, handoff = scan_export.call_args.args[-1]
        self.assertEqual((update["parentSpanId"], handoff["parentSpanId"]), (analyst["spanId"], analyst["spanId"]))
        self.assertEqual(handoff["name"], "Publish plan to Trade Selector")
        reference = monitor.lists.active["daily", "PRIVATE"]["plan_id"]
        self.assertIn(reference, repr(handoff))
        self.select.return_value = [dict(frame="daily", symbol="PRIVATE", bar=100, state="deferred",
                                         detail="Waiting for a fresh scan.", price="199.57")]
        with (patch("selector_monitor.langfuse_settings", return_value=("https://example.invalid","pk","sk")),
              patch("langfuse_trace._send", side_effect=lambda config, scope, trace_id, spans:
                    dict(langfuse_status="accepted", langfuse_trace_id=trace_id)) as send):
            monitor.check_execution(100, force=True)
            monitor.check_execution(101, force=True)
        self.assertEqual(send.call_count, 2)
        self.assertNotEqual(send.call_args_list[0].args[2], send.call_args_list[1].args[2])
        for call in send.call_args_list:
            root, selector, event = call.args[-1]
            self.assertEqual((selector["name"], event["name"]), ("Trade Selector", "Daily · deferred"))
            self.assertEqual((selector["parentSpanId"], event["parentSpanId"]), (root["spanId"], selector["spanId"]))
            self.assertIn(reference, repr(event))
            for value in ("PRIVATE", "199.57"):
                self.assertNotIn(value, repr(call.args[-1]))
        monitor.check_execution(102, force=True)
        self.assertNotIn("langfuse_trace_id", self.write.call_args.args[0])

    def test_monitor_prioritizes_members_and_rescans_after_fifteen_minutes(self):
        monitor = self.monitor()
        monitor.members = {"Z"}
        monitor.eligible = {"A", "B"}
        monitor.screen_ready = True
        self.assertEqual(monitor.due(100, self.selection), ["Z", "A", "B"])
        monitor.observe("Z", {}, self.selection, 100)
        self.assertEqual(monitor.due(999, self.selection), ["A", "B"])
        self.assertEqual(monitor.due(1000, self.selection), ["Z", "A", "B"])
        self.assertEqual(monitor.due(1000, self.selection, once=True), ["A", "B"])

    def test_paper_rechecks_every_minute_even_between_setups(self):
        worker = SelectorMonitor("paper", False, None)
        worker.screen_ready = worker.watchlist_ready = True
        worker.selector.capacity = dict(held_count=4, reserved_count=1, reserved_symbols=["E"], free_slots=0)
        worker.check_execution(100)
        worker.check_execution(159)
        self.select.assert_called_once_with([], shadow=False, allow_entries=True, cancel_retired=())
        self.assertEqual(self.write.call_args.args[0]["capacity"]["held_count"], 4)
        worker.selector.capacity = dict(held_count=5, reserved_count=0, reserved_symbols=[], free_slots=0)
        worker.check_execution(160)
        self.assertEqual(self.select.call_count, 2)
        self.assertEqual(self.write.call_args.args[0]["capacity"]["held_count"], 5)
        worker.selector.capacity = None
        worker.check_execution(220)
        self.assertNotIn("capacity", self.write.call_args.args[0])
        self.assertIn("reconciliation incomplete", self.write.call_args.args[0]["status"])

    def test_only_explicit_retirements_in_scope_reach_paper_worker(self):
        worker = SelectorMonitor("paper", True, None)
        worker.members = {"OLD"}
        worker.screen_ready = worker.watchlist_ready = True
        for symbol in ("OLD", "OTHER"):
            worker.lists.removed["daily", symbol, 123] = dict(
                frame="daily", symbol=symbol, bar=123, plan_id="abc", removed_at=time.time(), detail="Retired")
        worker.eligible = {"OLD"}
        worker.check_execution(100)
        self.select.assert_not_called()
        worker.checked["OLD"] = (101, STRATEGY)
        worker.check_execution(160)
        self.assertEqual(self.select.call_args.kwargs["cancel_retired"], (("daily", "OLD", 123),))

    def test_paper_reconciles_recorded_removals_after_restart_even_if_no_plans_remain(self):
        worker = SelectorMonitor("paper", False, None)
        worker.screen_ready = worker.watchlist_ready = True
        worker.eligible = {"OLD"}
        raw = json.dumps(dict(strategy=STRATEGY, entry="100", target="110", stop="95"))
        worker.observe("OLD", {"weekly": ("match", 100, raw, [], None, False)}, self.selection, 100)
        self.select.return_value = [dict(frame="weekly", symbol="OLD", bar=100, state="removed",
                                         detail="A newer completed candle superseded this setup.")]
        worker.check_execution(100)
        self.assertEqual(self.select.call_args.kwargs["cancel_retired"], ())
        saved = self.write.call_args.args[0]
        self.assertEqual(saved["plans"], [])
        self.select.return_value = []
        with patch("selector_monitor.read_snapshot", return_value=saved):
            restored = SelectorMonitor("paper", False, None)
        restored.screen_ready = restored.watchlist_ready = True
        restored.check_execution(160)
        self.select.assert_called_with([], shadow=False, allow_entries=True,
                                       cancel_retired=(("weekly", "OLD", 100),))

    def test_screen_failure_keeps_monitoring_members_without_admitting_candidates(self):
        monitor = self.monitor()
        monitor.members = {"AAPL"}
        monitor.eligible = {"NEW"}
        monitor.screen_ready = True
        with patch("watchlist_monitor.universe", side_effect=OSError("offline")):
            monitor.refresh_screen(100)
        self.assertFalse(monitor.screen_ready)
        self.assertEqual(monitor.due(100, self.selection), ["AAPL"])
        monitor.observe("NEW", {"daily": ("match",)}, self.selection, 101)
        self.assertFalse(monitor.lists.active)

    def test_fundamentals_fallback_uses_every_listing(self):
        monitor = self.monitor()
        with (patch("watchlist_monitor.universe", return_value={"AAPL", "MSFT"}),
              patch("watchlist_monitor.stock_fundamentals", side_effect=ValueError("bad")),
              patch("watchlist_monitor.yahoo_fundamentals", return_value={"AAPL": (3e9, 100)}) as fallback):
            monitor.refresh_screen(100)
        self.assertEqual(fallback.call_args.args[0], {"AAPL", "MSFT"})
        self.assertEqual(monitor.eligible, {"AAPL"})
        self.assertTrue(monitor.screen_ready)

    def test_port_lock_rejects_second_worker_and_closes_on_exit(self):
        lock = Mock()
        lock.__enter__ = Mock(return_value=lock)
        lock.__exit__ = Mock(return_value=False)
        lock.bind.side_effect = OSError("address in use")
        with patch("watchlist_monitor.socket.socket", return_value=lock), self.assertRaisesRegex(RuntimeError, "already running"):
            with monitor_lock():
                self.fail("Lock should not be acquired")
        lock.__exit__.assert_called_once()


if __name__ == "__main__":
    unittest.main()
