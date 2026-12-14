"""Narrow authenticated transport for DR1 paper orders; never uses a live host."""
import json
import re
from http.client import HTTPException
from datetime import date
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, build_opener

from alpaca import AlpacaError, BASE_URL, NoRedirect
from dr1 import profit_target


class PaperAPIError(AlpacaError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def _request(path, keys, *, method="GET", payload=None, missing_ok=False):
    request = Request(BASE_URL + path, method=method,
                      data=json.dumps(payload).encode() if payload is not None else None,
                      headers={"APCA-API-KEY-ID": keys[0], "APCA-API-SECRET-KEY": keys[1],
                               "Accept": "application/json", "Content-Type": "application/json"})
    try:
        with build_opener(NoRedirect()).open(request, timeout=10) as response:
            return None if response.status == 204 else json.load(response)
    except HTTPError as exc:
        if missing_ok and exc.code == 404:
            return None
        raise PaperAPIError(f"Alpaca paper API returned HTTP {exc.code}.", exc.code) from None
    except (HTTPException, URLError, TimeoutError, OSError):
        raise PaperAPIError("Cannot reach Alpaca paper API; order outcome may be unknown.") from None
    except (ValueError, UnicodeError):
        raise PaperAPIError("Alpaca paper API returned an invalid response.") from None


def clock(keys):
    return _request("/v2/clock", keys)


def calendar(keys, start, end):
    start, end = date.fromisoformat(start), date.fromisoformat(end)
    return _request("/v2/calendar?" + urlencode(dict(start=start, end=end)), keys)


def asset(keys, symbol):
    if not re.fullmatch(r"[A-Z]{1,6}(?:[.-][A-Z])?", symbol):
        raise AlpacaError("Invalid stock symbol.")
    return _request("/v2/assets/" + symbol, keys, missing_ok=True)


def by_client_id(keys, client_id):
    if not re.fullmatch(r"dr1-[a-f0-9]{40}", client_id):
        raise AlpacaError("Invalid DR1 order identifier.")
    return _request("/v2/orders:by_client_order_id?" + urlencode(dict(client_order_id=client_id)),
                    keys, missing_ok=True)


def cancel(keys, order_id):
    if not re.fullmatch(r"[a-fA-F0-9-]{36}", order_id):
        raise AlpacaError("Invalid broker order identifier.")
    return _request("/v2/orders/" + order_id, keys, method="DELETE")


def submit(keys, payload):
    """Accept only whole-share, price-capped long brackets with persistent protection."""
    fields = {"symbol", "qty", "side", "type", "time_in_force", "order_class", "limit_price",
              "take_profit", "stop_loss", "client_order_id", "extended_hours"}
    try:
        if payload["type"] == "stop_limit":
            fields.add("stop_price")
            if Decimal(str(payload["stop_price"])) != Decimal(str(payload["limit_price"])):
                raise ValueError()
        if (set(payload) != fields or payload["side"] != "buy" or payload["type"] not in ("limit", "stop_limit")
                or payload["order_class"] != "bracket" or payload["time_in_force"] != "gtc"
                or payload["extended_hours"] is not False
                or not re.fullmatch(r"[A-Z]{1,6}(?:\.[A-Z])?", payload["symbol"])
                or not re.fullmatch(r"[1-9][0-9]*", payload["qty"])
                or not re.fullmatch(r"dr1-[a-f0-9]{40}", payload["client_order_id"])
                or set(payload["take_profit"]) != {"limit_price"}
                or set(payload["stop_loss"]) != {"stop_price"}):
            raise ValueError()
        stop, entry, target = [Decimal(str(v)) for v in
                               (payload["stop_loss"]["stop_price"], payload["limit_price"],
                                payload["take_profit"]["limit_price"])]
        if (any(not p.is_finite() or p != p.quantize(Decimal(".01")) for p in (stop, entry, target))
                or not 0 < stop < entry < target or target != profit_target(entry, stop)):
            raise ValueError()
    except (KeyError, TypeError, ValueError, InvalidOperation):
        raise AlpacaError("Invalid DR1 paper bracket.") from None
    return _request("/v2/orders", keys, method="POST", payload=payload)
