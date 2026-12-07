"""Market discovery, screening and local worker exclusion for the trade selector."""
import json
import socket
import time
from contextlib import contextmanager
from langfuse_trace import call_tool
from http.client import HTTPException

from market_scan import (SCAN_INTERVAL, SCAN_WORKERS, screen_limits,
                         stock_fundamentals, universe, yahoo_fundamentals)


FEED_ERRORS = (HTTPException, OSError, ValueError, KeyError, TypeError, IndexError)


def report(status, **values):
    print(json.dumps(dict(status=status, **values)), flush=True)


@contextmanager
def monitor_lock(port=8766):
    """One local watchlist executor; the OS releases this lock after a crash."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as lock:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            lock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            lock.bind(("127.0.0.1", port))
        except OSError:
            raise RuntimeError(f"A watchlist monitor is already running, or local port {port} is occupied.") from None
        yield


class WatchlistMonitor:
    """Market screening and scan scheduling shared by the two analysts."""

    def __init__(self, *, watchlist_only=False):
        self.watchlist_only = watchlist_only
        self.members = set()
        self.checked = {}
        self.fundamentals = {}
        self.eligible = set()
        self.screened_at = None
        self.screen_ready = False
        self.watchlist_ready = False
        self.next_screen = self.next_watchlist = self.next_execution = 0
        self.failures = set()

    def refresh_screen(self, now):
        if now < self.next_screen:
            return
        self.next_screen = now + 600
        try:
            symbols = self.members if self.watchlist_only else call_tool("load_stock_universe", universe)
            try:
                fundamentals = call_tool("stock_fundamentals", stock_fundamentals)
            except FEED_ERRORS:
                def progress(completed, total):
                    self.refresh_watchlist(time.time())
                    self.check_execution(time.time(), allow_entries=False)
                    report("screening", completed=completed, total=total)
                fundamentals = call_tool("yahoo_fundamentals", yahoo_fundamentals, symbols, progress)
            cap, price = screen_limits()
            self.fundamentals = {s: fundamentals[s] for s in symbols & fundamentals.keys()}
            self.eligible = {s for s, (value, last) in self.fundamentals.items()
                             if value >= cap and last >= price}
            self.screened_at = time.time()
            self.screen_ready = True
            self.next_screen = self.screened_at + 86400
            self.failures.discard("screen")
            report("screened", listings=len(symbols), eligible=len(self.eligible))
        except FEED_ERRORS as exc:
            self.screen_ready = False
            self.failures.add("screen")
            report("screen_unavailable", error=type(exc).__name__)

    def due(self, now, selection, *, once=False):
        targets = self.members | (self.eligible if self.screen_ready else set())
        if self.watchlist_only:
            targets = self.members
        due = sorted((s for s in targets if s not in self.checked or
                      (not once and (self.checked[s][1] != selection.version or
                                     now - self.checked[s][0] >= SCAN_INTERVAL))),
                     key=lambda s: (self.checked.get(s, (0,))[0], s))
        members = [s for s in due if s in self.members]
        discoveries = [s for s in due if s not in self.members]
        # Finish the initial watchlist first. During a long-running scan a new
        # listing can still be checked when many saved names are due together.
        limit = SCAN_WORKERS
        if (not once and discoveries and SCAN_WORKERS > 1
                and all(s in self.checked for s in self.members & self.eligible)):
            limit -= 1
        batch = members[:limit]
        return batch + discoveries[:SCAN_WORKERS - len(batch)]
