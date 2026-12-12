"""Fit a DR1 take/skip policy and evaluate the frozen policy on later daily sessions."""
import argparse
import csv
import hashlib
import json
import math
import os
import random
import sqlite3
import tempfile
import time
from collections import defaultdict
from contextlib import closing
from datetime import date, datetime, timezone
from decimal import Decimal
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError

from dr1 import Candle, STRATEGY, scan
from market_scan import read_url, screen_limits
from monitor import chart_url, stock_bars, valid_symbol
from paper import STARTING_CASH, entry_on_bar, exit_on_bar, filled_position, order_from_row, replay
from signal_policy import SignalPolicy
from signal_selection import BLOCK_SESSIONS, validation_reasons


BOOTSTRAP_SAMPLES = 2000
FIELDS = ("open", "high", "low", "close")


def screen_sample(path, sample_size):
    """Pick a reproducible sample without looking at prices after the screen or at trade outcomes."""
    if sample_size < 1:
        raise ValueError("Sample size must be positive")
    cap, price = screen_limits()
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        stamp, = db.execute("SELECT max(screened_at) FROM daily_market_scan").fetchone()
        symbols = [r[0] for r in db.execute(
            "SELECT symbol FROM daily_market_scan WHERE screened_at=? AND market_cap>=? AND last_price>=?",
            (stamp, cap, price))]
    if not symbols:
        raise ValueError("The saved stock screen contains no eligible stocks in its latest snapshot")
    # Hash order avoids loading the first alphabetical sector/ticker group.
    ranked = sorted(symbols, key=lambda s: (hashlib.sha256(s.encode("ascii")).digest(), s))
    return sorted(ranked[:sample_size]), dict(screen_as_of=datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
                                             screen_eligible=len(symbols), screen_min_cap_usd=cap,
                                             screen_min_price_usd=price, sampling="first N by SHA-256 of symbol")


def download_daily_bars(symbol, start, end):
    """Return regular-session daily OHLCV from the scanner's feed. End is exclusive."""
    if start >= end:
        raise ValueError("History start must be before the end date")
    epoch = date(1970, 1, 1)
    first, until = (start - epoch).days * 86400, (end - epoch).days * 86400
    url = chart_url(symbol, period1=first, period2=until, interval="1d", includePrePost="false")
    for attempt in range(3):
        try:
            payload = json.loads(read_url(url))
            break
        except (HTTPError, URLError, TimeoutError) as exc:
            if attempt == 2 or isinstance(exc, HTTPError) and exc.code not in (429, 500, 502, 503, 504):
                raise
            time.sleep(2 ** attempt)
    bars = stock_bars(payload, symbol)
    if payload["chart"]["result"][0]["meta"].get("dataGranularity") != "1d":
        raise ValueError("Feed did not return daily candles")
    completed = []
    for bar in bars:
        stamp, low, high, opening, close, volume = bar
        if first <= stamp < until:
            if not math.isfinite(volume) or volume < 0:
                raise ValueError("Invalid daily volume")
            Candle.from_row(dict(time=stamp, open=opening, high=high, low=low, close=close))
            completed.append(bar)
    return completed


def download_history(symbols, start, end):
    """Retrieve split-adjusted, regular-session OHLC from the same feed as the scanner."""
    if start >= end:
        raise ValueError("History start must be before the end date")
    symbols = sorted(set(s.strip().upper() for s in symbols))
    if not symbols or not all(valid_symbol(s) for s in symbols):
        raise ValueError("Expected US equity symbols such as AAPL or BRK-B")
    history = {}
    for symbol in symbols:
        try:
            bars = download_daily_bars(symbol, start, end)
            if len(bars) < 2:
                raise ValueError("Fewer than two completed bars in the requested period")
            history[symbol] = [dict(time=t, open=o, high=h, low=l, close=c) for t, l, h, o, c, _ in bars]
        except (HTTPException, OSError, ValueError, TypeError, IndexError, KeyError, ArithmeticError) as exc:
            raise ValueError(f"Cannot evaluate requested universe: {symbol} history failed ({exc})") from exc
    return history


