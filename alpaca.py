"""Read account snapshots directly from Alpaca's HTTPS paper-trading API."""
import copy
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener

BASE_URL = "https://paper-api.alpaca.markets"
CONFIG = Path(__file__).with_name("alpaca.local.json")


class AlpacaError(RuntimeError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise AlpacaError("Alpaca returned a redirect; credentials were not forwarded.")


def credentials():
    key = os.environ.get("APCA_API_KEY_ID", "")
    secret = os.environ.get("APCA_API_SECRET_KEY", "")
    if key or secret:
        pair = (key, secret)
    else:
        try:
            data = json.loads(CONFIG.read_text(encoding="utf-8-sig")) if CONFIG.exists() else {}
            pair = (data.get("key_id", ""), data.get("secret_key", ""))
        except (OSError, ValueError, AttributeError):
            raise AlpacaError("Invalid alpaca.local.json. Use the format in alpaca.example.json.") from None
    if not all(isinstance(v, str) and v.strip() and not any(c.isspace() for c in v) for v in pair):
        raise AlpacaError("Add your paper API key and secret to alpaca.local.json, or set APCA_API_KEY_ID and APCA_API_SECRET_KEY together.")
    return pair


def cursor(value):
    if value in (None, ""):
        return None
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9:._-]{1,512}", value):
        raise AlpacaError("Invalid history page. Return to the newest records and try again.")
    return value


def validate_request(path):
    parts = urlsplit(path)
    allowed = {"/v2/account": set(), "/v2/positions": set(),
               "/v2/orders": {"status", "limit", "nested", "direction", "before_order_id", "symbols", "side"},
               "/v2/account/activities/FILL": {"direction", "page_size", "page_token"}}
    try:
        params = parse_qs(parts.query, strict_parsing=True, keep_blank_values=True)
        if (parts.scheme or parts.netloc or parts.fragment or parts.path not in allowed
                or set(params) - allowed[parts.path] or any(len(v) != 1 for v in params.values())):
            raise ValueError()
        values = {k: v[0] for k, v in params.items()}
        if parts.path == "/v2/orders":
            if (values.get("status") not in ("open", "closed", "all") or values.get("nested", "false") != "false"
                    or values.get("side", "buy") != "buy"
                    or ("symbols" in values and not all(re.fullmatch(r"[A-Z]{1,6}(?:\.[A-Z])?", s)
                                                        for s in values["symbols"].split(",")))
                    or not 1 <= int(values.get("limit", "100")) <= 500):
                raise ValueError()
        if parts.path.endswith("/FILL") and not 1 <= int(values.get("page_size", "100")) <= 100:
            raise ValueError()
        if values.get("direction", "desc") != "desc":
            raise ValueError()
        cursor(values.get("page_token"))
        cursor(values.get("before_order_id"))
    except (ValueError, TypeError):
        raise AlpacaError("Unsupported account snapshot request.")


def get(path, keys):
    validate_request(path)
    request = Request(BASE_URL + path, headers={
        "APCA-API-KEY-ID": keys[0], "APCA-API-SECRET-KEY": keys[1],
        "Accept": "application/json", "User-Agent": "DR1-paper-dashboard/1.0"}, method="GET")
    try:
        with build_opener(NoRedirect()).open(request, timeout=10) as response:
            return json.load(response)
    except HTTPError as exc:
        messages = {401: "Paper API credentials were rejected.", 403: "Access to the paper account was denied.",
                    429: "Alpaca rate limit reached; try again shortly."}
        raise AlpacaError(messages.get(exc.code, f"Alpaca returned HTTP {exc.code}. Try again later.")) from None
    except (URLError, TimeoutError, OSError):
        raise AlpacaError("Cannot reach Alpaca's paper API. Check the internet connection and try again.") from None
    except (ValueError, UnicodeError):
        raise AlpacaError("Alpaca returned an invalid response.") from None


def rows(value, label, *, ids=False):
    if (not isinstance(value, list) or not all(isinstance(r, dict) for r in value)
            or (ids and not all(isinstance(r.get("id"), str) and r["id"] for r in value))):
        raise AlpacaError(f"Alpaca returned incomplete {label}.")
    return value


def order_page(keys, status, limit, token=None, *, buy_symbols=()):
    params = dict(status=status, limit=limit, nested="false", direction="desc")
    if buy_symbols:
        params.update(symbols=",".join(buy_symbols), side="buy")
    if cursor(token):
        params["before_order_id"] = token
    return rows(get("/v2/orders?" + urlencode(params), keys), "orders", ids=True)


def is_dr1_entry(order):
    return (order.get("side") == "buy" and order.get("order_class") == "bracket"
            and isinstance(order.get("client_order_id"), str)
            and re.fullmatch(r"dr1-[a-f0-9]{40}", order["client_order_id"]) is not None)


def latest_dr1_entries(keys, symbols):
    """Find the latest actual DR1 buy per watchlist symbol, including terminal orders."""
    entries = {}
    broker_symbols = sorted({s.replace("-", ".") for s in symbols})
    for start in range(0, len(broker_symbols), 50):
        group = broker_symbols[start:start+50]
        remaining = set(group)
        token = None
        seen = set()
        while remaining:
            orders = order_page(keys, "all", 500, token, buy_symbols=group)
            for order in orders:
                symbol = order.get("symbol")
                if symbol in remaining and is_dr1_entry(order):
                    if not order.get("status"):
                        raise AlpacaError("Alpaca returned a DR1 order without a status.")
                    entries[symbol.replace(".", "-")] = order
                    remaining.remove(symbol)
            if len(orders) < 500 or not remaining:
                break
            token = orders[-1]["id"]
            if token in seen or len(seen) >= 19:
                raise AlpacaError("Unable to retrieve the complete DR1 buy order history.")
            seen.add(token)
    return entries


