"""Discover exchange-listed symbols and continuously scan the least recently checked."""
import csv
import io
import json
import math
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from dr1 import BASE_BARS, CONFIRM_BARS, LOOKBACK, scan
from paper import replay
from portfolio import initialise_account, record_sessions, reset_time
from signal_selection import RULES, configured_selection, market_selection, retain_orders
from weekly import completed_weeks, monday, price_rows, DAY, STRATEGY as WEEKLY_STRATEGY
from market_fundamentals import yahoo_fundamentals


SCAN_WORKERS = 4
SCAN_INTERVAL = 900


def positive_amount(raw):
    """Nasdaq uses dollar signs, commas and blanks for missing fields."""
    try:
        value = float(str(raw).strip().replace("$", "").replace(",", ""))
    except ValueError:
        return None
    return value if math.isfinite(value) and value > 0 else None


def screen_limits():
    cap = positive_amount(os.environ.get("DR1_MIN_MARKET_CAP_USD", "2000000000"))
    price = positive_amount(os.environ.get("DR1_MIN_SHARE_PRICE_USD", "10"))
    if cap is None or price is None:
        raise ValueError("Stock screen thresholds must be positive USD amounts")
    return cap, price


# Allow one missed daily refresh. Unknown or expired fundamentals are ineligible.
ELIGIBLE = "market_cap >= ? AND last_price >= ? AND screened_at >= ?"


def screen_params(now):
    return (*screen_limits(), int(now) - 2 * 86400)


def stock_fundamentals():
    url = "https://api.nasdaq.com/api/screener/stocks?tableonly=true&limit=10000&offset=0&download=true"
    records = json.loads(read_url(url))["data"]["rows"]
    by_symbol = {}
    for row in records:
        cap, last = positive_amount(row.get("marketCap")), positive_amount(row.get("lastsale"))
        if cap is not None and last is not None:
            by_symbol[row["symbol"].strip().replace(".", "-")] = (cap, last)
    if not by_symbol:
        raise ValueError("Stock screener returned no usable fundamentals")
    return by_symbol


def worker_status(db, **values):
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS worker_status (name TEXT PRIMARY KEY, value TEXT)")
        db.executemany("INSERT OR REPLACE INTO worker_status VALUES (?,?)",
                       [(key, str(value)) for key, value in values.items()])


def migrate_screen(db):
    columns = {col[1] for col in db.execute("PRAGMA table_info(daily_market_scan)")}
    with db:
        for name, kind in (("market_cap","REAL"), ("last_price","REAL"), ("screened_at","INTEGER"),
                           ("strategy", "TEXT"), ("account_bar", "INTEGER")):
            if name not in columns:
                db.execute(f"ALTER TABLE daily_market_scan ADD COLUMN {name} {kind}")
    initialise_account(db)


def refresh_screen(db, symbols, fundamentals, now):
    # Publish discovery and fundamentals together. A missing observation replaces
    # yesterday's value with NULL and immediately removes the ticker from the screen.
    with db:
        db.executemany("""INSERT INTO daily_market_scan(symbol,market_cap,last_price,screened_at)
            VALUES (?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET
            market_cap=excluded.market_cap,last_price=excluded.last_price,screened_at=excluded.screened_at""",
            [(s, *fundamentals.get(s, (None,None)), now) for s in sorted(symbols)])
        removed = {r[0] for r in db.execute("SELECT symbol FROM daily_market_scan")} - symbols
        db.executemany("""DELETE FROM daily_market_scan WHERE symbol=? AND NOT EXISTS
            (SELECT 1 FROM paper_account_bars b WHERE b.symbol=daily_market_scan.symbol)""", [(s,) for s in removed])
        db.executemany("UPDATE daily_market_scan SET market_cap=NULL,last_price=NULL,screened_at=NULL WHERE symbol=?",
                       [(s,) for s in removed])


def read_url(url):
    with urlopen(Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=15) as response:
        return response.read()