def session_date(value):
    if isinstance(value, int) or (str(value).isdigit() and len(str(value)) != 8):
        return datetime.fromtimestamp(int(value), timezone.utc).date()
    return datetime.fromisoformat(value).date()


def read_history(path):
    """Use raw daily OHLC only. Cached trade/order observations are selection-biased."""
    path = Path(path)
    history = defaultdict(list)
    if path.is_file() and path.suffix.lower() in (".db", ".sqlite", ".sqlite3"):
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            for symbol, stamp, *prices in db.execute(
                    "SELECT symbol,time,open,high,low,close FROM daily_candles ORDER BY symbol,time"):
                history[symbol].append(dict(time=stamp, **dict(zip(FIELDS, prices))))
        return history

    files = sorted(path.glob("*.csv")) if path.is_dir() else [path]
    if not files:
        raise ValueError("No CSV files found")
    for source in files:
        with source.open(newline="", encoding="utf-8-sig") as stream:
            reader = csv.DictReader(stream)
            reader.fieldnames = [field.strip().lower() for field in reader.fieldnames or []]
            when = "time" if "time" in reader.fieldnames else "date"
            if not {when, *FIELDS}.issubset(reader.fieldnames):
                raise ValueError(f"{source} needs time or date, open, high, low and close")
            for row in reader:
                symbol = (row.get("symbol") or source.stem).strip().upper()
                history[symbol].append(dict(time=row[when], **{k: row[k] for k in FIELDS}))
    return history


def continuous_segments(history):
    """Normalize daily keys across symbols and break scans at long feed gaps."""
    today = datetime.now(timezone.utc).date()
    for symbol, rows in sorted(history.items()):
        sessions = {}
        for row in rows:
            day = session_date(row["time"])
            if day >= today:
                continue
            if day in sessions:
                if Candle.from_row(row) != Candle.from_row(sessions[day]):
                    raise ValueError(f"Conflicting daily bars for {symbol} on {day}")
            sessions[day] = row
        previous, segment = None, []
        for day, row in sorted(sessions.items()):
            if previous and (day - previous).days > 7:
                yield symbol, segment
                segment = []
            segment.append(dict(time=day.isoformat(), **{k: row[k] for k in FIELDS}))
            previous = day
        if segment:
            yield symbol, segment


def net_reward(position, exit_price, fee):
    risk = position["entry"] - position["stop"]
    cost = fee * (position["entry"] + exit_price)
    return float((exit_price - position["entry"] - cost) / risk)


def training_rewards(rows, signals, fee):
    """Each completed candidate supplies the counterfactual reward for taking it."""
    candles = [Candle.from_row(row) for row in rows]
    for index, row in enumerate(rows):
        if row["time"] not in signals:
            continue
        order = order_from_row(row, candles[index])
        position = None
        for i in range(index + 1, len(rows)):
            bar = candles[i]
            if position is None:
                fill, cancelled = entry_on_bar(order, bar)
                if cancelled:
                    yield signals[row["time"]], 0.0
                    break
                if fill is None:
                    continue
                position = filled_position(order, bar, fill, STARTING_CASH, STARTING_CASH)
                if position is None:
                    yield signals[row["time"]], 0.0
                    break
            exit_price, _ = exit_on_bar(position, bar)
            if exit_price is not None:
                yield signals[row["time"]], net_reward(position, exit_price, fee)
                break


def selected_rows(rows, signals, policy=None):
    for row in rows:
        signal = signals.get(row["time"])
        if row["confirmed_entry"] and (signal is None or (policy is not None and not policy.accepts(signal))):
            yield {k: v for k, v in row.items() if not k.startswith("confirmed_")}
        else:
            yield row


