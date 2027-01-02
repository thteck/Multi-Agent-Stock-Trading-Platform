"""Frozen public daily-bar inputs for offline strategy research."""
import csv
import hashlib
import json
import sqlite3
import zlib
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, ProcessPoolExecutor
from contextlib import closing
from datetime import date, timedelta
from http.client import HTTPException
from itertools import chain, islice
from math import isfinite
from pathlib import Path

from evaluate_signals import download_daily_bars, session_date
from learning_context import MarketContext, prepare_context
from learning_features import annotate, Market
from learning_replay import sparse_sessions
from market_scan import SCAN_WORKERS, universe
from monitor import valid_symbol
from strategy_review import backtest_window, instructions, ENTRY_RULES, RULES

ROOT = Path(__file__).resolve().parent / ".learning"


def sample(symbols, count=None):
    """Repeatable membership independent of any trade outcome or price screen."""
    return sorted(symbols, key=lambda s: hashlib.sha256(s.encode("ascii")).digest())[:count]


def public_history(start, end, symbols=None, count=None, root=ROOT, offline=False, *, progress=None):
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
            if progress:
                progress(f"Downloading {len(missing):,} missing price histories.")
            print(f"Downloading {len(missing)} of {len(symbols)} histories …", flush=True)
            with ThreadPoolExecutor(max_workers=SCAN_WORKERS) as pool:
                # Keep both the network queue and write transactions bounded.
                for offset in range(0, len(missing), 40):
                    group = missing[offset:offset + 40]
                    received = [(s, b) for s, b in zip(group, pool.map(fetch, group)) if b]
                    with db:
                        db.executemany("INSERT OR IGNORE INTO bars VALUES (?,?)", received)
                    print(f"Checked {offset + len(group)}/{len(missing)}", flush=True)
                    if progress:
                        progress(f"Checked {offset + len(group):,} of {len(missing):,} missing histories.")
        for symbol in symbols:
            row = db.execute("SELECT payload FROM bars WHERE symbol=?", (symbol,)).fetchone()
            yield symbol, json.loads(zlib.decompress(row[0])) if row else []


def _local_rows(path):
    """Read point-in-time volume and optional sector along with the daily prices."""
    if path.is_file() and path.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            columns = {c[1].lower() for c in db.execute("PRAGMA table_info(daily_candles)")}
            extras = [k if k in columns else "NULL" for k in ("volume", "sector")]
            yield from db.execute("SELECT symbol,time,low,high,open,close," + ",".join(extras) +
                                  " FROM daily_candles ORDER BY symbol,time")
        return
    files = sorted(path.glob("*.csv")) if path.is_dir() else [path]
    if not files:
        raise ValueError("No CSV files found")
    for source in files:
        with source.open(newline="", encoding="utf-8-sig") as stream:
            reader = csv.DictReader(stream)
            reader.fieldnames = [field.strip().lower() for field in reader.fieldnames or []]
            when = "time" if "time" in reader.fieldnames else "date"
            if not {when, "open", "high", "low", "close"}.issubset(reader.fieldnames):
                raise ValueError(f"{source} needs time or date, open, high, low and close")
            for row in reader:
                yield ((row.get("symbol") or source.stem).strip().upper(), row[when],
                       row["low"], row["high"], row["open"], row["close"], row.get("volume"), row.get("sector"))


def local_history(path, start, end):
    """Accept CSV or daily_candles, preserving optional volume and dated sectors."""
    epoch = date(1970, 1, 1)
    history = defaultdict(list)
    for symbol, stamp, low, high, opening, close, volume, sector in _local_rows(Path(path)):
        if not valid_symbol(symbol):
            raise ValueError(f"Invalid symbol {symbol!r} in daily history.")
        bars = history[symbol]
        day = session_date(stamp)
        if start - timedelta(days=400) <= day <= end:
            volume = float(volume or 0)
            if not isfinite(volume) or volume < 0:
                raise ValueError(f"Invalid daily volume for {symbol} on {day}.")
            bar = ((day - epoch).days * 86400, float(low), float(high), float(opening), float(close), volume)
            sector = str(sector or "").strip().casefold()
            bars.append((*bar, sector) if sector else bar)
    for symbol, bars in sorted(history.items()):
        yield symbol, sorted(bars, key=lambda b: b[0])


def _scan(job):
    bars, start, end, mode = job
    try:
        base = "combined" if mode == "search" else mode
        rows, events = backtest_window(bars, start, end, base, selection=RULES)
        modes = ENTRY_RULES if mode == "search" else [mode]
        sparse = {m: list(sparse_sessions(instructions(rows, events, m)[0])) for m in modes}
        profile = annotate(chain.from_iterable(sparse.values()), bars, start=start, end=end)
        return profile, sparse
    except (ArithmeticError, ValueError, TypeError, IndexError) as exc:
        return str(exc)


def revision():
    """Invalidate cached instructions when scan or replay semantics change."""
    digest = hashlib.sha256()
    for name in ("dr1", "weekly", "strategy_review", "paper", "risk_agent", "learning_replay",
                 "learning_features", "learning_context", "learning_data"):
        digest.update(Path(__file__).with_name(name + ".py").read_text(encoding="utf-8").encode())
    return digest.hexdigest()


def compile_days(history, start, end, mode, root=ROOT, workers=4, *, context=None, progress=None):
    """Compile immutable signal instructions once, retaining even no-trade sessions."""
    days, accepted, excluded = {}, [], {}
    if context is not None and not isinstance(context, MarketContext):
        _, context = prepare_context(context, start, end, root, use_cache=False)
    market = Market(context)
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
                profile, rows = data
                accepted.append(symbol)
                market.add(profile, symbol)
                for day, *_ in profile:
                    days.setdefault(day, {})
                for rule, entries in rows.items():
                    for item in entries:
                        days[item["time"]].setdefault(rule, []).append((symbol, item))
            with db:
                db.executemany("INSERT OR IGNORE INTO scans VALUES (?,?)", completed)
            print(f"DR1 histories: {len(accepted)} accepted, {len(excluded)} excluded", flush=True)
            if progress:
                progress(f"Scanning setups. Accepted {len(accepted):,} histories and excluded {len(excluded):,}.")
    # Compute cross-sectional features after loading all symbols. Cached scans
    # stay independent of the universe selected for this experiment.
    market.apply({day: chain.from_iterable(rules.values()) for day, rules in days.items()})
    benchmark = market.benchmark_returns()
    for day, regime in market.regimes().items():
        days[day]["_regime"] = regime
        days[day]["_benchmark_return"] = benchmark[day]
    return days, accepted, excluded
