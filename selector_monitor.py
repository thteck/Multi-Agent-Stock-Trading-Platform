"""Schedule the daily and weekly analysts, trade selection and portfolio risk checks."""
from concurrent.futures import ThreadPoolExecutor
import time

from alpaca import AlpacaError
from alpaca_watchlist import load_watchlist, publish_selector_watchlists, read_selector_watchlists
from langfuse_trace import call_tool, observe, with_context, workflow
from market_scan import inspect_frames, SCAN_INTERVAL, SCAN_WORKERS
from review_config import langfuse_settings
from selector_store import PATH, Watchlists, key, read_snapshot, write_snapshot
from signal_selection import market_selection, session_date
from watchlist_execution import PaperExecutor, confirmation_sessions
from watchlist_monitor import WatchlistMonitor, monitor_lock, report
from weekly import DAY, STRATEGY


SYNC_DISABLED = PATH.with_name("publish-watchlists.disabled")


def _current_result(frame, result, sessions):
    """An outdated 'clear' is no more conclusive than a failed price read."""
    if result[0] in ("match", "clear", "below_price"):
        if not result[1] or session_date(result[1]).isoformat() != sessions.get(frame):
            return "unavailable", None, None, [], None, False
    return result


def review_memberships(members, selection, sessions, removed):
    """Check existing (frame, symbol) pairs without admitting any order candidates."""
    verified = Watchlists(None)
    inactive = {"daily": set(), "weekly": set()}
    if selection.version != STRATEGY or not sessions:
        return verified.active, inactive
    # Run the actual pattern rules here. Passing eligible=False to the normal
    # scanner would produce a synthetic clear before fundamentals are available.
    def inspect(symbol):
        return inspect_frames((symbol, None, None, True), selection)

    symbols = sorted({symbol for _, symbol in members})
    with ThreadPoolExecutor(max_workers=SCAN_WORKERS) as pool:
        for symbol, frames in zip(symbols, pool.map(with_context(inspect), symbols), strict=True):
            for frame, row in frames.items():
                if (frame, symbol) not in members:
                    continue
                result = _current_result(frame, row, sessions)
                state, bar = result[:2]
                if state in ("clear", "below_price") or (state == "match" and (frame, symbol, bar) in removed):
                    inactive[frame].add(symbol)
                elif state == "match":
                    verified.observe(symbol, frame, result, time.time())
                    verified.active[frame, symbol].update(
                        state="verifying", detail="Confirmed on the latest candle. Waiting for market screening.")
    return verified.active, inactive