def score(holdout, days, policy, fee):
    """Start each symbol flat at the split and count one pending order/position per symbol."""
    daily = {day: [0.0, 0] for day in days}
    closed_days = set()
    closed = opened = pending = stale = wins = 0
    for rows, signals in holdout:
        ledger = replay(selected_rows(rows, signals, policy))
        end = rows[-1]["time"]
        for trade in ledger["history"]:
            reward = net_reward(trade, trade["exit"], fee)
            day = trade["exit_time"]
            daily[day][0] += reward
            daily[day][1] += 1
            closed_days.add(day)
            closed += 1
            wins += reward > 0
        if ledger["position"]:
            daily[end][0] += net_reward(ledger["position"], Decimal(str(rows[-1]["close"])), fee)
            daily[end][1] += 1
            opened += 1
        pending += int(bool(ledger["pending"]))
        stale += int(end < days[-1] and bool(ledger["position"] or ledger["pending"]))
    total = math.fsum(pair[0] for pair in daily.values())
    fills = closed + opened
    return (dict(closed_trades=closed, marked_open=opened, pending_orders=pending,
                 stale_open_or_pending=stale, net_r=total, mean_net_r_per_fill=total / fills if fills else None,
                 closed_net_win_rate=wins / closed if closed else None),
            daily, closed_days)


def bootstrap_bounds(observations):
    """Paired circular block bootstrap over market sessions, with all symbols kept together."""
    n = len(observations)
    size = min(BLOCK_SESSIONS, n)
    # Prefix sums make drawing each (possibly wrapping) block constant time.
    prefixes = [[0.0] for _ in range(4)]
    for row in observations + observations[:size]:
        for prefix, value in zip(prefixes, row):
            prefix.append(prefix[-1] + value)
    rng = random.Random(52681)
    estimates, lifts = [], []
    for _ in range(BOOTSTRAP_SAMPLES):
        sampled = [0.0] * 4
        for offset in range(0, n, size):
            start = rng.randrange(n)
            end = start + min(size, n - offset)
            for k, prefix in enumerate(prefixes):
                sampled[k] += prefix[end] - prefix[start]
        net, fills, lift, candidates = sampled
        estimates.append(net / fills if fills else 0.0)
        lifts.append(lift / candidates if candidates else 0.0)
    index = int(0.05 * BOOTSTRAP_SAMPLES) - 1
    return sorted(estimates)[index], sorted(lifts)[index]


