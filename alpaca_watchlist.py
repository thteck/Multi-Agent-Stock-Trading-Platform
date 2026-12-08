"""Manage the legacy DR1 shortlist and the selector's two paper-account watchlists."""
import json
import re
import threading
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from alpaca import AlpacaError, BASE_URL, NoRedirect, credentials

WATCHLIST_NAME = "DR1"
SELECTOR_WATCHLISTS = {"daily": "DR1 Daily", "weekly": "DR1 Weekly"}
_PATHS = {name: "/v2/watchlists:by_name?" + urlencode({"name": name})
          for name in (WATCHLIST_NAME, *SELECTOR_WATCHLISTS.values())}
_BY_NAME = _PATHS[WATCHLIST_NAME]
_MEMBER_PATH = re.compile(r"/v2/watchlists/[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}/[A-Z]{1,6}(?:\.[A-Z])?")
_lock = threading.Lock()


class _RequestError(AlpacaError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def broker_symbol(symbol):
    """Translate the scanner's Yahoo class-share notation to Alpaca's."""
    if not isinstance(symbol, str):
        raise AlpacaError("Invalid watchlist stock symbol.")
    symbol = symbol.strip().upper()
    if not re.fullmatch(r"[A-Z]{1,6}(?:[.-][A-Z])?", symbol):
        raise AlpacaError("Invalid watchlist stock symbol.")
    return symbol.replace("-", ".")


def _request(method, path, keys, payload=None):
    allowed = ((method == "GET" and path in _PATHS.values() and payload is None)
               or (method == "POST" and path == "/v2/watchlists"
                   and any(payload == {"name": name, "symbols": []} for name in _PATHS))
               or (method == "DELETE" and _MEMBER_PATH.fullmatch(path) and payload is None)
               or (method == "POST" and path in _PATHS.values() and isinstance(payload, dict)
                   and set(payload) == {"symbol"}
                   and broker_symbol(payload["symbol"]) == payload["symbol"]))
    if not allowed:
        raise AlpacaError("Unsupported DR1 watchlist request.")
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = Request(BASE_URL + path, data=data, headers={
        "APCA-API-KEY-ID": keys[0], "APCA-API-SECRET-KEY": keys[1],
        "Accept": "application/json", "Content-Type": "application/json",
        "User-Agent": "DR1-paper-watchlist/1.0"}, method=method)
    try:
        with build_opener(NoRedirect()).open(request, timeout=10) as response:
            return json.load(response)
    except HTTPError as exc:
        messages = {401: "Paper API credentials were rejected.",
                    403: "Access to the paper watchlist was denied.",
                    404: "The DR1 watchlist was not found.",
                    429: "Alpaca rate limit reached; try again shortly."}
        raise _RequestError(messages.get(exc.code,
            f"Alpaca watchlist returned HTTP {exc.code}. Try again later."), exc.code) from None
    except (HTTPException, URLError, TimeoutError, OSError):
        raise _RequestError("Cannot reach Alpaca's paper watchlist. Try again shortly.") from None
    except (ValueError, UnicodeError):
        raise _RequestError("Alpaca returned an invalid watchlist response.") from None


def _watchlist(value, name=WATCHLIST_NAME):
    if (not isinstance(value, dict) or value.get("name") != name
            or not isinstance(value.get("id"), str) or not value["id"].strip()
            or not isinstance(value.get("assets"), list)
            or not all(isinstance(asset, dict) and isinstance(asset.get("symbol"), str)
                       and asset["symbol"].strip() for asset in value["assets"])):
        raise AlpacaError(f"Alpaca returned an incomplete {name} watchlist.")
    symbols = []
    for asset in value["assets"]:
        try:
            symbol = broker_symbol(asset["symbol"]).replace(".", "-")
        except AlpacaError:
            # Preserve unsupported assets at Alpaca without sending them to the
            # US-equity scanner (for example a manually added crypto pair).
            continue
        if symbol not in symbols:
            symbols.append(symbol)
    return {**value, "symbols": symbols, "exists": True}


def _load(keys, name=WATCHLIST_NAME):
    try:
        return _watchlist(_request("GET", _PATHS[name], keys), name)
    except _RequestError as exc:
        if exc.status == 404:
            return dict(id=None, name=name, assets=[], symbols=[], exists=False)
        raise


def load_watchlist(keys=None):
    """Read DR1 directly from Alpaca; a missing list is an explicit empty state."""
    return _load(credentials() if keys is None else keys)


def read_selector_watchlists(keys=None):
    """Return scanner symbols by timeframe. Missing lists are absent, empty lists are []."""
    keys = credentials() if keys is None else keys
    lists = {}
    for frame, name in SELECTOR_WATCHLISTS.items():
        current = _load(keys, name)
        if current["exists"]:
            lists[frame] = current["symbols"]
    return lists


def _set_member(keys, current, symbol, present):
    name = current["name"]
    scanner_symbol = symbol.replace(".", "-")
    try:
        if present:
            result = _request("POST", _PATHS[name], keys, {"symbol": symbol})
        else:
            result = _request("DELETE", f'/v2/watchlists/{current["id"]}/{symbol}', keys)
        saved = _watchlist(result, name)
        if (scanner_symbol in saved["symbols"]) != present:
            raise AlpacaError(f"Alpaca did not confirm {symbol} membership in {name}.")
    except AlpacaError:
        # Concurrent writers can remove the same symbol, or receive a duplicate on add.
        saved = _load(keys, name)
        if not saved["exists"] or (scanner_symbol in saved["symbols"]) != present:
            raise


def publish_selector_watchlists(snapshot, keys=None, *, checked_symbols):
    """Sync individual memberships only for symbols assessed by this scanner."""
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("plans"), list):
        raise AlpacaError("A complete selector snapshot is required to sync watchlists.")
    desired = {frame: set() for frame in SELECTOR_WATCHLISTS}
    for plan in snapshot["plans"]:
        if not isinstance(plan, dict) or plan.get("frame") not in desired:
            raise AlpacaError("Invalid timeframe in the selector snapshot.")
        desired[plan["frame"]].add(broker_symbol(plan.get("symbol")))
    if not isinstance(checked_symbols, dict) or checked_symbols.keys() != desired.keys():
        raise AlpacaError("Supply checked symbols for each selector timeframe.")
    checked = {}
    for frame, symbols in checked_symbols.items():
        if not isinstance(symbols, (set, frozenset, list, tuple)):
            raise AlpacaError("Pass a collection of checked stock symbols.")
        checked[frame] = {broker_symbol(symbol) for symbol in symbols}
    keys = credentials() if keys is None else keys
    with _lock:
        current = {frame: _load(keys, name) for frame, name in SELECTOR_WATCHLISTS.items()}
        for frame, listing in current.items():
            if not listing["exists"]:
                listing = _create(keys, listing["name"])
            existing = {asset["symbol"] for asset in listing["assets"]}
            for symbol in sorted(checked[frame] & (existing ^ desired[frame])):
                _set_member(keys, listing, symbol, symbol in desired[frame])


