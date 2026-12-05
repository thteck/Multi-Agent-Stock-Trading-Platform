"""Shared DR1 account sizing and bracket validation. No broker mutations."""
import hashlib
import json
import time
from decimal import Decimal, InvalidOperation

import alpaca
from entry_policy import entry_invalidation
from weekly import STRATEGY
from monitor import chart_url, parse_quote, stock_chart, stock_bars
from signal_selection import RULES


MIN_DOLLAR_VOLUME = 10_000_000
RISK_FRACTION = Decimal(".01")
POSITION_FRACTION = Decimal(".10")
MAX_POSITIONS = 5
TERMINAL = {"filled", "canceled", "expired", "rejected", "replaced"}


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
    """Intraday entry checks for offline order sizing."""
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


def execute_pending(db, *, allow_entries=True):
    """Reject old SQLite workers before accessing the broker or saved order journal."""
    raise RuntimeError("SQLite paper execution is disabled. Only the Trade Selector may submit orders.")
