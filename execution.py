"""Submit fresh, liquid DR1 confirmations to Alpaca paper, with durable deduplication."""
import hashlib
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

import alpaca
import alpaca_execution as broker
from entry_policy import entry_invalidation, max_entry_gap_pct
from weekly import STRATEGY, monday
from monitor import chart_url, parse_quote, stock_chart, stock_bars
from signal_selection import RULES, market_selection, session_date


MIN_DOLLAR_VOLUME = 10_000_000
RISK_FRACTION = Decimal(".01")
POSITION_FRACTION = Decimal(".10")
MAX_POSITIONS = 5
TERMINAL = {"filled", "canceled", "expired", "rejected", "replaced"}


def initialise(db):
    with db:
        db.execute("""CREATE TABLE IF NOT EXISTS alpaca_signal_orders (
            client_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, symbol TEXT NOT NULL,
            signal_time INTEGER NOT NULL, state TEXT NOT NULL, detail TEXT NOT NULL,
            payload TEXT, broker_id TEXT, updated INTEGER NOT NULL)""")
        # Old workers waited locally for pullbacks. These unsent setups now need
        # normal validation for a resting limit; do not label them broker orders.
        db.execute("""UPDATE alpaca_signal_orders SET detail=?
            WHERE state='waiting' AND broker_id IS NULL AND payload IS NULL AND detail=?""",
                   ("Awaiting validation for automatic limit submission.",
                    "Waiting: price has not reached the pullback entry."))


def decimal(value):
    try:
        result = Decimal(str(value))
        if not result.is_finite():
            raise ValueError()
        return result
    except (InvalidOperation, ValueError):
        raise alpaca.AlpacaError("Missing or invalid price/account amount.") from None


def identifier(account_id, symbol, stamp):
    # Deliberately independent of strategy version: upgrades cannot duplicate a setup.
    return "dr1-" + hashlib.sha256(f"{account_id}|{symbol}|{stamp}".encode()).hexdigest()[:40]


def record(db, client_id, account_id, symbol, stamp, state, detail, payload=None, broker_id=None):
    with db:
        db.execute("""INSERT INTO alpaca_signal_orders VALUES (?,?,?,?,?,?,?,?,?)
            ON CONFLICT(client_id) DO UPDATE SET state=excluded.state,detail=excluded.detail,
            payload=COALESCE(excluded.payload,alpaca_signal_orders.payload),
            broker_id=COALESCE(excluded.broker_id,alpaca_signal_orders.broker_id),updated=excluded.updated
            WHERE excluded.state NOT IN ('waiting','skipped','invalidated') OR alpaca_signal_orders.state='waiting'""",
                   (client_id, account_id, symbol, stamp, state, detail,
                    json.dumps(payload) if payload else None, broker_id, int(time.time())))


def market_observation(symbol, now):
    """Regular-session observation and today's extremes; stale data cannot trigger a buy."""
    from market_scan import read_url
    payload = json.loads(read_url(chart_url(symbol, interval="1m", range="1d", includePrePost="false")))
    now = time.time()
    quote = parse_quote(payload, symbol)
    if quote is None or not 0 <= now - quote["quote_time"] <= 120:
        raise alpaca.AlpacaError("Waiting for a regular-session price less than two minutes old.")
    meta = stock_chart(payload, symbol)["meta"]
    period = meta["currentTradingPeriod"]["regular"]
    bars = sorted((b for b in stock_bars(payload, symbol) if period["start"] <= b[0] <= now < period["end"]),
                  key=lambda b: b[0])
    if not bars or bars[0][0] != period["start"] or quote["quote_time"] < period["start"]:
        raise alpaca.AlpacaError("Waiting for today's regular-session opening bar.")
    opening = decimal(bars[0][3])
    low, high = [decimal(meta.get(k)) for k in ("regularMarketDayLow", "regularMarketDayHigh")]
    price = decimal(quote["price"])
    if not 0 < low <= min(opening, price) <= max(opening, price) <= high:
        raise alpaca.AlpacaError("Invalid regular-session price range.")
    return dict(price=price, open=opening, low=low, high=high)


def _legacy_entry_check(entry_type, stop, entry, target, floor, observation):
    """Intraday entry rules used by the optional SQLite worker."""
    price, opening, low, high = [observation[k] for k in ("price", "open", "low", "high")]
    if low <= stop or high >= target:
        return "Skipped: stop or target already touched before submission."
    invalidation = entry_invalidation(entry, price)
    if invalidation:
        return invalidation
    if entry_type == "pullback":
        if opening < floor or low < floor:
            return "Skipped: price broke below the entry range."
    else:
        if opening > entry:
            return "Skipped: market opened above the breakout entry."
        if high < entry:
            return "Waiting: breakout trigger has not been reached."
        if price > entry:
            return "Waiting: price exceeds the maximum entry; no chasing."
    if price < floor:
        return "Skipped: current price is below the entry range."
    return None


