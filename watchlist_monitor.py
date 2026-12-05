"""Discover DR1 signals and monitor the Alpaca watchlist without a local store."""
import json
import socket
import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException

from alpaca import AlpacaError
from alpaca_watchlist import add_symbols, ensure_watchlist, load_watchlist
from market_scan import (SCAN_INTERVAL, SCAN_WORKERS, inspect_symbol, screen_limits,
                         stock_fundamentals, universe, yahoo_fundamentals)
from signal_selection import market_selection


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
    """Only broker membership survives a restart; market observations are rebuilt."""

    def __init__(self, *, submit_paper=True, watchlist_only=False, max_new_orders=None):
        self.watchlist_only = watchlist_only
        self.members = set()
        self.pending = set()
        self.checked = {}
        self.results = {}
        self.fundamentals = {}
        self.eligible = set()
        self.screened_at = None
        self.screen_ready = False
        self.watchlist_ready = False
        self.next_screen = self.next_watchlist = self.next_sync = 0
        self.next_execution = 0
        self.sync_offset = 0
        self.failures = set()
        self.executor = None
        if submit_paper:
            from watchlist_execution import PaperExecutor
            self.executor = PaperExecutor(max_new_orders=max_new_orders)

    def refresh_watchlist(self, now, *, force=False):
        if not force and now < self.next_watchlist:
            return
        self.next_watchlist = now + 60
        try:
            watchlist = load_watchlist() if self.watchlist_ready else ensure_watchlist()
            if not watchlist.get("exists", bool(watchlist.get("id"))):
                watchlist = ensure_watchlist()
            self.members = set(watchlist["symbols"])
            self.pending.difference_update(self.members)
            self.watchlist_ready = True
            self.failures.discard("watchlist")
            report("watchlist", name="DR1", members=len(self.members))
        except AlpacaError as exc:
            self.watchlist_ready = False
            self.failures.add("watchlist")
            report("watchlist_unavailable", error=str(exc))

    def refresh_screen(self, now):
        if now < self.next_screen:
            return
        self.next_screen = now + 600
        try:
            symbols = self.members if self.watchlist_only else universe()
            try:
                fundamentals = stock_fundamentals()
            except FEED_ERRORS:
                def progress(completed, total):
                    self.refresh_watchlist(time.time())
                    self.check_execution(time.time(), allow_entries=False)
                    report("screening", completed=completed, total=total)
                fundamentals = yahoo_fundamentals(symbols, progress)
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

    def sync(self, now, *, force=False):
        if not self.pending or (not force and now < self.next_sync):
            return
        self.next_sync = now + 60
        pending = sorted(self.pending)
        offset = self.sync_offset % len(pending)
        try:
            watchlist = add_symbols(pending[offset:] + pending[:offset])
            self.members = set(watchlist["symbols"])
            self.pending.difference_update(self.members)
            if self.pending:
                raise AlpacaError("Some shortlisted symbols are not yet confirmed in DR1.")
            self.watchlist_ready = True
            self.failures.discard("watchlist")
            self.failures.discard("sync")
            report("shortlist_saved", watchlist="DR1", members=len(self.members))
        except AlpacaError as exc:
            # A permanently unsupported ticker must not starve other additions.
            # The next pass starts elsewhere; successful partial appends are
            # recovered from Alpaca before retrying.
            self.sync_offset += 1
            self.failures.add("sync")
            report("shortlist_sync_pending", symbols=sorted(self.pending), error=str(exc))

    def due(self, now, selection, *, once=False):
        targets = self.members | self.pending | (self.eligible if self.screen_ready else set())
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
        if (self.executor and not once and discoveries and SCAN_WORKERS > 1
                and all(s in self.checked for s in self.members & self.eligible)):
            limit -= 1
        batch = members[:limit]
        return batch + discoveries[:SCAN_WORKERS - len(batch)]

    def save(self, symbol, result, selection, now):
        state, bar, raw, observed, quote, throttled = result
        self.checked[symbol] = (now, selection.version)
        self.results[symbol] = dict(symbol=symbol, bar=bar, evidence=json.loads(raw) if raw else None,
                                    checked=now, state=state, strategy=selection.version, quote=quote)
        if state == "unavailable":
            self.failures.add("scan:" + symbol)
        else:
            self.failures.discard("scan:" + symbol)
        if state != "match":
            self.failures.discard("entry:" + symbol)
        if (self.executor is None and state == "match" and self.screen_ready
                and symbol in self.eligible and symbol not in self.members):
            self.pending.add(symbol)
        report("scanned", symbol=symbol, signal=state, shortlisted=symbol in self.members,
               sync_pending=symbol in self.pending,
               quote=quote)

    def candidates(self, now, version=None):
        if not self.screen_ready or self.screened_at is None or now - self.screened_at > 2 * 86400:
            return []
        result = []
        for symbol in sorted(self.eligible & self.members if self.watchlist_only else self.eligible):
            value = self.results.get(symbol)
            if (value and value["state"] == "match" and 0 <= now - value["checked"] < SCAN_INTERVAL
                    and (version is None or value["strategy"] == version)):
                cap, price = self.fundamentals[symbol]
                result.append(dict(value, market_cap=cap, last_price=price, screened_at=self.screened_at))
        return result

    def check_execution(self, now, *, force=False, allow_entries=True):
        if self.executor is None or (not force and now < self.next_execution):
            return
        self.next_execution = now + 30
        try:
            version = market_selection().version
            candidates = self.candidates(now, version)
            can_rank = allow_entries and self.screen_ready and self.watchlist_ready
            if can_rank:
                missing = []
                for symbol in sorted(self.members & self.eligible):
                    row = self.results.get(symbol)
                    if (not row or row["strategy"] != version or row["state"] == "unavailable"
                            or not 0 <= now - row["checked"] < SCAN_INTERVAL):
                        missing.append(symbol)
                if missing:
                    if "ranking" not in self.failures:
                        report("ranking_incomplete", symbols=missing)
                    self.failures.add("ranking")
                    can_rank = False
                else:
                    self.failures.discard("ranking")
            before = {row["client_id"]: (row["state"], row["detail"]) for row in self.executor.decisions}
            status = self.executor.execute(candidates, watchlist=self.members & self.eligible,
                                           allow_entries=can_rank)
            if can_rank:
                for candidate in candidates:
                    symbol, stamp = candidate["symbol"], candidate["bar"]
                    state = self.executor.entry_state(symbol, stamp)
                    if self.executor.has_entry(symbol, stamp) or state == "deferred":
                        self.failures.discard("entry:" + symbol)
                        if symbol not in self.members:
                            self.pending.add(symbol)
                    else:
                        self.failures.add("entry:" + symbol)
            for row in self.executor.decisions:
                if before.get(row["client_id"]) != (row["state"], row["detail"]):
                    report("paper_entry", symbol=row["symbol"], state=row["state"], detail=row["detail"])
            self.failures.discard("execution")
            report("paper_execution", detail=status)
        except Exception as exc:
            self.failures.add("execution")
            message = str(exc) if isinstance(exc, AlpacaError) else type(exc).__name__
            report("paper_execution_unavailable", error=message)


