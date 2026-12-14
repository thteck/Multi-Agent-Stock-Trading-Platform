"""One cash-funded paper account, built from completed sessions and recorded DR1 plans."""
import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from itertools import groupby
from math import ceil

from dr1 import Candle, STRATEGY, scan
from signal_selection import configured_selection
from paper import (STARTING_CASH, closed_trade, entry_on_bar, exit_on_bar, filled_position,
                   order_from_row, position_pnl, position_value)


SCHEMA = """CREATE TABLE paper_account_bars (
    symbol TEXT NOT NULL, day INTEGER NOT NULL, stamp INTEGER NOT NULL,
    open TEXT NOT NULL, high TEXT NOT NULL, low TEXT NOT NULL, close TEXT NOT NULL,
    entry TEXT, entry_type TEXT, entry_floor TEXT, stop TEXT, target TEXT, reward_r INTEGER,
    PRIMARY KEY(symbol, day))"""
PLAN = ("entry", "entry_type", "entry_floor", "stop", "target")


def has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def account_columns(db):
    return {r[1] for r in db.execute("PRAGMA table_info(paper_account_bars)")}


def reset_time(db):
    if has_table(db, "paper_account"):
        row = db.execute("SELECT start_at FROM paper_account WHERE id=1").fetchone()
        if row and row[0]:
            stamp = datetime.fromisoformat(row[0])
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            return ceil(stamp.timestamp())
    return 0