def evaluate(history, cost_bps=5):
    fee = Decimal(str(cost_bps)) / 10000
    if not fee.is_finite() or not 0 <= fee < 1:
        raise ValueError("Per-side costs must be finite, nonnegative and below 10000 bps")
    floor = Decimal(str(screen_limits()[1]))
    segments = list(continuous_segments(history))
    all_days = sorted({row["time"] for _, rows in segments for row in rows})
    if len(all_days) < 2:
        raise ValueError("At least two distinct completed daily sessions are required")
    split = max(1, len(all_days) * 3 // 5)
    days = all_days[split:]
    training, holdout, symbols = [], [], set()
    candidates_by_day = defaultdict(int)
    train_candidates = 0
    for symbol, rows in segments:
        annotated, raw_signals = scan(rows)
        signals = {s["time"]: s for s in raw_signals if Decimal(s["close"]) >= floor}
        before = [row for row in annotated if row["time"] < days[0]]
        train_candidates += sum(stamp < days[0] for stamp in signals)
        training.extend(training_rewards(before, signals, fee))
        after = annotated[len(before):]
        if after:
            holdout.append((after, signals))
            symbols.add(symbol.strip().upper())
        for stamp in signals:
            if stamp >= days[0]:
                candidates_by_day[stamp] += 1

    policy = SignalPolicy.fit(training)
    filtered, filtered_daily, closed_days = score(holdout, days, policy, fee)
    baseline, baseline_daily, _ = score(holdout, days, None, fee)
    observations = [(*filtered_daily[d], filtered_daily[d][0] - baseline_daily[d][0],
                     candidates_by_day[d]) for d in days]
    candidates = sum(candidates_by_day.values())
    lower_mean, lower_lift = bootstrap_bounds(observations) if filtered["closed_trades"] else (None, None)
    active_blocks = len({i // BLOCK_SESSIONS for i, day in enumerate(days) if day in closed_days})
    validation = dict(first_session=days[0], last_session=days[-1], symbols=sorted(symbols),
                      sessions=len(days), candidates=candidates, cost_bps_per_side=float(cost_bps),
                      min_share_price=float(floor), filtered=filtered, baseline=baseline,
                      lower_95_mean_net_r_per_fill=lower_mean,
                      lift_r_per_candidate=(filtered["net_r"] - baseline["net_r"]) / candidates if candidates else None,
                      lower_95_lift_r_per_candidate=lower_lift, active_blocks=active_blocks,
                      block_sessions=BLOCK_SESSIONS)
    reasons = validation_reasons(validation)
    validation.update(passes=not reasons, reasons=reasons)
    report = dict(format=1, strategy=STRATEGY, validated_through=days[-1], policy=policy.to_dict(),
                  training=dict(first_session=all_days[0], last_session=all_days[split - 1],
                                sessions=split, candidates=train_candidates, settled=len(training)),
                  validation=validation)
    return report


def export(report, destination):
    if report["validation"]["passes"] is not True or validation_reasons(report["validation"]):
        raise ValueError("Only a policy that passes held-out validation can be exported")
    target = Path(destination)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent, delete=False) as tmp:
        temporary = Path(tmp.name)
    try:
        temporary.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("input", type=Path, nargs="?", help="Daily OHLC CSV, folder of CSVs or scanner SQLite database")
    source.add_argument("--symbols", nargs="+", metavar="TICKER", help="Fetch daily Yahoo equity history for this fixed list")
    source.add_argument("--screen-db", type=Path, help="Fetch history for a sample from the latest saved scanner screen")
    parser.add_argument("--sample-size", type=int, help="Stocks sampled from --screen-db (default 64, or all if fewer)")
    parser.add_argument("--start", type=date.fromisoformat, help="First requested online session, default 2000-01-01")
    parser.add_argument("--cost-bps", type=float, default=5, help="Execution cost in basis points on each side")
    parser.add_argument("--output", type=Path, help="Atomically save the validated policy when the evidence gate passes")
    args = parser.parse_args()
    try:
        if args.sample_size is not None and args.screen_db is None:
            parser.error("--sample-size requires --screen-db")
        if args.input:
            if args.start is not None:
                parser.error("--start applies to online history")
            report = evaluate(read_history(args.input), args.cost_bps)
        else:
            start = args.start or date(2000, 1, 1)
            end = datetime.now(timezone.utc).date()
            symbols, source_details = args.symbols, {}
            if args.screen_db:
                size = 64 if args.sample_size is None else args.sample_size
                symbols, source_details = screen_sample(args.screen_db, size)
            history = download_history(symbols, start, end)
            report = evaluate(history, args.cost_bps)
            report["source"] = dict(feed="Yahoo daily USD equity OHLC", start=start.isoformat(),
                                    end_exclusive=end.isoformat(), requested_symbols=sorted(history), **source_details)
        print(json.dumps(report, indent=2, allow_nan=False))
        if args.output:
            if not report["validation"]["passes"]:
                parser.exit(1, "Held-out validation failed. No policy was written.\n")
            source_path = args.input or args.screen_db
            if source_path and (args.output.resolve() == source_path.resolve() or
                                source_path.is_dir() and args.output.resolve() in
                                (p.resolve() for p in source_path.glob("*.csv"))):
                raise ValueError("The output must differ from the history files")
            export(report, args.output)
    except (OSError, ValueError, ArithmeticError, sqlite3.Error) as exc:
        parser.exit(2, f"{parser.prog}: {exc}\n")


if __name__ == "__main__":
    main()
