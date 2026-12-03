import json
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from alpaca import AlpacaError
from watchlist_monitor import WatchlistMonitor, monitor_lock, run_watchlist


def watchlist(*symbols):
    return dict(id="watchlist-id", name="DR1", symbols=list(symbols), assets=[], exists=True)


def result(state="clear", *, quote=None, throttled=False):
    evidence = json.dumps(dict(events=[dict(kind="setup")])) if state == "match" else None
    return state, 1000, evidence, [], quote, throttled


class WatchlistMonitorTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("watchlist_monitor.report"))
        self.selection = SimpleNamespace(version="weekly")
        self.enterContext(patch("watchlist_monitor.market_selection", return_value=self.selection))

    def monitor(self):
        return WatchlistMonitor(submit_paper=False)

    def test_once_saves_matching_shortlist_and_monitors_existing_outside_screen_without_database(self):
        inspected = []
        def inspect(row, selection, *, setup_only):
            self.assertTrue(setup_only)
            inspected.append(row)
            return result("match" if row[0] == "AAPL" else "clear")
        with (patch("watchlist_monitor.ensure_watchlist", return_value=watchlist("OLD")),
              patch("watchlist_monitor.load_watchlist", return_value=watchlist("OLD")),
              patch("watchlist_monitor.add_symbols", return_value=watchlist("AAPL", "OLD")) as add,
              patch("watchlist_monitor.universe", return_value={"AAPL", "SMALL"}),
              patch("watchlist_monitor.stock_fundamentals", return_value={"AAPL": (3e9, 100), "SMALL": (1e6, 100)}),
              patch("watchlist_monitor.inspect_symbol", side_effect=inspect),
              patch("watchlist_monitor.time.sleep"),
              patch("watchlist_monitor.monitor_lock", return_value=nullcontext()),
              patch("sqlite3.connect", side_effect=AssertionError("No database should be opened"))):
            self.assertEqual(run_watchlist(True, submit_paper=False), 0)
        self.assertEqual([row[0] for row in inspected], ["OLD", "AAPL"])
        self.assertFalse(inspected[0][3])
        self.assertTrue(inspected[1][3])
        add.assert_called_once_with(["AAPL"])

    def test_failed_addition_remains_pending_and_is_retried_then_confirmed(self):
        monitor = self.monitor()
        monitor.pending = {"AAPL", "MSFT"}
        with patch("watchlist_monitor.add_symbols", side_effect=[AlpacaError("offline"), watchlist("AAPL", "MSFT")]) as add:
            monitor.sync(100)
            self.assertEqual(monitor.pending, {"AAPL", "MSFT"})
            monitor.sync(120)
            self.assertEqual(add.call_count, 1)
            monitor.sync(160)
        self.assertFalse(monitor.pending)
        self.assertEqual(monitor.members, {"AAPL", "MSFT"})
        self.assertNotIn("sync", monitor.failures)

    def test_partial_acknowledgment_keeps_unconfirmed_symbols(self):
        monitor = self.monitor()
        monitor.pending = {"AAPL", "MSFT"}
        with patch("watchlist_monitor.add_symbols", return_value=watchlist("AAPL")):
            monitor.sync(100)
        self.assertEqual(monitor.pending, {"MSFT"})
        self.assertIn("sync", monitor.failures)

    def test_rejected_ticker_does_not_starve_later_pending_additions(self):
        monitor = self.monitor()
        monitor.pending = {"BAD", "MSFT"}
        with patch("watchlist_monitor.add_symbols", side_effect=AlpacaError("Unsupported stock")) as add:
            monitor.sync(100)
            monitor.sync(160)
        self.assertEqual(add.call_args_list[0].args[0], ["BAD", "MSFT"])
        self.assertEqual(add.call_args_list[1].args[0], ["MSFT", "BAD"])
        self.assertEqual(monitor.pending, {"BAD", "MSFT"})

    def test_read_failure_preserves_members_but_blocks_entries(self):
        monitor = self.monitor()
        monitor.members = {"AAPL"}
        monitor.watchlist_ready = True
        with patch("watchlist_monitor.load_watchlist", side_effect=AlpacaError("offline")):
            monitor.refresh_watchlist(100)
        self.assertEqual(monitor.members, {"AAPL"})
        self.assertFalse(monitor.watchlist_ready)
        self.assertEqual(monitor.due(100, self.selection), ["AAPL"])

    def test_membership_reloaded_every_minute_and_external_removal_respected(self):
        monitor = self.monitor()
        with (patch("watchlist_monitor.ensure_watchlist", return_value=watchlist("AAPL")),
              patch("watchlist_monitor.load_watchlist", return_value=watchlist("MSFT")) as load):
            monitor.refresh_watchlist(100)
            monitor.refresh_watchlist(159)
            load.assert_not_called()
            monitor.refresh_watchlist(160)
        self.assertEqual(monitor.members, {"MSFT"})

    def test_monitor_prioritizes_members_and_rescans_after_fifteen_minutes(self):
        monitor = self.monitor()
        monitor.members = {"Z"}
        monitor.eligible = {"A", "B"}
        monitor.screen_ready = True
        self.assertEqual(monitor.due(100, self.selection), ["Z", "A", "B"])
        monitor.save("Z", result(), self.selection, 100)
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
        monitor.save("NEW", result("match"), self.selection, 101)
        self.assertFalse(monitor.pending)

    def test_fundamentals_fallback_uses_every_listing(self):
        monitor = self.monitor()
        with (patch("watchlist_monitor.universe", return_value={"AAPL", "MSFT"}),
              patch("watchlist_monitor.stock_fundamentals", side_effect=ValueError("bad")),
              patch("watchlist_monitor.yahoo_fundamentals", return_value={"AAPL": (3e9, 100)}) as fallback):
            monitor.refresh_screen(100)
        self.assertEqual(fallback.call_args.args[0], {"AAPL", "MSFT"})
        self.assertEqual(monitor.eligible, {"AAPL"})
        self.assertTrue(monitor.screen_ready)

    def test_execution_submits_fresh_discoveries_before_adding_acknowledged_members(self):
        monitor = self.monitor()
        monitor.executor = Mock()
        monitor.executor.decisions = []
        monitor.executor.has_entry.return_value = False
        monitor.executor.entry_state.return_value = "rejected"
        monitor.members = {"AAPL", "STALE", "SMALL"}
        monitor.eligible = {"AAPL", "STALE", "UNSAVED"}
        monitor.fundamentals = {s: (3e9, 100) for s in monitor.eligible}
        monitor.screened_at = 900
        monitor.screen_ready = monitor.watchlist_ready = True
        for symbol in monitor.members | monitor.eligible:
            monitor.save(symbol, result("match"), self.selection, 100 if symbol == "STALE" else 999)
        monitor.check_execution(1000)
        candidates = monitor.executor.execute.call_args.args[0]
        self.assertEqual([c["symbol"] for c in candidates], ["AAPL", "UNSAVED"])
        self.assertFalse(monitor.pending)
        self.assertEqual(candidates[0]["market_cap"], 3e9)
        self.assertEqual(candidates[0]["screened_at"], 900)
        self.assertEqual(monitor.executor.execute.call_args.kwargs,
                         {"allow_entries": False, "watchlist": {"AAPL", "STALE"}})
        self.assertIn("ranking", monitor.failures)
        monitor.save("STALE", result("clear"), self.selection, 1000)
        monitor.check_execution(1000, force=True)
        self.assertTrue(monitor.executor.execute.call_args.kwargs["allow_entries"])
        self.assertNotIn("ranking", monitor.failures)
        self.assertIn("entry:UNSAVED", monitor.failures)
        monitor.executor.has_entry.return_value = True
        monitor.check_execution(1000, force=True)
        self.assertEqual(monitor.pending, {"UNSAVED"})
        self.assertNotIn("entry:UNSAVED", monitor.failures)
        monitor.watchlist_only = True
        self.assertEqual([c["symbol"] for c in monitor.candidates(1000)], ["AAPL"])
        monitor.watchlist_ready = False
        monitor.check_execution(1001, force=True)
        self.assertFalse(monitor.executor.execute.call_args.kwargs["allow_entries"])

    def test_once_ranks_all_twelve_saved_symbols_and_reports_submission_failures(self):
        names = ["STK" + suffix for suffix in "ABCDEFGHIJKL"]
        observed = []
        quotes = {symbol: dict(symbol=symbol, price=40 + i, quote_time=1000, currency="USD")
                  for i, symbol in enumerate(names)}
        quotes[names[-1]] = None

        def inspect(row, selection, *, setup_only):
            observed.append(row[0])
            return result("match", quote=quotes[row[0]])

        for rejected, expected in ((False, 0), (True, 1)):
            with self.subTest(rejected=rejected):
                observed.clear()
                executor = Mock()
                executor.decisions = []
                executor.has_entry.side_effect = lambda symbol, stamp: symbol == names[-1]
                executor.entry_state.side_effect = lambda symbol, stamp: (
                    "rejected" if rejected and symbol == names[0] else "deferred")
                complete_batches = []
                def execute(candidates, *, allow_entries, watchlist):
                    if allow_entries:
                        self.assertCountEqual(observed, names)
                        self.assertCountEqual(watchlist, names)
                        self.assertEqual({c["symbol"]: c["quote"] for c in candidates}, quotes)
                        complete_batches.append(len(candidates))
                    return "Paper execution checked."
                executor.execute.side_effect = execute
                with (patch("watchlist_execution.PaperExecutor", return_value=executor),
                      patch("watchlist_monitor.ensure_watchlist", return_value=watchlist(*names)),
                      patch("watchlist_monitor.universe", side_effect=AssertionError("Unexpected discovery")),
                      patch("watchlist_monitor.stock_fundamentals", return_value={s:(3e9, 100) for s in names}),
                      patch("watchlist_monitor.inspect_symbol", side_effect=inspect),
                      patch("watchlist_monitor.time.sleep"),
                      patch("watchlist_monitor.monitor_lock", return_value=nullcontext())):
                    self.assertEqual(run_watchlist(True, watchlist_only=True), expected)
                self.assertTrue(complete_batches)
                self.assertEqual(set(complete_batches), {12})

    def test_capacity_deferred_discoveries_remain_in_watchlist(self):
        monitor = self.monitor()
        monitor.executor = Mock()
        monitor.executor.decisions = []
        monitor.executor.has_entry.return_value = False
        monitor.executor.entry_state.return_value = "deferred"
        monitor.eligible = {"NEW"}
        monitor.fundamentals = {"NEW": (3e9, 100)}
        monitor.screen_ready = monitor.watchlist_ready = True
        monitor.screened_at = 100
        monitor.save("NEW", result("match"), self.selection, 100)
        monitor.check_execution(100)
        self.assertEqual(monitor.pending, {"NEW"})
        self.assertFalse(monitor.failures)

    def test_repeated_member_checks_leave_room_for_discovery(self):
        monitor = self.monitor()
        monitor.executor = Mock()
        monitor.screen_ready = True
        monitor.members = {"MEM" + suffix for suffix in "ABCDEF"}
        monitor.eligible = monitor.members | {"NEW"}
        for symbol in monitor.members:
            monitor.save(symbol, result(), self.selection, 100)
        batch = monitor.due(1000, self.selection)
        self.assertEqual(len(batch), 4)
        self.assertIn("NEW", batch)

    def test_once_reports_scan_and_sync_failures(self):
        for state in ("unavailable", "match"):
            with (self.subTest(state=state),
                  patch("watchlist_monitor.ensure_watchlist", return_value=watchlist()),
                  patch("watchlist_monitor.universe", return_value={"AAPL"}),
                  patch("watchlist_monitor.stock_fundamentals", return_value={"AAPL": (3e9, 100)}),
                  patch("watchlist_monitor.add_symbols", side_effect=AlpacaError("offline")),
                  patch("watchlist_monitor.inspect_symbol", return_value=result(state)),
                  patch("watchlist_monitor.time.sleep"),
                  patch("watchlist_monitor.monitor_lock", return_value=nullcontext())):
                self.assertEqual(run_watchlist(True, submit_paper=False), 1)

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