def open_orders(keys):
    result, seen, token = [], set(), None
    deadline = time.monotonic() + 30
    for _ in range(20):
        if time.monotonic() > deadline:
            raise AlpacaError("The complete open-order list took too long to retrieve. Try again.")
        batch = order_page(keys, "open", 500, token)
        for order in batch:
            if order["id"] not in seen:
                result.append(order)
                seen.add(order["id"])
        if len(batch) < 500:
            return result
        next_token = cursor(batch[-1]["id"])
        if next_token == token:
            raise AlpacaError("Alpaca open-order pagination did not advance. Try again.")
        token = next_token
    raise AlpacaError("The open-order list exceeds the retrieval limit; a partial list will not be displayed.")


def fetch_snapshot(keys):
    account = get("/v2/account", keys)
    positions = rows(get("/v2/positions", keys), "positions")
    orders = open_orders(keys)
    if (not isinstance(account, dict) or not account.get("id") or not account.get("currency")
            or not isinstance(positions, list) or not isinstance(orders, list)
            or not all(isinstance(r, dict) for r in positions + orders)):
        raise AlpacaError("Alpaca returned an incomplete account snapshot.")
    return dict(account=account, positions=positions, orders=orders,
                fetched_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                orders_truncated=False)


def fetch_orders(keys, status="all", order_token=None):
    """Current balances and positions with one page of individual broker orders."""
    if status not in ("all", "open", "closed"):
        raise ValueError("Order status must be all, open or closed.")
    order_token = cursor(order_token)
    account = get("/v2/account", keys)
    if not isinstance(account, dict) or not account.get("id") or not account.get("currency"):
        raise AlpacaError("Alpaca returned an incomplete account snapshot.")
    positions = rows(get("/v2/positions", keys), "positions")
    orders = order_page(keys, status, 100, order_token)
    next_token = cursor(orders[-1]["id"]) if len(orders) == 100 else None
    if next_token and next_token == order_token:
        raise AlpacaError("Alpaca order pagination did not advance. Return to the newest orders.")
    return dict(account=account, positions=positions, orders=orders, next_order_token=next_token,
                fetched_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))


def fetch_history(keys, fill_token=None, order_token=None):
    fill_token, order_token = cursor(fill_token), cursor(order_token)
    params = dict(direction="desc", page_size=100)
    if fill_token:
        params["page_token"] = fill_token
    fills = rows(get("/v2/account/activities/FILL?" + urlencode(params), keys), "executions", ids=True)
    if any(row.get("activity_type") != "FILL" for row in fills):
        raise AlpacaError("Alpaca returned unexpected execution activity.")
    closed = order_page(keys, "closed", 100, order_token)
    next_fill = cursor(fills[-1]["id"]) if len(fills) == 100 else None
    next_order = cursor(closed[-1]["id"]) if len(closed) == 100 else None
    if (next_fill and next_fill == fill_token) or (next_order and next_order == order_token):
        raise AlpacaError("Alpaca history pagination did not advance. Return to the newest records.")
    return dict(fills=fills, closed_orders=closed, next_fill_token=next_fill, next_order_token=next_order,
                fetched_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))


_lock = threading.Lock()
_cache = None
_history_lock = threading.Lock()
_history_cache = {}
_orders_lock = threading.Lock()
_orders_cache = {}


def load_snapshot():
    global _cache
    keys = credentials()
    with _lock:
        if _cache and _cache[0] == keys and time.monotonic() < _cache[1]:
            return copy.deepcopy(_cache[2])
        _cache = None
        result = fetch_snapshot(keys)
        _cache = (keys, time.monotonic() + 30, result)
        return copy.deepcopy(result)


def load_orders(status="all", order_token=None):
    if status not in ("all", "open", "closed"):
        raise ValueError("Order status must be all, open or closed.")
    keys = credentials()
    key = (keys, status, cursor(order_token))
    with _orders_lock:
        cached = _orders_cache.pop(key, None)
        if cached and time.monotonic() < cached[0]:
            _orders_cache[key] = cached
            return copy.deepcopy(cached[1])
        result = fetch_orders(keys, status, key[2])
        if len(_orders_cache) >= 16:
            _orders_cache.pop(next(iter(_orders_cache)))
        _orders_cache[key] = (time.monotonic() + 30, result)
        return copy.deepcopy(result)


def load_history(fill_token=None, order_token=None):
    keys = credentials()
    key = (keys, cursor(fill_token), cursor(order_token))
    with _history_lock:
        cached = _history_cache.pop(key, None)
        if cached and time.monotonic() < cached[0]:
            _history_cache[key] = cached
            return copy.deepcopy(cached[1])
        result = fetch_history(keys, key[1], key[2])
        if len(_history_cache) >= 16:
            _history_cache.pop(next(iter(_history_cache)))
        _history_cache[key] = (time.monotonic() + 30, result)
        return copy.deepcopy(result)


if __name__ == "__main__":
    try:
        print(json.dumps(fetch_snapshot(credentials()), indent=2))
    except AlpacaError as exc:
        raise SystemExit(f"Alpaca paper connection failed: {exc}")
