"""Rescreen US equities and automatically submit qualifying Alpaca paper orders."""
import argparse
from datetime import datetime, timezone
from http.client import HTTPException
import json
import math
import re
import sqlite3
import time
from urllib.request import Request, urlopen
from urllib.parse import urlencode

from portfolio import collected_sessions, has_table, record_sessions, reset_time

WATCHLIST = ("AAPL", "MSFT", "NVDA")


def valid_symbol(symbol):
    return isinstance(symbol, str) and re.fullmatch(r"[A-Z]{1,6}(?:-[A-Z])?", symbol) is not None


def chart_url(symbol, **params):
    if not valid_symbol(symbol):
        raise ValueError("Invalid US equity symbol")
    return f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?{urlencode(params)}"


def stock_chart(payload, symbol):
    chart = payload.get("chart") if isinstance(payload, dict) else None
    if not isinstance(chart, dict) or chart.get("error") or not chart.get("result"):
        raise ValueError("Stock feed returned no chart")
    data = chart["result"][0]
    meta = data["meta"]
    if (not isinstance(meta, dict) or meta.get("symbol") != symbol
            or meta.get("instrumentType") != "EQUITY" or meta.get("currency") != "USD"):
        raise ValueError("Unexpected stock identity")
    return data


def parse_quote(payload, symbol):
    """Return the feed's timestamped regular-session USD price when available."""
    try:
        meta = stock_chart(payload, symbol)["meta"]
        price, stamp = meta.get("regularMarketPrice"), meta.get("regularMarketTime")
        if type(price) not in (int, float) or type(stamp) is not int or not 0 < stamp <= time.time():
            return None
        price = float(price)
        if not math.isfinite(price) or price <= 0:
            return None
        return dict(symbol=symbol, price=price, currency=meta["currency"], quote_time=stamp)
    except (ValueError, TypeError, IndexError, KeyError, OverflowError):
        return None


def fetch_quote(symbol):
    """Fetch a regular-session quote on demand, including outside market hours."""
    try:
        url = chart_url(symbol, interval="1m", range="1d", includePrePost="false")
        request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urlopen(request, timeout=15) as response:
            return parse_quote(json.load(response), symbol)
    except (HTTPException, OSError, ValueError):
        return None


def record_quote(db, quote):
    """Keep the newest feed observation across failed or out-of-order requests."""
    if quote is None:
        return
    db.execute("""CREATE TABLE IF NOT EXISTS market_quotes
        (symbol TEXT PRIMARY KEY, price REAL NOT NULL, currency TEXT NOT NULL, quote_time INTEGER NOT NULL)""")
    db.execute("""INSERT INTO market_quotes(symbol,price,currency,quote_time)
        VALUES (:symbol,:price,:currency,:quote_time) ON CONFLICT(symbol) DO UPDATE SET
        price=excluded.price,currency=excluded.currency,quote_time=excluded.quote_time
        WHERE excluded.quote_time >= market_quotes.quote_time""", quote)


def stock_bars(payload, symbol):
    data = stock_chart(payload, symbol)
    quotes = data["indicators"]["quote"][0]
    rows = zip(data.get("timestamp", []), *(quotes.get(k, []) for k in
               ("low", "high", "open", "close", "volume")), strict=True)
    return [row for row in rows if None not in row and row[0] % 60 == 0]