class SelectorMonitor(WatchlistMonitor):
    """Run local discovery and optionally publish completed analyst lists."""

    def __init__(self, mode, watchlist_only, max_new_orders):
        if mode not in ("shadow", "paper"):
            raise ValueError("Unknown selector mode.")
        super().__init__(watchlist_only=watchlist_only)
        self.mode = mode
        self.selector = PaperExecutor(max_new_orders)
        try:
            self.lists = Watchlists(read_snapshot())
        except OSError as exc:
            raise RuntimeError(f"Cannot read {PATH.name}. Check file access before restarting the selector.") from exc
        self.pending_snapshot = None
        self.recorded_removals = set(self.lists.removed)
        self.unavailable = set()
        self.cloud_members = set()
        self.verified = {}
        self.reviewed_at = {}
        self.sessions = {}
        self.next_calendar = 0
        self.checked_for_sync = {"daily": set(), "weekly": set()}
        self.screened_out_for_sync = set()

    def _sessions(self, now):
        if now >= self.next_calendar:
            try:
                self.sessions = confirmation_sessions()
            except (AlpacaError, ValueError, TypeError, KeyError, AttributeError):
                self.sessions = {}
                report("calendar_unavailable")
            # The daily and weekly releases change only at UTC midnight.
            complete = self.sessions.get("daily") and self.sessions.get("weekly")
            self.next_calendar = min(now + (SCAN_INTERVAL if complete else 60), (now // DAY + 1) * DAY)
        return self.sessions

    def _review_memberships(self, lists, now):
        # Screened names already have a scheduled analyst check. Verify every
        # other published name even during a slow or failed market-wide screen.
        members = {(frame, symbol) for frame, symbols in lists.items() for symbol in symbols}
        self.verified = {pair: p for pair, p in self.verified.items()
                         if pair in members and key(p) not in self.lists.removed
                         and 0 <= now - p["checked"] < SCAN_INTERVAL and p["checked"] // DAY == now // DAY}
        due = {pair for pair in members - self.verified.keys()
               if not self.screen_ready or pair[1] not in self.fundamentals}
        if not due:
            return
        selection = market_selection()
        if selection.version != STRATEGY:
            return
        # Limit blocking history reads to one batch. Rotate failed reads behind
        # unchecked names so a single bad feed cannot monopolize the worker.
        self.reviewed_at = {s: stamp for s, stamp in self.reviewed_at.items() if s in self.cloud_members}
        symbols = sorted({s for _, s in due}, key=lambda s: (self.reviewed_at.get(s, 0), s))[:SCAN_WORKERS]
        due = {pair for pair in due if pair[1] in symbols}
        verified, inactive = review_memberships(due, selection, self._sessions(now), self.lists.removed)
        self.reviewed_at.update(dict.fromkeys(symbols, now))
        self.verified.update(verified)
        if any(inactive.values()):
            # Only these individual confirmed clears are in scope. No orders,
            # local retirement records or memberships on the other frame change.
            self.publish_completed_scan({"plans": []}, inactive)

    def refresh_watchlist(self, now):
        if self.pending_snapshot is not None:
            return  # The fundamentals progress callback can also reach this path.
        if not self.watchlist_only:
            if now >= self.next_watchlist:
                self.next_watchlist = now + 60
                try:
                    lists = read_selector_watchlists()
                    self.cloud_members = set().union(*lists.values())
                    if self.screen_ready:
                        self.screened_out_for_sync.update((self.cloud_members & self.fundamentals.keys()) - self.eligible)
                    self._review_memberships(lists, now)
                except AlpacaError as exc:
                    report("watchlist_read_failed", detail=str(exc))
            # Prioritize tickers confirmed elsewhere. They still need a local scan
            # and the normal eligibility checks before they can become candidates.
            self.members = self.cloud_members | {symbol for _, symbol in self.lists.active}
            self.watchlist_ready = True
        elif now >= self.next_watchlist:
            self.next_watchlist = now + 60
            try:
                with workflow("DR1 watchlist refresh", config=langfuse_settings(), scope="dr1.scan", background=True):
                    members = set(call_tool("load_watchlist", load_watchlist)["symbols"])
                if members != self.members:
                    self.next_screen = 0
                    self.screen_ready = False
                self.members = members
                self.watchlist_ready = True
            except AlpacaError:
                self.watchlist_ready = False

    def refresh_screen(self, now):
        if now >= self.next_screen:
            previously_eligible = self.eligible if self.screen_ready else set()
            self.screen_ready = False
            with workflow("DR1 market screen", config=langfuse_settings(), scope="dr1.scan", background=True):
                super().refresh_screen(now)
            if self.screen_ready:
                # Recheck names previously scanned without eligibility. Preserve
                # genuine checks across routine daily fundamentals refreshes.
                for symbol in self.eligible - previously_eligible:
                    self.checked.pop(symbol, None)
                self.screened_out_for_sync = self.fundamentals.keys() - self.eligible
                self.verified = {k: p for k, p in self.verified.items() if k[1] not in self.screened_out_for_sync}
                for checked in self.checked_for_sync.values():
                    checked.intersection_update(self.eligible)

    def observe(self, symbol, frames, selection, now):
        confirmations = []
        self.checked[symbol] = (now, selection.version)
        eligible = self.screen_ready and symbol in self.eligible and selection.version == STRATEGY
        if eligible:
            sessions = self._sessions(now)
            frames = {frame: _current_result(frame, result, sessions) for frame, result in frames.items()}
        if any(row[0] == "unavailable" for row in frames.values()):
            self.unavailable.add(symbol)
        else:
            self.unavailable.discard(symbol)
        if eligible:
            for frame, result in frames.items():
                self.verified.pop((frame, symbol), None)
                with observe(frame.title() + " Analyst", "agent"):
                    previous = self.lists.active.get((frame, symbol))
                    last_checked_bar = previous["bar"] if previous and previous["checked"] else None
                    call_tool("update_" + frame + "_watchlist", self.lists.observe, symbol, frame, result, now)
                    plan = self.lists.active.get((frame, symbol))
                    checked = self.checked_for_sync[frame]
                    if (result[0] in ("match", "clear", "below_price") and result[1]
                            and (not plan or result[1] >= plan["bar"])):
                        checked.add(symbol)
                    else:
                        checked.discard(symbol)
                    if result[0] == "match" and plan and plan["bar"] == result[1]:
                        if result[1] != last_checked_bar:
                            confirmations.append(frame)
                        with observe("Publish plan to Trade Selector", "event", plan_id=plan["plan_id"]):
                            pass
        return confirmations

    def check_execution(self, now, *, force=False, allow_entries=True):
        if not force and now < self.next_execution:
            return
        self.next_execution = now + 60
        if self.pending_snapshot is not None:
            # Retry only persistence. The previous decision may already have
            # reached the broker, so never replay it to fix a local file error.
            self._commit_snapshot(self.pending_snapshot)
            return
        with workflow("DR1 trade selector · " + self.mode, config=langfuse_settings(),
                      scope="dr1.selector", independent=True) as delivery:
            snapshot, ready_to_sync = self._select_and_save(now, allow_entries)
        if self.pending_snapshot is not None:
            return
        if delivery:
            try:
                write_snapshot({**snapshot, **delivery})
            except OSError as exc:
                # The primary snapshot is already safe. Only trace metadata is missing.
                report("selector_trace_save_failed", error=type(exc).__name__)
        if ready_to_sync and (any(self.checked_for_sync.values()) or self.screened_out_for_sync):
            scope = {frame: checked | self.screened_out_for_sync for frame, checked in self.checked_for_sync.items()}
            self.publish_completed_scan(snapshot, scope)
        report("selector", mode=self.mode, plans=len(snapshot["plans"]), detail=snapshot["status"],
               submitted=sum(plan["state"] == "submitted" for plan in snapshot["plans"]))

    def _commit_snapshot(self, snapshot):
        try:
            write_snapshot(snapshot)
        except OSError as exc:
            self.pending_snapshot = snapshot
            report("selector_save_failed", error=type(exc).__name__,
                   detail="Cannot save selector.json. Scanning and order changes paused until the save succeeds.")
            return
        self.recorded_removals = set(self.lists.removed)
        if self.pending_snapshot is not None:
            self.pending_snapshot = None
            report("selector_save_recovered")

    def publish_completed_scan(self, snapshot, scope):
        if not SYNC_DISABLED.is_file():
            try:
                publish_selector_watchlists(snapshot, checked_symbols=scope)
            except AlpacaError as exc:
                self.failures.add("watchlist_sync")
                report("watchlist_sync_failed", detail=str(exc))
                return  # Leave this pass pending for the next selector check.
            report("watchlists_synced", plans=len(snapshot["plans"]))
        self.failures.discard("watchlist_sync")
        self.screened_out_for_sync.difference_update(scope["daily"] & scope["weekly"])
        for frame, checked in self.checked_for_sync.items():
            checked.difference_update(scope[frame])

    def _select_and_save(self, now, allow_entries):
        remaining = self.eligible - self.checked.keys()
        ready = allow_entries and self.screen_ready and self.watchlist_ready
        if market_selection().version != STRATEGY:
            ready = False
            status = "Selection paused. DR1 rules mode is required."
        elif not ready:
            status = "Waiting for market screening and the scan universe."
        elif remaining:
            status = f"Initial scan · {len(self.eligible)-len(remaining)} of {len(self.eligible)} checked. Ranking pending."
        else:
            status = f"{len(self.eligible)} screened tickers · {len(self.unavailable)} with unavailable data."
        candidates = []
        for plan in list(self.lists.active.values()):
            symbol = plan["symbol"]
            if ready and symbol in self.fundamentals and symbol not in self.eligible:
                self.lists.retire(plan, "Ticker no longer passes the market screen.", now)
                continue
            cap, price = self.fundamentals.get(symbol, (0, 0))
            checked = plan["checked"] if ready and symbol in self.eligible else 0
            candidates.append(dict(plan, market_cap=cap, last_price=price, checked=checked,
                                   screened_at=self.screened_at or 0))
        # A completed analyst observation can be mirrored while the initial
        # market-wide ranking still waits for other tickers.
        capacity = None
        can_select = ready and not remaining
        if candidates or (self.mode == "paper" and can_select):
            try:
                with observe("Trade Selector", "agent"):
                    retired = ()
                    if self.mode == "paper" and can_select:
                        retired = tuple(
                            (frame, symbol, bar) for frame, symbol, bar in self.lists.removed
                            if (not self.watchlist_only or symbol in self.members)
                            and self.lists.active.get((frame, symbol), {}).get("bar") != bar)
                    decisions = self.selector.select(candidates, shadow=self.mode == "shadow",
                                                     allow_entries=can_select, cancel_retired=retired)
                    capacity = self.selector.capacity
                    self.lists.apply(decisions, time.time())
                    for row in decisions:
                        if row["state"] != "removed":
                            plan = self.lists.active[row["frame"], row["symbol"]]
                            with observe(row["frame"].title() + " · " + row["state"], "event",
                                         plan_id=plan["plan_id"], reason=row["detail"]):
                                pass
                if self.mode == "paper" and can_select and capacity is None:
                    status = "Paper account reconciliation incomplete. Retrying on the next check."
                    self.failures.add("selector")
                else:
                    self.failures.discard("selector")
            except Exception as exc:
                # Publishing a confirmed setup does not require an account decision.
                self.failures.add("selector")
                report("selector_unavailable", error=type(exc).__name__)
                status = "Selection incomplete. Check broker and price feed availability."
                for plan in self.lists.active.values():
                    plan.update(state="deferred", detail=status, price=None, gap_pct=None, risk=None)
        snapshot = self.lists.snapshot(self.mode, status, time.time())
        if self.verified:
            snapshot["verified"] = [p for p in self.verified.values() if key(p) not in self.lists.removed]
        if capacity is not None:
            snapshot["capacity"] = capacity
        for retired_key in self.lists.removed.keys() - self.recorded_removals:
            removed = self.lists.removed[retired_key]
            # A fresh selector quote can retire a plan between analyst scans.
            self.checked_for_sync[removed["frame"]].add(removed["symbol"])
            with observe(removed["frame"].title() + " · removed", "event",
                         plan_id=removed["plan_id"], reason=removed["detail"]):
                pass
        # Commit removal IDs before any optional telemetry request.
        self._commit_snapshot(snapshot)
        return snapshot, ready


def run_selector(mode, *, once=False, watchlist_only=False, max_new_orders=None):
    # Both modes share the same watchlists and must have a single writer.
    with monitor_lock(), ThreadPoolExecutor(max_workers=SCAN_WORKERS) as pool:
        worker = SelectorMonitor(mode, watchlist_only, max_new_orders)
        while True:
            now = time.time()
            if worker.pending_snapshot is None:
                worker.refresh_watchlist(now)
                worker.refresh_screen(now)
            worker.check_execution(time.time())
            if worker.pending_snapshot is not None:
                if once:
                    return 1
                time.sleep(5)
                continue
            selection = market_selection()
            symbols = worker.due(time.time(), selection, once=once)
            if not symbols:
                if once:
                    worker.check_execution(time.time(), force=True)
                    return int(bool(worker.pending_snapshot or worker.failures or worker.unavailable
                                    or not worker.watchlist_ready))
                time.sleep(5)
                continue
            rows = [(s, None, None, worker.screen_ready and s in worker.eligible) for s in symbols]
            confirmations = {"daily": set(), "weekly": set()}
            with workflow("DR1 market scan", config=langfuse_settings(), scope="dr1.scan", background=True):
                results = list(pool.map(with_context(lambda row: inspect_frames(row, selection)), rows))
                for symbol, frames in zip(symbols, results, strict=True):
                    for frame in worker.observe(symbol, frames, selection, time.time()):
                        confirmations[frame].add(symbol)
            if worker.watchlist_ready and any(confirmations.values()) and "watchlist_sync" not in worker.failures:
                worker.publish_completed_scan({"plans": list(worker.lists.active.values())}, confirmations)
            if any(r[5] for frames in results for r in frames.values()):
                time.sleep(60)
            elif not once:
                time.sleep(.25)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Configure Alpaca watchlist publishing for this local checkout.")
    parser.add_argument("action", choices=("sync-on", "sync-off"))
    if parser.parse_args().action == "sync-on":
        SYNC_DISABLED.unlink(missing_ok=True)
        print("Alpaca watchlist sync enabled for analyst scans.")
    else:
        SYNC_DISABLED.parent.mkdir(parents=True, exist_ok=True)
        SYNC_DISABLED.touch()
        print("Alpaca watchlist publishing disabled.")
