"""Keep the DR1 shortlist in the Alpaca paper account, with no local store."""
import json
import re
import threading
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener

from alpaca import AlpacaError, BASE_URL, NoRedirect, credentials

WATCHLIST_NAME = "DR1"
_BY_NAME = "/v2/watchlists:by_name?name=DR1"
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
    allowed = ((method == "GET" and path == _BY_NAME and payload is None)
               or (method == "POST" and path == "/v2/watchlists"
                   and payload == {"name": WATCHLIST_NAME, "symbols": []})
               or (method == "POST" and path == _BY_NAME and isinstance(payload, dict)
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


def _watchlist(value):
    if (not isinstance(value, dict) or value.get("name") != WATCHLIST_NAME
            or not isinstance(value.get("id"), str) or not value["id"].strip()
            or not isinstance(value.get("assets"), list)
            or not all(isinstance(asset, dict) and isinstance(asset.get("symbol"), str)
                       and asset["symbol"].strip() for asset in value["assets"])):
        raise AlpacaError("Alpaca returned an incomplete DR1 watchlist.")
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


def _load(keys):
    try:
        return _watchlist(_request("GET", _BY_NAME, keys))
    except _RequestError as exc:
        if exc.status == 404:
            return dict(id=None, name=WATCHLIST_NAME, assets=[], symbols=[], exists=False)
        raise


def load_watchlist(keys=None):
    """Read DR1 directly from Alpaca; a missing list is an explicit empty state."""
    return _load(credentials() if keys is None else keys)


def _ensure(keys):
    current = _load(keys)
    if current["exists"]:
        return current
    try:
        return _watchlist(_request("POST", "/v2/watchlists", keys,
                                  {"name": WATCHLIST_NAME, "symbols": []}))
    except AlpacaError as exc:
        # Creation may have succeeded despite a timeout, or another process
        # may have created DR1 first. Reconcile by name before any later retry.
        try:
            current = _load(keys)
        except AlpacaError:
            raise exc from None
        if current["exists"]:
            return current
        raise exc from None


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
