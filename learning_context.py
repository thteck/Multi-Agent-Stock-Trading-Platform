"""Optional historical observations known by the close of the indicated date.

CSV and SQLite use the same fields. Earnings and event dates are the next
scheduled dates as known then. A later observation supersedes an earlier one.
The cache holds only normalized observations, never the source database or path.
"""
from bisect import bisect_right
from collections import defaultdict
from contextlib import closing
import csv
from datetime import date, timedelta
import hashlib
from http.client import HTTPException
import json
from math import isfinite
from pathlib import Path
import re
import sqlite3
import tempfile
from urllib.parse import quote, urlencode
import zlib


_BENCHMARKS = ("SPY", "QQQ", "^VIX")
_FIELDS = ("sector", "shares_outstanding", "spread_bps", "earnings_date", "event_date")
_EPOCH = date(1970, 1, 1).toordinal()


def _rows(path):
    if path.suffix.lower() in (".sqlite", ".db", ".sqlite3"):
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            columns = {row[1].lower() for row in db.execute("PRAGMA table_info(market_context)")}
            if not {"date", "symbol"} <= columns:
                raise ValueError("Context database needs market_context with date and symbol columns.")
            keys = [k for k in ("date", "symbol", "close", *_FIELDS) if k in columns]
            for values in db.execute("SELECT " + ",".join(keys) + " FROM market_context"):
                yield dict(zip(keys, values))
    else:
        with path.open(newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            reader.fieldnames = [key.strip().lower() for key in reader.fieldnames or ()]
            if not {"date", "symbol"} <= set(reader.fieldnames):
                raise ValueError("Context CSV needs date and symbol columns.")
            yield from reader


def _number(value, field):
    number = float(value)
    if not isfinite(number) or number < 0 or (field != "spread_bps" and not number):
        raise ValueError(f"Invalid {field} in historical context.")
    return number


def _parse(path, end):
    observations = {}
    for row in _rows(Path(path)):
        day = date.fromisoformat(str(row["date"]).strip())
        if day > end:
            continue
        symbol = str(row["symbol"] or "").upper().strip()
        if symbol == "VIX":
            symbol = "^VIX"
        if symbol not in ("^VIX", "*") and not re.fullmatch(r"[A-Z]{1,6}(?:-[A-Z])?", symbol):
            raise ValueError(f"Invalid context symbol {symbol!r}.")
        stamp = day.isoformat()
        values = {}
        if symbol in _BENCHMARKS:
            if row.get("close") in (None, ""):
                raise ValueError(f"Missing {symbol} close on {stamp}.")
            values["close"] = _number(row["close"], "close")
        else:
            for field in _FIELDS:
                if row.get(field) is None or not str(row[field]).strip():
                    continue
                value = str(row[field]).strip()
                if field == "sector":
                    values[field] = value.casefold()
                elif field.endswith("_date"):
                    if value.lower() in ("cancelled", "canceled"):
                        values[field] = None
                        continue
                    event = date.fromisoformat(value)
                    if event < day:
                        raise ValueError(f"Expected a scheduled {field} on or after {stamp}.")
                    values[field] = event.isoformat()
                else:
                    values[field] = _number(value, field)
            if symbol == "*" and set(values) != {"event_date"}:
                raise ValueError("Use * only for a market-wide scheduled event_date.")
        if values:
            prior = observations.setdefault(symbol, {}).setdefault(stamp, {})
            if any(k in prior and prior[k] != v for k, v in values.items()):
                raise ValueError(f"Conflicting observations for {symbol} on {stamp}.")
            prior.update(values)
    if not observations:
        raise ValueError("No usable historical context at or before the experiment end date.")
    return observations


def _cached_indices(root, start, end):
    path = root / f"prices-{start}-{end}.sqlite3"
    if not path.is_file():
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        for symbol, blob in db.execute("SELECT symbol,payload FROM bars WHERE symbol IN (?,?,?)", _BENCHMARKS):
            series = {}
            for bar in json.loads(zlib.decompress(blob)):
                day = date.fromordinal(_EPOCH + int(bar[0]) // 86400)
                if day <= end:
                    series[day.isoformat()] = {"close": _number(bar[4], "close")}
            if series:
                yield symbol, series


class MarketContext:
    """Index exact-day quotes and as-of facts separately to avoid stale market data."""

    def __init__(self, observations):
        self._facts = defaultdict(dict)
        self._quotes = {}
        self._market = defaultdict(dict)
        self._spy_returns = {}
        for symbol, rows in observations.items():
            if symbol in _BENCHMARKS:
                self._index(symbol, rows)
                continue
            for stamp, row in sorted(rows.items()):
                for key, value in row.items():
                    if key == "spread_bps":
                        self._quotes[symbol, stamp] = value
                    else:
                        dates, values = self._facts[symbol].setdefault(key, ([], []))
                        if not values or value != values[-1]:
                            dates.append(stamp)
                            values.append(value)

    def _index(self, symbol, rows):
        last = None
        closes = []
        for day, values in sorted(rows.items()):
            when = date.fromisoformat(day)
            close = values["close"]
            if symbol == "^VIX":
                self._market[day]["vix"] = close
                continue
            if last and when - last > timedelta(days=7):
                closes.clear()
            if closes and symbol == "SPY":
                self._spy_returns[day] = (last.isoformat(), close / closes[-1] - 1)
            if len(closes) >= 20:
                self._market[day][symbol.lower() + "_trend"] = close / closes[-20] - 1
            closes.append(close)
            last = when

    def _as_of(self, symbol, key, stamp):
        series = self._facts.get(symbol, {}).get(key)
        if series:
            dates, values = series
            index = bisect_right(dates, stamp) - 1
            if index >= 0:
                return values[index]
        return None

    def sector(self, symbol, day):
        return self._as_of(symbol, "sector", day)

    def benchmark_return(self, day, previous=None):
        """A multi-session gap in SPY cannot stand in for a daily return."""
        prior, change = self._spy_returns.get(day, (None, None))
        return change if previous is None or previous == prior else None

    def apply(self, symbol, day, row):
        """Attach facts available by this close, including schedule revisions."""
        symbol = symbol or ""
        row.update(self._market.get(day, {}))
        if "spy_trend" in row and "momentum" in row:
            row["relative_spy"] = row["momentum"] - row["spy_trend"]
        if sector := self.sector(symbol, day):
            row["sector"] = sector
        if (symbol, day) in self._quotes:
            row["spread_bps"] = self._quotes[symbol, day]
            row["quoted_spread"] = True
        shares = self._as_of(symbol, "shares_outstanding", day)
        if shares and "volume" in row:
            row["turnover"] = row["volume"] / shares
        for name in ("event", "earnings"):
            symbols = (symbol, "*") if name == "event" else (symbol,)
            dates = [d for s in symbols if (d := self._as_of(s, name + "_date", day)) and d >= day]
            if dates:
                row[name + "_days"] = (date.fromisoformat(min(dates)) - date.fromisoformat(day)).days


def _download_index(symbol, start, end):
    """Fetch a known research benchmark separately from the tradable equity universe."""
    from market_scan import read_url
    if symbol not in _BENCHMARKS:
        raise ValueError("Unknown benchmark")
    first = (start.toordinal() - _EPOCH - 400) * 86400
    until = (end.toordinal() - _EPOCH + 1) * 86400
    params = urlencode(dict(period1=first, period2=until, interval="1d", includePrePost="false"))
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol)}?{params}"
    chart = json.loads(read_url(url))["chart"]
    result = chart["result"][0]
    meta = result["meta"]
    if (chart.get("error") or meta.get("symbol") != symbol or meta.get("dataGranularity") != "1d"
            or meta.get("instrumentType") != ("INDEX" if symbol == "^VIX" else "ETF")):
        raise ValueError("Unexpected benchmark history")
    closes = result["indicators"]["quote"][0]["close"]
    return {date.fromordinal(_EPOCH + stamp // 86400).isoformat(): {"close": _number(value, "close")}
            for stamp, value in zip(result["timestamp"], closes, strict=True)
            if value is not None and first <= stamp < until}


def _indices(root, start, end, observations, download):
    for symbol, series in _cached_indices(root, start, end):
        observations.setdefault(symbol, series)
    for symbol in _BENCHMARKS:
        if symbol in observations:
            continue
        path = root / f"index-{symbol}-{start}-{end}.zlib"
        if path.is_file():
            observations[symbol] = json.loads(zlib.decompress(path.read_bytes()))
        elif download:
            try:
                series = _download_index(symbol, start, end)
            except (HTTPException, OSError, ValueError, LookupError, TypeError, ArithmeticError, AttributeError):
                continue  # Missing feeds stay unknown and are visible under Input coverage.
            if series:
                observations[symbol] = series
                root.mkdir(parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=root, prefix="index-", delete=False) as tmp:
                    tmp.write(zlib.compress(json.dumps(series).encode()))
                Path(tmp.name).replace(path)


def prepare_context(path, start, end, root, *, use_cache=True, download=False):
    """Freeze supplied observations and any available benchmark closes."""
    root = Path(root)
    observations = _parse(path, end) if path else {}
    if use_cache:
        _indices(root, start, end, observations, download)
    if not observations:
        return None, None
    raw = json.dumps(observations, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()
    key = hashlib.sha256(raw).hexdigest()
    root.mkdir(exist_ok=True, parents=True)
    with tempfile.NamedTemporaryFile(dir=root, prefix="context-", delete=False) as tmp:
        tmp.write(zlib.compress(raw))
    Path(tmp.name).replace(root / f"context-{key}.zlib")
    return key, MarketContext(observations)


def load_context(key, root):
    """Validate the identifier before reading any path referenced by a frozen model."""
    if not isinstance(key, str) or not re.fullmatch("[a-f0-9]{64}", key):
        raise ValueError("Invalid historical context identifier.")
    path = Path(root) / f"context-{key}.zlib"
    try:
        raw = zlib.decompress(path.read_bytes())
        if hashlib.sha256(raw).hexdigest() != key:
            raise ValueError("Historical context checksum mismatch.")
        return MarketContext(json.loads(raw))
    except (OSError, ValueError, zlib.error) as exc:
        raise ValueError(f"Missing or damaged historical context. Restore {path.name} in .learning.") from exc