def universe():
    symbols = set()
    for filename, key in (("nasdaqlisted", "Symbol"), ("otherlisted", "ACT Symbol")):
        raw = read_url(f"https://www.nasdaqtrader.com/dynamic/SymDir/{filename}.txt")
        batch = set()
        for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig")), delimiter="|"):
            ticker = row[key].replace(".", "-")
            if (row.get("Test Issue") == "N" and row.get("ETF") == "N"
                    and re.fullmatch(r"[A-Z]{1,6}(?:-[A-Z])?", ticker)):
                batch.add(ticker)
        if not batch:
            raise ValueError("Listing directory is empty")
        symbols.update(batch)
    return symbols


def continuous_tail(bars):
    """Do not carry setups or orders across an ambiguous day or a long feed gap."""
    for i in range(len(bars)-1, 0, -1):
        older, newer = bars[i-1][0], bars[i][0]
        if older // 86400 == newer // 86400:
            return bars[i+1:]
        if newer - older > 7 * 86400:
            return bars[i:]
    return bars


def session_events(ledger, signals, latest):
    """Report the filled orders and new setup observable on this completed session."""
    events = []
    last_exit = ledger["history"][-1] if ledger["history"] else None
    closed_today = last_exit is not None and last_exit["exit_time"] == latest
    trade = last_exit if closed_today else ledger["position"]
    if trade and trade["entry_time"] == latest:
        events.append(dict(kind="buy", price=str(trade["entry"]), signal_time=trade["signal"]))
    if closed_today:
        events.append(dict(kind="sell", price=str(trade["exit"]), reason=trade["reason"],
                           entry_time=trade["entry_time"], entry=str(trade["entry"]), signal_time=trade["signal"]))
    if signals[-1]["time"] == latest:
        signal = signals[-1]
        blocked = next((b["reason"] for b in reversed(ledger["blocked"]) if b["signal"] == latest), None)
        events.append(dict(kind="setup", price=signal["entry"], entry_type=signal["entry_type"],
                           stop=signal["stop"], target=signal["target"], signal_time=latest, blocked=blocked))
    return events


def primary_event(events):
    """Show the executed trade when a different setup confirms at the same close."""
    return next((e for e in reversed(events) if e["kind"] != "setup"), events[-1])


