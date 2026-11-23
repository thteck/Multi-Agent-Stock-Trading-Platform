"""Monitor regular-session minute bars for the US stock assessment watchlist."""
import argparse
from datetime import datetime, timezone
import json
import math
import re
import sqlite3
import time
from urllib.request import Request, urlopen
from urllib.parse import urlencode

WATCHLIST = ("AAPL", "MSFT", "NVDA")


def stock_bars(payload, symbol):
    chart = payload["chart"]
    if chart.get("error") or not chart.get("result"):
        raise ValueError("Stock feed returned no chart")
    data = chart["result"][0]
    meta = data["meta"]
    if meta["symbol"] != symbol or meta["instrumentType"] != "EQUITY" or meta["currency"] != "USD":
        raise ValueError("Unexpected stock identity")
    quotes = data["indicators"]["quote"][0]
    rows = zip(data.get("timestamp", []), *(quotes.get(k, []) for k in
               ("low", "high", "open", "close", "volume")), strict=True)
    return [row for row in rows if None not in row and row[0] % 60 == 0]


def collect(db, symbol, candles, now):
    records = []
    for stamp, low, high, opening, close, volume in candles:
        if stamp + 60 > now:
            continue
        if not all(math.isfinite(x) for x in (low, high, opening, close, volume)):
            raise ValueError("Nonfinite candle")
        if not (0 < low <= min(opening, close) <= max(opening, close) <= high and volume >= 0):
            raise ValueError("Invalid candle range")
        records.append((symbol, stamp, opening, high, low, close, volume))
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS candles
            (symbol TEXT, time INTEGER, open REAL, high REAL, low REAL, close REAL,
             volume REAL, PRIMARY KEY(symbol, time))""")
        db.executemany("INSERT OR IGNORE INTO candles VALUES (?,?,?,?,?,?,?)", records)
    latest = max(records, key=lambda record: record[1], default=None)
    if latest is None:
        return {"status": "stale", "symbol": symbol}
    return {"status": "live" if now - (latest[1] + 60) < 120 else "stale",
            "symbol": symbol, "closed_at": datetime.fromtimestamp(latest[1] + 60, timezone.utc).isoformat(),
            "close": latest[5]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--symbol", choices=WATCHLIST, help="Optional single-stock portfolio collector")
    parser.add_argument("--db", default="market.sqlite3")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.symbol is None:
        from market_scan import run_market
        return run_market(args.db, args.once)
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{args.symbol}"
    db = sqlite3.connect(args.db)
    try:
        while True:
            try:
                end = int(time.time()) // 60 * 60
                window = urlencode(dict(period1=end-5*86400, period2=end, interval="1m", includePrePost="false"))
                request = Request(f"{url}?{window}", headers={"User-Agent": "Mozilla/5.0"})
                with urlopen(request, timeout=15) as response:
                    candles = stock_bars(json.load(response), args.symbol)
                status = collect(db, args.symbol, candles, time.time())
            except (OSError, ValueError, TypeError, KeyError, IndexError) as exc:
                status = {"symbol": args.symbol, "status": "unavailable", "error": str(exc)}
            print(json.dumps(status), flush=True)
            if args.once:
                return int(status["status"] != "live")
            time.sleep(60)
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