def run_watchlist(once=False, *, submit_paper=True, watchlist_only=False, max_new_orders=None):
    monitor = WatchlistMonitor(submit_paper=submit_paper, watchlist_only=watchlist_only, max_new_orders=max_new_orders)
    with monitor_lock(), ThreadPoolExecutor(max_workers=SCAN_WORKERS) as pool:
        while True:
            now = time.time()
            monitor.refresh_watchlist(now)
            monitor.refresh_screen(now)
            monitor.sync(time.time())
            monitor.check_execution(time.time())
            selection = market_selection()
            symbols = monitor.due(time.time(), selection, once=once)
            if not symbols:
                if once:
                    monitor.check_execution(time.time(), force=True)
                    monitor.sync(time.time(), force=True)
                    report("scan_complete", members=len(monitor.members),
                           pending=len(monitor.pending), failures=sorted(monitor.failures))
                    return int(bool(monitor.failures or monitor.pending))
                time.sleep(5)
                continue
            rows = [(symbol, None, None, monitor.screen_ready and symbol in monitor.eligible)
                    for symbol in symbols]
            results = list(pool.map(lambda row: inspect_symbol(row, selection, setup_only=True), rows))
            for symbol, result in zip(symbols, results, strict=True):
                monitor.save(symbol, result, selection, time.time())
            monitor.check_execution(time.time(), force=any(r[0] == "match" for r in results))
            monitor.sync(time.time())
            if any(r[5] for r in results):
                for _ in range(12):
                    time.sleep(5)
                    monitor.refresh_watchlist(time.time())
                    monitor.sync(time.time())
                    monitor.check_execution(time.time())
            else:
                time.sleep(.25)