def collect(db, symbol, candles, now, quote=None):
    records = []
    for stamp, low, high, opening, close, volume in candles:
        if stamp // 86400 >= now // 86400:
            continue
        if not all(math.isfinite(x) for x in (low, high, opening, close, volume)):
            raise ValueError("Nonfinite candle")
        if not (0 < low <= min(opening, close) <= max(opening, close) <= high and volume >= 0):
            raise ValueError("Invalid candle range")
        records.append((symbol, stamp, opening, high, low, close, volume))
    with db:
        record_quote(db, quote)
        db.execute("""CREATE TABLE IF NOT EXISTS daily_candles
            (symbol TEXT, time INTEGER, open REAL, high REAL, low REAL, close REAL,
             volume REAL, PRIMARY KEY(symbol, time))""")
        db.executemany("INSERT OR IGNORE INTO daily_candles VALUES (?,?,?,?,?,?,?)", records)
        if records and has_table(db, "paper_account_bars"):
            # A dedicated symbol feed can update prices. When the market scanner is
            # installed, it alone admits new plans under its market-wide screen.
            record_sessions(db, symbol, collected_sessions(db, symbol), reset_time(db),
                            allow_orders=not has_table(db, "daily_market_scan"))
    latest = max(records, key=lambda record: record[1], default=None)
    if latest is None:
        return {"status": "stale", "symbol": symbol}
    return {"status": "completed",
            "symbol": symbol, "session_stamp": datetime.fromtimestamp(latest[1], timezone.utc).isoformat(),
            "close": latest[5]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", choices=WATCHLIST, help="Optional feed for an individual stock replay")
    parser.add_argument("--db", default="market.sqlite3", help="Database for the optional --symbol local replay only")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--selector", choices=("shadow", "paper"),
                        help="Run the daily/weekly selector. Shadow never submits. Paper replaces weekly execution.")
    parser.add_argument("--watchlist-only", action="store_true",
                        help="Check only the saved Alpaca DR1 watchlist, without discovering new symbols")
    parser.add_argument("--max-new-orders", type=int, choices=range(1, 6), metavar="1-5",
                        help="Cap paper order submissions during a single --once pass")
    execution = parser.add_mutually_exclusive_group()
    execution.add_argument("--submit-paper", dest="submit_paper", action="store_true", default=None,
                           help="Submit qualifying DR1 signals to Alpaca paper trading (default for market scans)")
    execution.add_argument("--no-submit-paper", dest="submit_paper", action="store_false",
                           help="Rescreen and simulate without submitting Alpaca orders")
    args = parser.parse_args()
    if args.selector and (args.symbol or args.submit_paper is not None):
        parser.error("--selector sets its own submission mode and cannot be combined with --symbol or submission flags")
    if args.selector == "shadow" and args.max_new_orders is not None:
        parser.error("Shadow mode cannot submit orders")
    if args.max_new_orders is not None and (not args.once or args.symbol or args.submit_paper is False):
        parser.error("--max-new-orders requires a single paper execution pass with --once")
    if args.symbol is None:
        from watchlist_monitor import run_watchlist
        try:
            if args.selector:
                from selector_monitor import run_selector
                return run_selector(args.selector, once=args.once, watchlist_only=args.watchlist_only,
                                    max_new_orders=args.max_new_orders)
            return run_watchlist(args.once, submit_paper=args.submit_paper is not False,
                                 watchlist_only=args.watchlist_only, max_new_orders=args.max_new_orders)
        except (RuntimeError, ValueError) as exc:
            parser.exit(1, f"{exc}\n")
    if args.watchlist_only:
        parser.error("--watchlist-only and --symbol select different stock lists")
    if args.submit_paper:
        parser.error("--submit-paper requires the market-wide scanner (omit --symbol)")
    db = sqlite3.connect(args.db)
    try:
        while True:
            try:
                end = int(time.time()) // 60 * 60
                url = chart_url(args.symbol, period1=end-365*86400, period2=end, interval="1d", includePrePost="false")
                request = Request(url, headers={"User-Agent": "Mozilla/5.0"})
                with urlopen(request, timeout=15) as response:
                    payload = json.load(response)
                quote = parse_quote(payload, args.symbol)
                status = collect(db, args.symbol, stock_bars(payload, args.symbol), time.time(), quote)
                status["quote"] = quote
            except (HTTPException, OSError, ValueError, TypeError, KeyError, IndexError) as exc:
                status = {"symbol": args.symbol, "status": "unavailable", "error": str(exc)}
            print(json.dumps(status), flush=True)
            if args.once:
                return int(status["status"] != "completed")
            time.sleep(900)
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
