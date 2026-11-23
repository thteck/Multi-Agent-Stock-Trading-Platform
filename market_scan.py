"""Discover exchange-listed symbols and continuously scan the least recently checked."""
import csv
import io
import json
import math
import re
import sqlite3
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from agents import scan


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
    bars = sorted(b for b in bars if b[0] + 60 <= now)
    if not bars:
        return "insufficient", None, None
    latest = bars[-1][0]
    window = bars[-6:]
    if (len(window) < 6 or window[-1][0] - window[0][0] != 300
            or any(b[0]-a[0] != 60 for a,b in zip(window,window[1:]))):
        return "insufficient", latest, None
    rows = []
    for stamp, low, high, opening, close, volume in window:
        if not all(math.isfinite(v) for v in (low, high, opening, close, volume)) or not (
                0 < low <= min(opening, close) <= max(opening, close) <= high and volume >= 0):
            raise ValueError("Invalid OHLCV")
        rows.append(dict(time=stamp, low=str(low), open=str(opening), close=str(close)))
    _, matches = scan(rows)
    return ("match" if matches else "clear"), latest, (json.dumps(matches[-1]) if matches else None)


def run_market(db_path, once=False):
    from monitor import stock_bars
    db = sqlite3.connect(db_path)
    db.execute("""CREATE TABLE IF NOT EXISTS market_scan
        (symbol TEXT PRIMARY KEY, checked INTEGER DEFAULT 0, state TEXT DEFAULT 'queued',
        bar INTEGER, evidence TEXT)""")
    refreshed = 0
    started = int(time.time())
    while True:
        now = int(time.time())
        if now-refreshed >= 86400:
            try:
                symbols = universe()
                with db:
                    db.executemany("INSERT OR IGNORE INTO market_scan(symbol) VALUES (?)",
                                   [(s,) for s in sorted(symbols)])
                    old = {r[0] for r in db.execute("SELECT symbol FROM market_scan")} - symbols
                    db.executemany("DELETE FROM market_scan WHERE symbol=?", [(s,) for s in old])
                refreshed = now
                print(f"Scanning {len(symbols)} listed symbols", flush=True)
            except (OSError, ValueError, KeyError) as exc:
                print(f"Listing refresh unavailable: {exc}", flush=True)
                if not db.execute("SELECT 1 FROM market_scan LIMIT 1").fetchone():
                    if once:
                        return 1
                    time.sleep(60)
                    continue
                refreshed = now-86400+600
        symbol, checked = db.execute("SELECT symbol,checked FROM market_scan ORDER BY checked,symbol LIMIT 1").fetchone()
        if once and checked >= started:
            return 0
        delay = 1
        try:
            url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?interval=1m&range=1d&includePrePost=false"
            bars = stock_bars(json.loads(read_url(url)), symbol)
            state, bar, evidence = evaluate(bars, time.time())
        except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
            state, bar, evidence = "unavailable", None, None
            if isinstance(exc, HTTPError) and exc.code == 429:
                delay = 60
        with db:
            db.execute("UPDATE market_scan SET checked=?,state=?,bar=?,evidence=? WHERE symbol=?",
                       (int(time.time()),state,bar,evidence,symbol))
        time.sleep(delay)