def _reserved_buys(orders):
    reserved = Decimal(0)
    for order in orders:
        if order.get("side") == "buy":
            remaining = max(Decimal(0), decimal(order.get("qty")) - decimal(order.get("filled_qty", 0)))
            if remaining and not order.get("limit_price"):
                return None
            reserved += remaining * decimal(order.get("limit_price") or 0)
    return reserved


def occupied_symbols(positions, orders):
    held = {p["symbol"].replace(".", "-") for p in positions if decimal(p.get("qty")) != 0}
    return held | {o["symbol"].replace(".", "-") for o in orders}


def order_payload(signal, symbol, client_id, account, positions, orders, observation=None, *,
                  broker_entry=False, unreported=(), daily=False):
    """Size a whole-share bracket. Watchlist entries rest at the broker on confirmation."""
    expected = RULES.version if daily and broker_entry else STRATEGY
    if (signal.get("strategy") != expected or signal.get("reward_r") != 2
            or signal.get("liquidity_sessions", 0) < 20
            or decimal(signal.get("average_dollar_volume", 0)) < MIN_DOLLAR_VOLUME):
        return None, "Skipped: requires DR1 confirmation, 2R and 20-session average dollar volume of $10m."
    entry_type = signal.get("entry_type")
    if entry_type not in ("pullback", "breakout"):
        return None, "Skipped: unsupported entry type."
    stop, entry, target, floor, peak = [decimal(signal.get(k)) for k in
                                       ("stop", "entry", "target", "entry_floor", "peak")]
    if (not 0 < stop < floor <= entry < target <= peak
            or target - entry < 2 * (entry - stop)
            or any(v != v.quantize(Decimal(".01")) for v in (stop, entry, target))):
        return None, "Skipped: invalid entry range or less than 2R before resistance."
    if not broker_entry:
        reason = _legacy_entry_check(entry_type, stop, entry, target, floor, observation)
        if reason:
            return None, reason
    occupied = occupied_symbols(positions, (*orders, *unreported))
    if symbol in occupied:
        return None, "Waiting: this symbol already has a position or open order."
    if len(occupied) >= MAX_POSITIONS:
        return None, "Waiting: five-symbol portfolio limit reached."
    # Reported open buys already reduce Alpaca buying power. A buy that is
    # still missing from the snapshot must also be reserved against that figure.
    reserved, extra = _reserved_buys(orders), _reserved_buys(unreported)
    if reserved is None or extra is None:
        return None, "Waiting: an existing uncapped buy prevents reliable cash sizing."
    equity = decimal(account.get("equity"))
    available = min(decimal(account.get("cash")) - reserved, decimal(account.get("buying_power"))) - extra
    quantity = int(min(equity * RISK_FRACTION / (entry - stop),
                       equity * POSITION_FRACTION / entry, available / entry))
    if quantity < 1:
        return None, "Waiting: insufficient cash or risk capacity for one share."
    payload = dict(symbol=symbol.replace("-", "."), qty=str(quantity), side="buy", type="limit",
                   time_in_force="gtc", order_class="bracket", extended_hours=False,
                   limit_price=str(entry), take_profit=dict(limit_price=str(target)),
                   stop_loss=dict(stop_price=str(stop)), client_order_id=client_id)
    if broker_entry and entry_type == "breakout":
        payload.update(type="stop_limit", stop_price=str(entry))
    return payload, "Ready"