def scan_sessions(bars, now, price_floor=None, *, symbol=None, selection=None):
    bars = sorted((b for b in bars if b[0] // 86400 < now // 86400), key=lambda b: b[0])
    if not bars:
        return "insufficient", None, [], []
    latest = bars[-1][0]
    window = continuous_tail(bars[-(LOOKBACK + CONFIRM_BARS + 1):])
    rows = []
    for stamp, low, high, opening, close, volume in window:
        if not all(math.isfinite(v) for v in (low, high, opening, close, volume)) or not (
                0 < low <= min(opening, close) <= max(opening, close) <= high and volume >= 0):
            raise ValueError("Invalid OHLCV")
        rows.append(dict(time=stamp, low=str(low), high=str(high), open=str(opening), close=str(close)))
    selection = selection or configured_selection()
    annotated, matches = selection.apply(*scan(rows), symbol)
    quiet_state = "insufficient" if len(window) < BASE_BARS + 2 else "clear"
    if price_floor is not None:
        floor = Decimal(str(price_floor))
        if matches and matches[-1]["time"] == latest and Decimal(matches[-1]["close"]) < floor:
            quiet_state = "below_price"
        matches = [s for s in matches if Decimal(s["close"]) >= floor]
        retain_orders(annotated, matches)
    return quiet_state, latest, annotated, matches


def latest_event(quiet_state, latest, annotated, matches, *, setup_only=False):
    if not matches or (setup_only and matches[-1]["time"] != latest):
        return quiet_state, latest, None
    events = session_events(replay(annotated), matches, latest)
    if setup_only:
        events = [e for e in events if e["kind"] == "setup" and not e["blocked"]]
    if not events:
        return quiet_state, latest, None
    signal_time = primary_event(events)["signal_time"]
    evidence = dict(next(s for s in reversed(matches) if s["time"] == signal_time), events=events)
    # Keep the original confirmation snapshot even when today's event is a later exit.
    pivot = next(i for i, b in enumerate(annotated) if b["time"] == evidence["lp_time"])
    end = next(i for i, b in enumerate(annotated) if b["time"] == signal_time) + 1
    chart_start = 0 if evidence["strategy"] == WEEKLY_STRATEGY else max(0, min(pivot-1, end-30))
    chart_bars = [
        [r["time"], *(float(r[k]) for k in ("low", "high", "open", "close"))]
        for r in annotated[chart_start:]
    ]
    evidence["candles"] = chart_bars[:end-chart_start]
    evidence["following_candles"] = chart_bars[end-chart_start:]
    return "match", latest, json.dumps(evidence)


def evaluate(bars, now, price_floor=None, *, symbol=None, selection=None):
    return latest_event(*scan_sessions(bars, now, price_floor, symbol=symbol, selection=selection))


@contextmanager
def scanner_lock(db_path):
    """OS-owned lock: one worker per database, released even after a process crash."""
    path = Path(db_path).resolve().with_suffix(Path(db_path).suffix + ".scanner.lock")
    with path.open("a+b") as handle:
        handle.seek(0, 2)
        if not handle.tell():
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise RuntimeError("A market scanner is already running for this database.") from None
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def run_market(db_path, once=False, *, submit_paper=False):
    with scanner_lock(db_path), closing(sqlite3.connect(db_path)) as db:
        return scan_market(db, once, submit_paper=submit_paper)


def scan_market(db, once, *, submit_paper=False):
    with ThreadPoolExecutor(max_workers=SCAN_WORKERS) as pool:
        return _scan_market(db, once, submit_paper, pool)


def _scan_market(db, once, submit_paper, pool):
    db.execute("""CREATE TABLE IF NOT EXISTS daily_market_scan
        (symbol TEXT PRIMARY KEY, checked INTEGER DEFAULT 0, state TEXT DEFAULT 'queued',
        bar INTEGER, evidence TEXT)""")
    migrate_screen(db)
    with db:
        db.execute("INSERT OR IGNORE INTO daily_market_scan(symbol) SELECT DISTINCT symbol FROM paper_account_bars")
        # Every launch rechecks the complete eligible universe. Saved pattern evidence
        # stays visible, but cannot trigger an order until its price scan is refreshed.
        db.execute("UPDATE daily_market_scan SET checked=NULL")
    refreshed = 0
    screen_ready = False
    started = int(time.time())
    execution_checked = 0
    worker_status(db, paper_execution="enabled" if submit_paper else "disabled",
                  execution_status="Paper execution starting." if submit_paper else "Paper submission disabled.")

    def check_execution(*, force=False):
        nonlocal execution_checked
        if not submit_paper or (not force and time.time() - execution_checked < 30):
            return
        from execution import execute_pending
        try:
            result = execute_pending(db, allow_entries=screen_ready)
            worker_status(db, execution_status=result)
        except Exception as exc:
            # Broker transport errors are redacted by the adapter. Continue discovery.
            from alpaca import AlpacaError
            message = str(exc) if isinstance(exc, AlpacaError) else type(exc).__name__
            worker_status(db, execution_status=f"Paper execution unavailable: {message}")
            print(f"Paper execution unavailable: {message}", flush=True)
        execution_checked = time.time()

    while True:
        now = int(time.time())
        worker_status(db, heartbeat=now)
        selection = market_selection()
        if now-refreshed >= 86400:
            try:
                symbols = universe()
                try:
                    fundamentals = stock_fundamentals()
                    source = "Nasdaq exchange listings and fundamentals"
                except (HTTPException, OSError, ValueError, KeyError, TypeError) as exc:
                    print(f"Nasdaq fundamentals unavailable: {exc}; fetching every listing through Yahoo", flush=True)
                    def progress(completed, total):
                        worker_status(db, heartbeat=int(time.time()), fundamentals_progress=f"{completed}/{total}")
                    fundamentals = yahoo_fundamentals(symbols, progress)
                    source = "Exchange listings with Yahoo bulk quotes"
                refresh_screen(db, symbols, fundamentals, now)
                worker_status(db, screen_source=source, screen_error="", screen_updated=now,
                              listed_count=len(symbols), fundamentals_count=len(symbols & fundamentals.keys()))
                refreshed = now
                screen_ready = True
                eligible = db.execute(f"SELECT count(*) FROM daily_market_scan WHERE {ELIGIBLE}", screen_params(now)).fetchone()[0]
                print(f"Scanning {eligible:,} eligible symbols from {len(symbols):,} listings", flush=True)
            except (HTTPException, OSError, ValueError, KeyError) as exc:
                screen_ready = False
                worker_status(db, screen_error=str(exc))
                print(f"Listing refresh unavailable: {exc}", flush=True)
                if not db.execute("SELECT 1 FROM daily_market_scan LIMIT 1").fetchone():
                    if once:
                        return 1
                    time.sleep(60)
                    continue
                refreshed = now-86400+600
        check_execution()
        since = reset_time(db)
        cutoff = started if once else now - SCAN_INTERVAL
        rows = db.execute(f"""SELECT symbol,checked,strategy,eligible FROM
            (SELECT symbol,checked,strategy,({ELIGIBLE}) AS eligible FROM daily_market_scan) AS q
            WHERE (eligible OR EXISTS (SELECT 1 FROM paper_account_bars b WHERE b.symbol=q.symbol AND b.day>=?))
            AND (strategy IS NULL OR strategy!=? OR checked IS NULL OR checked<?)
            ORDER BY CASE WHEN strategy=? THEN 1 ELSE 0 END, checked,symbol LIMIT ?""",
                         (*screen_params(now), since // 86400, selection.version, cutoff,
                          selection.version, SCAN_WORKERS)).fetchall()
        if not rows:
            if once:
                check_execution(force=True)
                return 0 if screen_ready else 1
            time.sleep(5 if submit_paper else 30)
            continue
        results = list(pool.map(lambda row: inspect_symbol(row, selection), rows))
        for row, result in zip(rows, results, strict=True):
            save_scan(db, row, result, selection)
        # A short --once pass must execute newly saved setups before returning.
        # Continuous scans also act as soon as a fresh setup is discovered.
        if any(result[2] and any(e.get("kind") == "setup" for e in json.loads(result[2]).get("events", []))
               for result in results):
            check_execution(force=True)
        time.sleep(60 if any(r[5] for r in results) else .25)


def _weekly_scan(daily, now, symbol, eligible, selection, floor, setup_only):
    weeks = completed_weeks(daily, now)
    weekly, matches = selection.scan(price_rows(weeks), symbol)
    matches = [s for s in matches if Decimal(s["close"]) >= floor]
    retain_orders(weekly, matches)
    bar = weeks[-1][0] if weeks else None
    state, evidence = "insufficient", None
    if bar is not None and monday(bar) == monday(now + 2*DAY) - 7:
        quiet = "insufficient" if len(weeks) < BASE_BARS + 2 else "clear"
        state, bar, evidence = latest_event(quiet, bar, weekly, matches if eligible else [],
                                            setup_only=setup_only)
    # Legacy portfolio replay needs daily prices with the weekly instructions.
    plans = {r["time"]: {k:v for k,v in r.items() if k.startswith("confirmed_")}
             for r in weekly if r["confirmed_entry"]}
    observed = price_rows(daily)
    for row in observed:
        row.update(plans.get(row["time"], {}))
    return state, bar, evidence, observed


def _inspect(row, selection, frames, setup_only):
    from monitor import chart_url, parse_quote, stock_bars
    symbol, _, _, eligible = row
    quote = None
    try:
        url = chart_url(symbol, interval="1d", range="2y", includePrePost="false")
        payload = json.loads(read_url(url))
        quote = parse_quote(payload, symbol)
        bars = stock_bars(payload, symbol)
        now = time.time()
        daily = continuous_tail(sorted((b for b in bars if b[0] // DAY < now // DAY), key=lambda b: b[0]))
        floor = Decimal(str(screen_limits()[1]))
        if "daily" in frames and any(b[0] // DAY - monday(b[0]) >= 5 for b in daily):
            raise ValueError("Unexpected weekend session")
    except (HTTPException, OSError, ArithmeticError, ValueError, KeyError, TypeError, IndexError) as exc:
        throttled = isinstance(exc, HTTPError) and exc.code == 429
        return {frame: ("unavailable", None, None, [], quote, throttled) for frame in frames}

    results = {}
    for frame in frames:
        try:
            if frame == "daily":
                if not eligible or selection.version != WEEKLY_STRATEGY:
                    results[frame] = ("clear", daily[-1][0] if daily else None, None, [], quote, False)
                    continue
                quiet, bar, observed, matches = scan_sessions(daily, now, floor, symbol=symbol, selection=RULES)
                state, bar, evidence = latest_event(quiet, bar, observed, matches, setup_only=True)
            else:
                state, bar, evidence, observed = _weekly_scan(
                    daily, now, symbol, eligible, selection, floor, setup_only)
            if evidence:
                signal = json.loads(evidence)
                completed = [b for b in daily if b[0] <= bar][-20:]
                signal["liquidity_sessions"] = len(completed)
                signal["average_dollar_volume"] = sum(b[4] * b[5] for b in completed) / len(completed)
                evidence = json.dumps(signal, allow_nan=False)
            results[frame] = (state, bar, evidence, observed, quote, False)
        except (ArithmeticError, ValueError, KeyError, TypeError, IndexError):
            results[frame] = ("unavailable", None, None, [], quote, False)
    return results


def inspect_symbol(row, selection, *, setup_only=False):
    """Legacy weekly scanner and portfolio replay."""
    return _inspect(row, selection, ("weekly",), setup_only)["weekly"]


def inspect_frames(row, selection):
    """Independent daily and weekly setups from one snapshot of completed sessions."""
    return _inspect(row, selection, ("daily", "weekly"), True)


def save_scan(db, row, result, selection):
    from monitor import record_quote
    symbol, _, version, eligible = row
    state, bar, evidence, observed, quote, _ = result
    with db:
        db.execute("BEGIN IMMEDIATE")
        checked_at = int(time.time())
        params = screen_params(checked_at)
        previous = db.execute(f"SELECT account_bar,screened_at,({ELIGIBLE}) FROM daily_market_scan WHERE symbol=?",
                              (*params, symbol)).fetchone()
        if previous is None:
            return  # Discovery removed the symbol while its request was in flight.
        through, screened_at, still_eligible = previous
        record_quote(db, quote)
        db.execute("UPDATE daily_market_scan SET checked=? WHERE symbol=?", (checked_at, symbol))
        if observed:
            account_stamp = observed[-1]["time"]
            since = reset_time(db)
            # Rebuild post-reset once; a fresh account starts at the latest completed session.
            orders_from = through + 1 if through is not None else (since or bar or account_stamp)
            record_sessions(db, symbol, observed, since, allow_orders=bool(eligible and still_eligible), orders_from=orders_from)
            if through is not None and account_stamp < through and version == selection.version:
                return
            db.execute("UPDATE daily_market_scan SET account_bar=? WHERE symbol=?", (max(account_stamp, through or 0), symbol))
        # Account-only polls during an outage cannot replace the saved shortlist.
        if version != selection.version or screened_at is None or screened_at >= params[2]:
            db.execute("UPDATE daily_market_scan SET state=?,bar=?,evidence=?,strategy=? WHERE symbol=?",
                       (state,bar,evidence,selection.version,symbol))
