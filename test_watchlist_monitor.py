import json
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
        self.enterContext(patch("selector_monitor.report"))
        self.selection = SimpleNamespace(version=STRATEGY)
        self.enterContext(patch("selector_monitor.market_selection", return_value=self.selection))
        self.enterContext(patch("selector_monitor.read_snapshot", return_value=None))
        self.write = self.enterContext(patch("selector_monitor.write_snapshot"))
        self.enterContext(patch("selector_monitor.langfuse_settings", return_value=None))
        self.select = self.enterContext(patch("selector_monitor.PaperExecutor.select", return_value=[]))

    def monitor(self):
        return SelectorMonitor("shadow", False, None)

    def test_once_waits_for_all_screened_names_and_routes_both_frames_to_selector(self):
        symbols = {f"NAME{i}" for i in range(12)}
        raw = json.dumps(dict(strategy=STRATEGY, entry="100", target="110", stop="95"))
        match = ("match", 100, raw, [], None, False)
        with (patch("selector_monitor.monitor_lock", return_value=nullcontext()),
              patch("watchlist_monitor.universe", return_value=symbols),
              patch("watchlist_monitor.stock_fundamentals", return_value={s:(3e9,100) for s in symbols}),
              patch("selector_monitor.inspect_frames", return_value=dict(daily=match,weekly=match)),
              patch("sqlite3.connect", side_effect=AssertionError("Unexpected SQLite access"))):
            self.assertEqual(run_selector("paper", once=True), 0)
        self.select.assert_called_once()
        self.assertEqual(self.select.call_args.kwargs, dict(shadow=False, allow_entries=True))
        self.assertEqual(len(self.select.call_args.args[0]), 24)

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

    def test_trace_is_deduplicated_and_contains_no_market_or_account_values(self):
        monitor = self.monitor()
        snapshot = dict(updated=99, plans=[dict(plan_id="abc", frame="daily", state="deferred",
                     detail="Waiting for a fresh scan.", symbol="PRIVATE", price=123)], removed=[])
        with (patch("selector_monitor.langfuse_settings", return_value=True),
              patch("selector_monitor.export_selector", return_value={}) as export):
            monitor.publish_trace(snapshot, 98)
            snapshot["plans"][0]["price"] = 456
            monitor.publish_trace(snapshot, 98)
            export.assert_called_once_with(True, "shadow", 98, 99,
                                           [("abc","daily","deferred","Waiting for a fresh scan.")])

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
