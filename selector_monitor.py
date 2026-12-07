"""Schedule the daily and weekly analysts, trade selection and portfolio risk checks."""
from concurrent.futures import ThreadPoolExecutor
import time

from alpaca import AlpacaError
from alpaca_watchlist import load_watchlist
from langfuse_trace import call_tool, observe, with_context, workflow
from market_scan import inspect_frames, SCAN_WORKERS
from review_config import langfuse_settings
from selector_store import Watchlists, read_snapshot, write_snapshot
from signal_selection import market_selection
from watchlist_execution import PaperExecutor
from watchlist_monitor import WatchlistMonitor, monitor_lock, report
from weekly import STRATEGY


class SelectorMonitor(WatchlistMonitor):
    """Reuse discovery and scan scheduling, never sync memberships to Alpaca."""

    def __init__(self, mode, watchlist_only, max_new_orders):
        if mode not in ("shadow", "paper"):
            raise ValueError("Unknown selector mode.")
        super().__init__(watchlist_only=watchlist_only)
        self.mode = mode
        self.selector = PaperExecutor(max_new_orders)
        self.lists = Watchlists(read_snapshot())
        self.recorded_removals = set(self.lists.removed)
        self.unavailable = set()

    def refresh_watchlist(self, now):
        if not self.watchlist_only:
            self.members = {symbol for _, symbol in self.lists.active}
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
            with workflow("DR1 market screen", config=langfuse_settings(), scope="dr1.scan", background=True):
                super().refresh_screen(now)

    def observe(self, symbol, frames, selection, now):
        self.checked[symbol] = (now, selection.version)
        if any(row[0] == "unavailable" for row in frames.values()):
            self.unavailable.add(symbol)
        else:
            self.unavailable.discard(symbol)
        if self.screen_ready and symbol in self.eligible and selection.version == STRATEGY:
            for frame, result in frames.items():
                with observe(frame.title() + " Analyst", "agent"):
                    call_tool("update_" + frame + "_watchlist", self.lists.observe, symbol, frame, result, now)
                    plan = self.lists.active.get((frame, symbol))
                    if result[0] == "match" and plan and plan["bar"] == result[1]:
                        with observe("Publish plan to Trade Selector", "event", plan_id=plan["plan_id"]):
                            pass

    def check_execution(self, now, *, force=False, allow_entries=True):
        if not force and now < self.next_execution:
            return
        self.next_execution = now + 60
        with workflow("DR1 trade selector · " + self.mode, config=langfuse_settings(),
                      scope="dr1.selector", independent=True) as delivery:
            snapshot = self._select_and_save(now, allow_entries)
        if delivery:
            snapshot.update(delivery)
            write_snapshot(snapshot)
        report("selector", mode=self.mode, plans=len(snapshot["plans"]), detail=snapshot["status"],
               submitted=sum(plan["state"] == "submitted" for plan in snapshot["plans"]))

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
        if candidates:
            try:
                with observe("Trade Selector", "agent"):
                    decisions = self.selector.select(candidates, shadow=self.mode == "shadow",
                                                     allow_entries=ready and not remaining)
                    self.lists.apply(decisions, time.time())
                    for row in decisions:
                        if row["state"] != "removed":
                            plan = self.lists.active[row["frame"], row["symbol"]]
                            with observe(row["frame"].title() + " · " + row["state"], "event",
                                         plan_id=plan["plan_id"], reason=row["detail"]):
                                pass
                self.failures.discard("selector")
            except Exception as exc:
                self.failures.add("selector")
                report("selector_unavailable", error=type(exc).__name__)
                status = "Selection incomplete. Check broker and price feed availability."
                for plan in self.lists.active.values():
                    plan.update(state="deferred", detail=status, price=None, gap_pct=None, risk=None)
        snapshot = self.lists.snapshot(self.mode, status, time.time())
        for key in self.lists.removed.keys() - self.recorded_removals:
            removed = self.lists.removed[key]
            with observe(removed["frame"].title() + " · removed", "event",
                         plan_id=removed["plan_id"], reason=removed["detail"]):
                pass
        self.recorded_removals = set(self.lists.removed)
        # Commit removal IDs before any optional telemetry request.
        write_snapshot(snapshot)
        return snapshot


def run_selector(mode, *, once=False, watchlist_only=False, max_new_orders=None):
    # Both modes share the same watchlists and must have a single writer.
    with monitor_lock(), ThreadPoolExecutor(max_workers=SCAN_WORKERS) as pool:
        worker = SelectorMonitor(mode, watchlist_only, max_new_orders)
        while True:
            now = time.time()
            worker.refresh_watchlist(now)
            worker.refresh_screen(now)
            worker.check_execution(time.time())
            selection = market_selection()
            symbols = worker.due(time.time(), selection, once=once)
            if not symbols:
                if once:
                    worker.check_execution(time.time(), force=True)
                    return int(bool(worker.failures or worker.unavailable or not worker.watchlist_ready))
                time.sleep(5)
                continue
            rows = [(s, None, None, worker.screen_ready and s in worker.eligible) for s in symbols]
            with workflow("DR1 market scan", config=langfuse_settings(), scope="dr1.scan", background=True):
                results = list(pool.map(with_context(lambda row: inspect_frames(row, selection)), rows))
                for symbol, frames in zip(symbols, results, strict=True):
                    worker.observe(symbol, frames, selection, time.time())
            if any(r[5] for frames in results for r in frames.values()):
                time.sleep(60)
            elif not once:
                time.sleep(.25)
