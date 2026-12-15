"""Frozen public daily-bar inputs for offline strategy research."""
import hashlib
import json
import sqlite3
import zlib
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor
from contextlib import closing
from datetime import date, timedelta
from http.client import HTTPException
from pathlib import Path
from itertools import islice

from evaluate_signals import download_daily_bars, read_history, session_date
from learning_replay import sparse_sessions
from market_scan import SCAN_WORKERS, universe
from monitor import valid_symbol
from strategy_review import backtest_window, instructions, ENTRY_RULES, RULES

ROOT = Path(__file__).resolve().parent / ".learning"


def sample(symbols, count=None):
    """Repeatable membership independent of any trade outcome or price screen."""
    return sorted(symbols, key=lambda s: hashlib.sha256(s.encode("ascii")).digest())[:count]


def public_history(start, end, symbols=None, count=None, root=ROOT, offline=False):
    """Cache successful responses. Never reload or silently replace a cached series."""
    root.mkdir(parents=True, exist_ok=True)
    path = root / f"prices-{start}-{end}.sqlite3"
    with closing(sqlite3.connect(path, timeout=30)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS bars(symbol TEXT PRIMARY KEY, payload BLOB)")
        db.execute("CREATE TABLE IF NOT EXISTS listings(symbol TEXT PRIMARY KEY)")
        if symbols is None:
            listings = [s for s, in db.execute("SELECT symbol FROM listings")]
            if not listings:
                if offline:
                    raise ValueError("No cached listing directory for this date range.")
                listings = sorted(universe())
                with db:
                    db.executemany("INSERT OR IGNORE INTO listings VALUES (?)", [(s,) for s in listings])
            symbols = sample(listings, count)
        else:
            symbols = sorted({s.strip().upper() for s in symbols})
        if not symbols or not all(valid_symbol(s) for s in symbols):
            raise ValueError("Supply US stock symbols such as AAPL or BRK-B.")
        known = {s for s, in db.execute("SELECT symbol FROM bars")}
        missing = [s for s in symbols if s not in known]

        def fetch(symbol):
            try:
                bars = download_daily_bars(symbol, start - timedelta(days=400), end + timedelta(days=1))
                if bars:
                    return zlib.compress(json.dumps(bars).encode(), level=1)
            except (HTTPException, OSError, ValueError, LookupError, ArithmeticError, TypeError, AttributeError):
                pass
            return None

        if missing and not offline:
            print(f"Downloading {len(missing)} of {len(symbols)} histories …", flush=True)
            with ThreadPoolExecutor(max_workers=SCAN_WORKERS) as pool:
                # Keep both the network queue and write transactions bounded.
                for offset in range(0, len(missing), 40):
                    group = missing[offset:offset + 40]
                    received = [(s, b) for s, b in zip(group, pool.map(fetch, group)) if b]
                    with db:
                        db.executemany("INSERT OR IGNORE INTO bars VALUES (?,?)", received)
                    print(f"Checked {offset + len(group)}/{len(missing)}", flush=True)
        for symbol in symbols:
            row = db.execute("SELECT payload FROM bars WHERE symbol=?", (symbol,)).fetchone()
            yield symbol, json.loads(zlib.decompress(row[0])) if row else []


def local_history(path, start, end):
    """Accept the same CSV and read-only SQLite formats as evaluate_signals."""
    epoch = date(1970, 1, 1)
    for symbol, rows in sorted(read_history(path).items()):
        if not valid_symbol(symbol):
            raise ValueError(f"Invalid symbol {symbol!r} in daily history.")
        bars = []
        for row in rows:
            day = session_date(row["time"])
            if start - timedelta(days=400) <= day <= end:
                bars.append(((day - epoch).days * 86400, *(float(row[k]) for k in
                                                         ("low", "high", "open", "close")), 0))
        yield symbol, sorted(bars)


def _scan(job):
    bars, start, end, mode = job
    try:
        base = "combined" if mode == "search" else mode
        rows, events = backtest_window(bars, start, end, base, selection=RULES)
        modes = ENTRY_RULES if mode == "search" else [mode]
        sparse = {m: list(sparse_sessions(instructions(rows, events, m)[0])) for m in modes}
        return [row["time"] for row in rows], sparse
    except (ArithmeticError, ValueError, TypeError, IndexError) as exc:
        return str(exc)


def revision():
    """Invalidate cached instructions when scan or replay semantics change."""
    digest = hashlib.sha256()
    for name in ("dr1", "weekly", "strategy_review", "paper", "risk_agent", "learning_replay", "learning_data"):
        digest.update(Path(__file__).with_name(name + ".py").read_bytes())
    return digest.hexdigest()


def compile_days(history, start, end, mode, root=ROOT, workers=4):
    """Compile immutable signal instructions once, retaining even no-trade sessions."""
    days, accepted, excluded = {}, [], {}
    root.mkdir(parents=True, exist_ok=True)
    version = revision()
    history = iter(history)
    cache = "rule_search.sqlite3" if mode == "search" else "signals.sqlite3"
    with closing(sqlite3.connect(root / cache, timeout=30)) as db, ProcessPoolExecutor(workers) as pool:
        db.execute("CREATE TABLE IF NOT EXISTS scans(key TEXT PRIMARY KEY, payload BLOB)")
        while batch := list(islice(history, 64)):
            pending = []
            for symbol, bars in batch:
                if not bars:
                    excluded[symbol] = "No history retrieved"
                    continue
                key = hashlib.sha256(json.dumps([version, str(start), str(end), mode, bars]).encode()).hexdigest()
                row = db.execute("SELECT payload FROM scans WHERE key=?", (key,)).fetchone()
                job = pool.submit(_scan, (bars, start, end, mode)) if not row else None
                pending.append((symbol, key, row, job))
            completed = []
            for symbol, key, row, job in pending:
                if job:
                    data = job.result()
                    completed.append((key, zlib.compress(json.dumps(data).encode())))
                else:
                    data = json.loads(zlib.decompress(row[0]))
                if isinstance(data, str):
                    excluded[symbol] = data
                    continue
                dates, rows = data
                accepted.append(symbol)
                for day in dates:
                    days.setdefault(day, {})
                for rule, entries in rows.items():
                    for item in entries:
                        days[item["time"]].setdefault(rule, []).append((symbol, item))
            with db:
                db.executemany("INSERT OR IGNORE INTO scans VALUES (?,?)", completed)
            print(f"DR1 histories: {len(accepted)} accepted, {len(excluded)} excluded", flush=True)
    return days, accepted, excluded