def _create(keys, name):
    try:
        return _watchlist(_request("POST", "/v2/watchlists", keys,
                                  {"name": name, "symbols": []}), name)
    except AlpacaError as exc:
        # Creation may have succeeded despite a timeout, or another process
        # may have created DR1 first. Reconcile by name before any later retry.
        try:
            current = _load(keys, name)
        except AlpacaError:
            raise exc from None
        if current["exists"]:
            return current
        raise exc from None


def _ensure(keys):
    current = _load(keys)
    return current if current["exists"] else _create(keys, WATCHLIST_NAME)


def ensure_watchlist(keys=None):
    """Create DR1 only if absent, without replacing any existing assets."""
    keys = credentials() if keys is None else keys
    with _lock:
        return _ensure(keys)


def add_symbols(symbols, keys=None):
    """Append shortlisted stocks; retries first read Alpaca's current list.

    An ambiguous append is reconciled with GET, never blindly repeated. A
    failure can leave earlier symbols added; the next call resumes from Alpaca.
    """
    if isinstance(symbols, (str, bytes)):
        raise AlpacaError("Pass a collection of watchlist stock symbols.")
    try:
        requested = list(dict.fromkeys(broker_symbol(symbol) for symbol in symbols))
    except TypeError:
        raise AlpacaError("Pass a collection of watchlist stock symbols.") from None
    keys = credentials() if keys is None else keys
    with _lock:
        current = _ensure(keys)
        for symbol in requested:
            if symbol.replace(".", "-") in current["symbols"]:
                continue
            try:
                current = _watchlist(_request("POST", _BY_NAME, keys, {"symbol": symbol}))
                if symbol.replace(".", "-") not in current["symbols"]:
                    raise AlpacaError("Alpaca did not confirm the stock in the DR1 watchlist.")
            except AlpacaError as exc:
                try:
                    current = _load(keys)
                except AlpacaError:
                    raise exc from None
                if symbol.replace(".", "-") not in current["symbols"]:
                    raise exc from None
        return current
