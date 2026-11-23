"""Discover exchange-listed symbols and continuously scan the least recently checked."""
import csv
import io
import json
import math
import os
import re
import sqlite3
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from agents import scan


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


def migrate_screen(db):
    columns = {col[1] for col in db.execute("PRAGMA table_info(daily_market_scan)")}
    with db:
        for name, kind in (("market_cap","REAL"), ("last_price","REAL"), ("screened_at","INTEGER")):
            if name not in columns:
                db.execute(f"ALTER TABLE daily_market_scan ADD COLUMN {name} {kind}")


def refresh_screen(db, symbols, fundamentals, now):
    # Publish discovery and fundamentals together. A missing observation replaces
    # yesterday's value with NULL and immediately removes the ticker from the screen.
    with db:
        db.executemany("""INSERT INTO daily_market_scan(symbol,market_cap,last_price,screened_at)
            VALUES (?,?,?,?) ON CONFLICT(symbol) DO UPDATE SET
            market_cap=excluded.market_cap,last_price=excluded.last_price,screened_at=excluded.screened_at""",
            [(s, *fundamentals.get(s, (None,None)), now) for s in sorted(symbols)])
        removed = {r[0] for r in db.execute("SELECT symbol FROM daily_market_scan")} - symbols
        db.executemany("DELETE FROM daily_market_scan WHERE symbol=?", [(s,) for s in removed])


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


def evaluate(bars, now):
    bars = sorted(b for b in bars if b[0] // 86400 < now // 86400)
    if not bars:
        return "insufficient", None, None
    latest = bars[-1][0]
    window = bars[-6:]
    if (len(window) < 6 or len({b[0] // 86400 for b in window}) != 6
            or any(b[0]-a[0] > 7*86400 for a,b in zip(window,window[1:]))):
        return "insufficient", latest, None
    rows = []
    for stamp, low, high, opening, close, volume in window:
        if not all(math.isfinite(v) for v in (low, high, opening, close, volume)) or not (
                0 < low <= min(opening, close) <= max(opening, close) <= high and volume >= 0):
            raise ValueError("Invalid OHLCV")
        rows.append(dict(time=stamp, low=str(low), open=str(opening), close=str(close)))
    _, matches = scan(rows)
    if not matches:
        return "clear", latest, None
    evidence = matches[-1]
    # Snapshot the setup-day chart. Future prices must never change the signal display.
    evidence["candles"] = [b[:5] for b in bars[-30:]]
    return "match", latest, json.dumps(evidence)


def run_market(db_path, once=False):
    from monitor import stock_bars
    db = sqlite3.connect(db_path)
    db.execute("""CREATE TABLE IF NOT EXISTS daily_market_scan
        (symbol TEXT PRIMARY KEY, checked INTEGER DEFAULT 0, state TEXT DEFAULT 'queued',
        bar INTEGER, evidence TEXT)""")
    migrate_screen(db)
    refreshed = 0
    started = int(time.time())
    while True:
        now = int(time.time())
        if now-refreshed >= 86400:
            try:
                symbols = universe()
                refresh_screen(db, symbols, stock_fundamentals(), now)
                refreshed = now
                eligible = db.execute(f"SELECT count(*) FROM daily_market_scan WHERE {ELIGIBLE}", screen_params(now)).fetchone()[0]
                print(f"Scanning {eligible:,} eligible symbols from {len(symbols):,} listings", flush=True)
            except (OSError, ValueError, KeyError) as exc:
                print(f"Listing refresh unavailable: {exc}", flush=True)
                if not db.execute("SELECT 1 FROM daily_market_scan LIMIT 1").fetchone():
                    if once:
                        return 1
                    time.sleep(60)
                    continue
                refreshed = now-86400+600
        # Upgrade legacy matches first so their charts are available after deployment.
        row = db.execute(f"""SELECT symbol,checked FROM daily_market_scan WHERE {ELIGIBLE}
            ORDER BY CASE WHEN state='match' AND json_type(evidence,'$.candles') IS NULL
                          THEN 0 ELSE 1 END, checked,symbol LIMIT 1""", screen_params(now)).fetchone()
        if row is None:
            if once:
                return 0 if refreshed == now else 1
            time.sleep(60)
            continue
        symbol, checked = row
        if once and checked >= started:
            return 0
        delay = 1
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1d&range=1mo&includePrePost=false"
            bars = stock_bars(json.loads(read_url(url)), symbol)
            state, bar, evidence = evaluate(bars, time.time())
            if state == "match" and float(json.loads(evidence)["close"]) < screen_limits()[1]:
                state, evidence = "below_price", None
        except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
            state, bar, evidence = "unavailable", None, None
            if isinstance(exc, HTTPError) and exc.code == 429:
                delay = 60
        with db:
            db.execute("UPDATE daily_market_scan SET checked=?,state=?,bar=?,evidence=? WHERE symbol=?",
                       (int(time.time()),state,bar,evidence,symbol))
        time.sleep(delay)