def record_sessions(db, symbol, rows, since, allow_orders=True, orders_from=0):
    """Keep the original order and prices on retries. Later bars also track exits off screen."""
    first = db.execute("SELECT min(day) FROM paper_account_bars WHERE symbol=? AND day>=?",
                       (symbol, since // 86400)).fetchone()[0]
    records = []
    for row in rows:
        stamp = row["time"]
        if stamp < since:
            continue
        day = stamp // 86400
        order = allow_orders and stamp >= orders_from and row.get("confirmed_entry")
        if first is None or day < first:
            if not order:
                continue
            first = day
        terms = tuple(row["confirmed_" + key] for key in PLAN) if order else (None,) * len(PLAN)
        reward_r = row.get("confirmed_reward_r") if order else None
        records.append((symbol, day, stamp, row["open"], row["high"], row["low"], row["close"], *terms, reward_r))
    if records:
        # A symbol-only collector can reach an existing account before the market worker.
        if "reward_r" not in account_columns(db):
            db.execute("ALTER TABLE paper_account_bars ADD COLUMN reward_r INTEGER")
        db.executemany("""INSERT INTO paper_account_bars VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(symbol,day) DO UPDATE SET entry=excluded.entry, entry_type=excluded.entry_type,
            entry_floor=excluded.entry_floor, stop=excluded.stop, target=excluded.target, reward_r=excluded.reward_r
            WHERE paper_account_bars.entry IS NULL AND excluded.entry IS NOT NULL
            AND paper_account_bars.open=excluded.open AND paper_account_bars.high=excluded.high
            AND paper_account_bars.low=excluded.low AND paper_account_bars.close=excluded.close""", records)


def collected_sessions(db, symbol):
    """Scan stored single-symbol feeds in continuous daily segments with indicator warm-up."""
    selection = configured_selection()
    source = db.execute("SELECT time,open,high,low,close FROM daily_candles WHERE symbol=? ORDER BY time", (symbol,))
    segment = []
    for day, group in groupby(source, key=lambda r: r[0] // 86400):
        same_day = list(group)
        if len(same_day) != 1 or (segment and day - segment[-1]["time"] // 86400 > 7):
            yield from selection.scan(segment, symbol)[0]
            segment = []
        if len(same_day) == 1:
            segment.append(dict(zip(("time", "open", "high", "low", "close"), same_day[0])))
    yield from selection.scan(segment, symbol)[0]


def cached_sessions(evidence):
    """Recover a pre-upgrade scanner's published plan and the candles after confirmation."""
    signal_time = evidence["time"]
    candles = evidence["candles"] + evidence["following_candles"]
    rows = [dict(time=t, low=lo, high=hi, open=o, close=c) for t, lo, hi, o, c in candles]
    events = evidence["events"]
    setups = {e["signal_time"]: e for e in events if e["kind"] == "setup"}
    # A sell and a different setup can share a session. Recover that second EXE if present.
    detected = {}
    if any(t != signal_time for t in setups):
        detected = {s["time"]: s for s in scan(rows)[1]}
    detected[signal_time] = evidence
    for row in rows:
        if row["time"] < signal_time:
            continue
        candle = Candle.from_row(row, on_tick=True)
        result = dict(time=candle.time, open=str(candle.open), high=str(candle.high),
                      low=str(candle.low), close=str(candle.close))
        signal = detected.get(candle.time)
        if signal and (candle.time == signal_time or candle.time in setups) and not setups.get(candle.time, {}).get("blocked"):
            result.update({"confirmed_" + key: signal[key] for key in PLAN})
            result["confirmed_reward_r"] = signal.get("reward_r")
        yield result


def seed_account(source, dest):
    since = reset_time(source)
    columns = {r[1] for r in source.execute("PRAGMA table_info(daily_market_scan)")}
    has_market = ({"strategy", "state", "evidence"} <= columns and
                  source.execute("SELECT 1 FROM daily_market_scan LIMIT 1").fetchone() is not None)
    if has_market:
        for symbol, raw in source.execute("""SELECT symbol,evidence FROM daily_market_scan
                WHERE strategy=? AND state='match' AND evidence IS NOT NULL""", (configured_selection().version,)):
            evidence = json.loads(raw)
            if evidence.get("strategy") == STRATEGY and {"candles", "following_candles", "events", "time", *PLAN} <= evidence.keys():
                record_sessions(dest, symbol, cached_sessions(evidence), since)
    if has_table(source, "daily_candles"):
        for symbol, in source.execute("SELECT DISTINCT symbol FROM daily_candles"):
            record_sessions(dest, symbol, collected_sessions(source, symbol), since, allow_orders=not has_market)


def initialise_account(db):
    if "reward_r" in account_columns(db):
        return
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not has_table(db, "paper_account_bars"):
            db.execute(SCHEMA)
            seed_account(db, db)
        elif "reward_r" not in account_columns(db):
            db.execute("ALTER TABLE paper_account_bars ADD COLUMN reward_r INTEGER")


def replay_account(db, since):
    fields = ("time", "open", "high", "low", "close", *("confirmed_" + k for k in PLAN), "confirmed_reward_r")
    # Dashboards may open an old database read-only before its collector starts.
    reward_column = "reward_r" if "reward_r" in account_columns(db) else "NULL"
    observations = db.execute(f"""SELECT day,symbol,stamp,open,high,low,close,entry,entry_type,entry_floor,stop,target,{reward_column}
        FROM paper_account_bars WHERE stamp>=? ORDER BY day,symbol""", (since,))
    epoch = date(1970, 1, 1)
    return replay_sessions((epoch + timedelta(days=day), symbol, dict(zip(fields, values)))
                           for day, symbol, *values in observations)


def replay_sessions(observations, *, record_equity=False):
    """Replay (session date, symbol, annotated bar) rows ordered by date and symbol."""
    days = ((day, ((symbol, row) for _, symbol, row in group))
            for day, group in groupby(observations, key=lambda r: r[0]))
    return replay_days(days, record_equity=record_equity)


def replay_days(days, *, record_equity=False, fixed_risk=None):
    """Apply each date's orders and marks, including cash days with no active symbols."""
    cash = equity = STARTING_CASH
    pending, positions, marks, last_day = {}, {}, {}, {}
    history, equity_curve = [], []
    cash_skips = 0
    for day, group in days:
        session = {}
        for symbol, row in group:
            # Keep an outstanding trade at its last verified mark until a long data gap is backfilled.
            if (symbol in pending or symbol in positions) and (day - last_day[symbol]).days > 7:
                continue
            bar = Candle.from_row(row)
            session[symbol] = (bar, order_from_row(row, bar))
            last_day[symbol] = day
            if symbol in positions:
                positions[symbol]["sessions_held"] += 1

        # All buys share one pool of cash. Same-day sale proceeds are available
        # next session because daily bars cannot order those fills.
        due = sorted(pending.keys() & session.keys(), key=lambda s: (pending[s]["signal"], s))
        for symbol in due:
            bar, _ = session[symbol]
            order = pending[symbol]
            fill, cancellation = entry_on_bar(order, bar)
            if fill is not None:
                position = filled_position(order, bar, fill, equity, cash, fixed_risk=fixed_risk)
                if position:
                    cash -= position_value(position, fill)
                    positions[symbol] = dict(position, symbol=symbol, sessions_held=0)
                elif fixed_risk is not None:
                    cash_skips += 1
            if fill is not None or cancellation:
                del pending[symbol]

        for symbol, (bar, order) in session.items():
            if symbol in positions:
                position = positions[symbol]
                exit_price, reason = exit_on_bar(position, bar)
                if exit_price is not None:
                    cash += position_value(position, exit_price)
                    history.append(closed_trade(position, bar, exit_price, reason))
                    del positions[symbol]
            if order and symbol not in pending and symbol not in positions:
                pending[symbol] = order
            marks[symbol] = bar.close
        equity = cash + sum(position_value(p, marks[s]) for s, p in positions.items())
        if record_equity:
            equity_curve.append((day.isoformat(), equity))

    for symbol, position in positions.items():
        position["unrealised"] = position_pnl(position, marks[symbol])
    ledger = dict(cash=cash, equity=equity, pending=pending, positions=positions, history=history,
                  open_count=len(positions), unrealised=sum(p["unrealised"] for p in positions.values()),
                  win_rate_pct=100 * sum(t["pnl"] > 0 for t in history) / len(history) if history else None)
    if record_equity:
        ledger["equity_curve"] = equity_curve
    if fixed_risk is not None:
        ledger["cash_skips"] = cash_skips
    return ledger


def load_account(db):
    since = reset_time(db)
    if has_table(db, "paper_account_bars"):
        return replay_account(db, since)
    # A new dashboard can read old databases before the market worker has migrated them.
    with closing(sqlite3.connect(":memory:")) as temporary:
        temporary.execute(SCHEMA)
        seed_account(db, temporary)
        return replay_account(temporary, since)