def reconcile(db, keys, account_id, is_open, session_day, lease):
    """Resolve ambiguous submissions without repeating POST; leave filled bracket protection alone."""
    unresolved = False
    records = db.execute("""SELECT client_id,symbol,signal_time,state,payload FROM alpaca_signal_orders
        WHERE account_id=? AND state NOT IN ('waiting','skipped','invalidated','filled','canceled','expired','rejected','replaced')""",
                         (account_id,)).fetchall()
    for client_id, symbol, stamp, state, raw in records:
        renew_lease(db, lease)
        order = broker.by_client_id(keys, client_id)
        if order is None:
            record(db, client_id, account_id, symbol, stamp, "unknown",
                   "Submission outcome unknown; no new orders until reconciled.")
            unresolved = True
            continue
        status = order.get("status", "unknown")
        if not order.get("id") or order.get("client_order_id") != client_id:
            raise alpaca.AlpacaError("Broker order identity could not be verified.")
        details = f"Alpaca: {status}"
        if status not in TERMINAL:
            payload = json.loads(raw)
            submitted_day = payload.pop("execution_day")
            # GTC exit legs remain for swing positions; cancel only an entirely unfilled parent.
            cancel_entry = not is_open or submitted_day != session_day
            if is_open and not cancel_entry and decimal(order.get("filled_qty")) == 0:
                try:
                    observation = market_observation(symbol, time.time())
                    cancel_entry = (observation["low"] <= decimal(payload["stop_loss"]["stop_price"])
                                    or observation["high"] >= decimal(payload["take_profit"]["limit_price"])
                                    or bool(entry_invalidation(payload["limit_price"], observation["price"])))
                except (alpaca.AlpacaError, OSError, KeyError, TypeError, ValueError):
                    # Cancel an unfilled entry when its price cannot be monitored safely.
                    cancel_entry = True
            if cancel_entry and decimal(order.get("filled_qty")) == 0:
                broker.cancel(keys, order["id"])
                status, details = "cancel_pending", "Cancel requested for an unfilled entry: session ended, entry moved too far from price, or setup cannot be verified."
        record(db, client_id, account_id, symbol, stamp, status, details, broker_id=order["id"])
    return unresolved


def renew_lease(db, lease):
    with db:
        changed = db.execute("UPDATE alpaca_execution_lock SET expires=? WHERE id=1 AND owner=? AND expires>?",
                             (time.time()+300, lease, time.time())).rowcount
    if not changed:
        raise alpaca.AlpacaError("Paper executor lease expired; another worker may have taken over.")


def execute_pending(db, *, allow_entries=True):
    """Serialize account sizing across workers sharing this database."""
    lease = uuid.uuid4().hex
    with db:
        db.execute("CREATE TABLE IF NOT EXISTS alpaca_execution_lock (id INTEGER PRIMARY KEY, owner TEXT, expires REAL)")
        claimed = db.execute("""INSERT INTO alpaca_execution_lock VALUES (1,?,?) ON CONFLICT(id)
            DO UPDATE SET owner=excluded.owner,expires=excluded.expires WHERE alpaca_execution_lock.expires<?""",
                             (lease,time.time()+300,time.time())).rowcount
    if not claimed:
        return "Another worker is checking paper execution."
    try:
        return _execute_pending(db, lease, allow_entries=allow_entries)
    finally:
        with db:
            db.execute("DELETE FROM alpaca_execution_lock WHERE id=1 AND owner=?", (lease,))


