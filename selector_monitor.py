"""Two rule-based analysts and one account-wide trade selector."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import time

from alpaca import AlpacaError
from alpaca_watchlist import load_watchlist
from langfuse_trace import export_selector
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
        super().__init__(submit_paper=False, watchlist_only=watchlist_only)
        self.mode = mode
        self.selector = PaperExecutor(max_new_orders)
        self.lists = Watchlists(read_snapshot())
        self.trace = {}
        self.last_trace = None
        self.unavailable = set()

    def refresh_watchlist(self, now):
        if not self.watchlist_only:
            self.members = {symbol for _, symbol in self.lists.active}
            self.watchlist_ready = True
        elif now >= self.next_watchlist:
            self.next_watchlist = now + 60
            try:
                members = set(load_watchlist()["symbols"])
                if members != self.members:
                    self.next_screen = 0
                    self.screen_ready = False
                self.members = members
                self.watchlist_ready = True
            except AlpacaError:
                self.watchlist_ready = False

    def observe(self, symbol, frames, selection, now):
        self.checked[symbol] = (now, selection.version)
        if any(row[0] == "unavailable" for row in frames.values()):
            self.unavailable.add(symbol)
        else:
            self.unavailable.discard(symbol)
        if self.screen_ready and symbol in self.eligible and selection.version == STRATEGY:
            for frame, result in frames.items():
                self.lists.observe(symbol, frame, result, now)

    def check_execution(self, now, *, force=False, allow_entries=True):
        if not force and now < self.next_execution:
            return
        self.next_execution = now + 60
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
                decisions = self.selector.select(candidates, shadow=self.mode == "shadow",
                                                 allow_entries=ready and not remaining)
                self.lists.apply(decisions, time.time())
                self.failures.discard("selector")
            except Exception as exc:
                self.failures.add("selector")
                report("selector_unavailable", error=type(exc).__name__)
                status = "Selection incomplete. Check broker and price feed availability."
                for plan in self.lists.active.values():
                    plan.update(state="deferred", detail=status, price=None, gap_pct=None)
        snapshot = self.lists.snapshot(self.mode, status, time.time())
        # Commit removal IDs before any optional telemetry request.
        write_snapshot(snapshot)
        self.publish_trace(snapshot, now)
        report("selector", mode=self.mode, plans=len(candidates), detail=status)

    def publish_trace(self, snapshot, start):
        # Details originate from fixed selector rules, never broker error bodies.
        # Emit on decision changes, not every quote tick.
        rows = snapshot["plans"] + snapshot["removed"][:30]
        decisions = sorted((p["plan_id"], p["frame"], p["state"], p["detail"]) for p in rows)
        if decisions != self.last_trace:
            self.last_trace = decisions
            self.trace = {}
            try:
                config = langfuse_settings()
                if config:
                    self.trace = export_selector(config, self.mode, start, snapshot["updated"], decisions)
            except Exception:
                self.trace = {"langfuse_status": "unavailable"}
        if self.trace:
            snapshot.update(self.trace)
            write_snapshot(snapshot)


def run_selector(mode, *, once=False, watchlist_only=False, max_new_orders=None):
    # A shadow worker can coexist with the original weekly worker. Paper
    # execution must hold BOTH locks, including the original account lock.
    with (monitor_lock(8767), monitor_lock() if mode == "paper" else nullcontext(),
          ThreadPoolExecutor(max_workers=SCAN_WORKERS) as pool):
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
            results = list(pool.map(lambda row: inspect_frames(row, selection), rows))
            for symbol, frames in zip(symbols, results, strict=True):
                worker.observe(symbol, frames, selection, time.time())
            if any(r[5] for frames in results for r in frames.values()):
                time.sleep(60)
            elif not once:
                time.sleep(.25)