def _execute_pending(db, lease, *, allow_entries=True):
    from market_scan import ELIGIBLE, screen_params
    max_entry_gap_pct()  # Report invalid configuration before inspecting or submitting orders.
    initialise(db)
    keys = alpaca.credentials()
    market_clock = broker.clock(keys)
    now = datetime.fromisoformat(market_clock["timestamp"].replace("Z", "+00:00"))
    if abs(now.timestamp() - time.time()) > 120 or type(market_clock.get("is_open")) is not bool:
        raise alpaca.AlpacaError("Broker clock is stale or invalid.")
    # Alpaca's clock is US Eastern; dates come from its offset, not the host timezone.
    session_day = now.date().isoformat()
    snapshot = alpaca.fetch_snapshot(keys)
    account = snapshot["account"]
    account_id = account["id"]
    if reconcile(db, keys, account_id, market_clock["is_open"], session_day, lease):
        return "Submission outcome unknown; new entries paused pending broker reconciliation."
    if not allow_entries:
        return "New paper entries paused until the market screen refresh succeeds."
    if (account.get("status") != "ACTIVE" or account.get("currency") != "USD"
            or any(account.get(k) is not False for k in ("trading_blocked", "account_blocked"))):
        return "Paper account is not active for trading."
    if not market_clock["is_open"]:
        return "Paper execution enabled; waiting for the next regular market session."
    selection = market_selection()
    if selection.version != STRATEGY:
        return "Paper execution requires DR1 rules mode."
    days = broker.calendar(keys, (now.date() - timedelta(days=14)).isoformat(), session_day)
    dates = sorted(d["date"] for d in days)
    if not dates or dates[-1] != session_day or len(dates) < 2:
        raise alpaca.AlpacaError("Cannot verify the preceding market session.")
    previous = dates[-2]
    candidates = db.execute(f"""SELECT symbol,bar,evidence FROM daily_market_scan
        WHERE {ELIGIBLE} AND strategy=? AND state='match' AND checked >= ?
        ORDER BY symbol""", (*screen_params(now.timestamp()), STRATEGY, int(now.timestamp()) - 86400)).fetchall()
    submitted, considered = 0, 0
    for symbol, stamp, raw in candidates:
        renew_lease(db, lease)
        signal = json.loads(raw)
        if (session_date(stamp).isoformat() != previous or signal.get("time") != stamp
                or monday(stamp) != monday(now.timestamp()) - 7 or signal.get("strategy") != STRATEGY):
            continue
        setup = next((e for e in signal.get("events", []) if e.get("kind") == "setup"
                      and e.get("signal_time") == stamp), None)
        if not setup or setup.get("blocked"):
            continue
        considered += 1
        client_id = identifier(account_id, symbol, stamp)
        existing = db.execute("SELECT state FROM alpaca_signal_orders WHERE client_id=?", (client_id,)).fetchone()
        if existing and existing[0] not in ("waiting",):
            continue
        # First recover an order even if the local journal was lost.
        prior = broker.by_client_id(keys, client_id)
        if prior:
            # Without a journal's execution date, quarantine rather than recreate an order.
            record(db, client_id, account_id, symbol, stamp, "recovered",
                   "Recovered existing broker order; submission suppressed.",
                   dict(execution_day=session_day), prior.get("id"))
            continue
        info = broker.asset(keys, symbol.replace("-", "."))
        if (not info or info.get("status") != "active" or info.get("tradable") is not True
                or info.get("class") != "us_equity"):
            record(db, client_id, account_id, symbol, stamp, "skipped", "Asset is not an active tradable US equity.")
            continue
        try:
            observation = market_observation(symbol, now.timestamp())
            payload, detail = order_payload(signal, symbol, client_id, account,
                                            snapshot["positions"], snapshot["orders"], observation)
        except (alpaca.AlpacaError, OSError, ValueError, KeyError, TypeError):
            record(db, client_id, account_id, symbol, stamp, "waiting", "Waiting for valid, fresh market data.")
            continue
        if payload is None:
            state = ("invalidated" if detail.startswith("Invalidated") else
                     "skipped" if detail.startswith("Skipped") else "waiting")
            record(db, client_id, account_id, symbol, stamp,
                   state, detail)
            continue
        fresh_clock = broker.clock(keys)
        fresh_time = datetime.fromisoformat(fresh_clock["timestamp"].replace("Z", "+00:00"))
        close = datetime.fromisoformat(fresh_clock["next_close"].replace("Z", "+00:00"))
        if (fresh_clock.get("is_open") is not True or fresh_time.date().isoformat() != session_day
                or abs(fresh_time.timestamp() - time.time()) > 120 or (close-fresh_time).total_seconds() < 60):
            return "Waiting: market closed or within one minute of closing; no new entries."
        renew_lease(db, lease)
        # Claim and commit BEFORE transmission. A crash or timeout cannot cause a second POST.
        with db:
            claimed = db.execute("""INSERT INTO alpaca_signal_orders VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(client_id) DO UPDATE SET state=excluded.state,detail=excluded.detail,
                payload=excluded.payload,updated=excluded.updated WHERE alpaca_signal_orders.state='waiting'""",
                (client_id, account_id, symbol, stamp, "submitting", "Submission in progress",
                 json.dumps(dict(payload, execution_day=session_day)), None, int(time.time()))).rowcount
        if not claimed:
            continue
        try:
            order = broker.submit(keys, payload)
            if (not isinstance(order, dict) or not order.get("id")
                    or order.get("client_order_id") != client_id):
                raise alpaca.AlpacaError("Order acknowledgment is incomplete.")
            record(db, client_id, account_id, symbol, stamp, order.get("status", "accepted"),
                   "Paper bracket submitted to Alpaca.", broker_id=order["id"])
            submitted += 1
            # Use a new account snapshot before sizing another order.
            snapshot = alpaca.fetch_snapshot(keys)
            account = snapshot["account"]
        except alpaca.AlpacaError as exc:
            status = getattr(exc, "status", None)
            # A 422 can also mean this client ID exists: reconcile instead of re-posting.
            state = "rejected" if status in (400, 401, 403) else "unknown"
            record(db, client_id, account_id, symbol, stamp, state, str(exc))
            return f"Paper submission {state}; see execution status."
    return f"Paper execution checked {considered} current setups; submitted {submitted} new brackets."
