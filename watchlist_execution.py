"""Execute DR1 paper brackets with Alpaca as the durable order store.

Unsent decisions live only in memory. Session price extremes reconstruct entry
invalidations after a restart; deterministic broker client IDs identify orders.
"""
import re
import threading
import time
from datetime import datetime, timedelta

import alpaca
import alpaca_execution as broker
from entry_policy import entry_invalidation, max_entry_gap_pct
from execution import TERMINAL, decimal, identifier, market_observation, order_payload
from market_scan import screen_limits
from signal_selection import market_selection, session_date
from weekly import STRATEGY, monday


def _clock(keys):
    clock = broker.clock(keys)
    try:
        now = datetime.fromisoformat(clock["timestamp"].replace("Z", "+00:00"))
        if (now.tzinfo is None or abs(now.timestamp() - time.time()) > 120
                or type(clock.get("is_open")) is not bool):
            raise ValueError()
        return clock, now
    except (KeyError, TypeError, ValueError, AttributeError):
        raise alpaca.AlpacaError("Broker clock is stale or invalid.") from None


def _identity(order, client_id):
    if (not isinstance(order, dict) or not order.get("id")
            or order.get("client_order_id") != client_id):
        raise alpaca.AlpacaError("Broker order identity could not be verified.")
    return order


def _nested_order(keys, order):
    order_id = order.get("id", "")
    if not isinstance(order_id, str) or not re.fullmatch(r"[a-fA-F0-9-]{36}", order_id):
        raise alpaca.AlpacaError("Invalid broker order identifier.")
    result = broker._request("/v2/orders/" + order_id + "?nested=true", keys)
    _identity(result, order["client_order_id"])
    if result["id"] != order_id:
        raise alpaca.AlpacaError("Broker order identity could not be verified.")
    return result


def _session_gap(signal, observation):
    # A restored process can reconstruct any earlier gap breach from the day's
    # extremes. This is deliberately stricter than sampled-current-price checks.
    for point in ("low", "high", "price"):
        reason = entry_invalidation(signal["entry"], observation[point])
        if reason:
            return reason + " The regular-session price range preserves this invalidation across restarts."
    return None


class PaperExecutor:
    """One account executor; the monitor serializes workers on this computer."""

    def __init__(self):
        self._records = {}
        self._account_id = None
        self._lock = threading.Lock()

    @property
    def decisions(self):
        return [dict(row) for row in sorted(self._records.values(),
                                           key=lambda row: (-row["updated"], row["symbol"]))]

    def _record(self, client_id, symbol, state, detail, **extra):
        previous = self._records.get(client_id, {})
        self._records[client_id] = dict(previous, client_id=client_id, symbol=symbol,
                                       state=state, detail=detail, updated=int(time.time()), **extra)

    def _reconcile(self, keys, snapshot, clock, now):
        unresolved = False
        orders = {order.get("client_order_id"): order for order in snapshot["orders"]
                  if isinstance(order.get("client_order_id"), str)
                  and re.fullmatch(r"dr1-[a-f0-9]{40}", order["client_order_id"])
                  and order.get("side") == "buy" and order.get("order_class") == "bracket"}
        for client_id, row in list(self._records.items()):
            if row["state"] in ("waiting", "skipped", "invalidated", *TERMINAL):
                continue
            order = broker.by_client_id(keys, client_id)
            if order is None:
                self._record(client_id, row["symbol"], "unknown", "Submission outcome unknown; new entries paused.")
                unresolved = True
                continue
            orders[client_id] = _identity(order, client_id)
        for client_id, order in orders.items():
            _identity(order, client_id)
            symbol = order.get("symbol", self._records.get(client_id, {}).get("symbol", "")).replace(".", "-")
            status = order.get("status", "unknown")
            detail = f"Alpaca: {status}"
            if status not in TERMINAL and decimal(order.get("filled_qty")) == 0:
                cancel_entry = not clock["is_open"]
                try:
                    submitted = datetime.fromisoformat(order["submitted_at"].replace("Z", "+00:00"))
                    cancel_entry = cancel_entry or submitted.tzinfo is None or submitted.astimezone(now.tzinfo).date() != now.date()
                    if not cancel_entry:
                        full = _nested_order(keys, order)
                        # Refresh fill quantity immediately before deciding cancellation.
                        if decimal(full.get("filled_qty")) != 0 or full.get("status") in TERMINAL:
                            self._record(client_id, symbol, full.get("status", status), "Alpaca entry has filled or completed.")
                            continue
                        legs = full.get("legs") or []
                        stop = next(decimal(leg["stop_price"]) for leg in legs
                                    if leg.get("side") == "sell" and leg.get("stop_price"))
                        target = next(decimal(leg["limit_price"]) for leg in legs
                                      if leg.get("side") == "sell" and leg.get("type") == "limit")
                        observation = market_observation(symbol, now.timestamp())
                        cancel_entry = (observation["low"] <= stop or observation["high"] >= target
                                        or bool(_session_gap({"entry": full["limit_price"]}, observation)))
                except (alpaca.AlpacaError, OSError, KeyError, TypeError, ValueError, StopIteration):
                    cancel_entry = True
                if cancel_entry:
                    # The parent may have filled during monitoring or while the
                    # worker was offline. Recheck before canceling its remainder.
                    latest = broker.by_client_id(keys, client_id)
                    if latest is None:
                        self._record(client_id, symbol, "unknown", "Cannot verify the entry before cancellation; new entries paused.")
                        unresolved = True
                        continue
                    _identity(latest, client_id)
                    if decimal(latest.get("filled_qty")) != 0 or latest.get("status") in TERMINAL:
                        self._record(client_id, symbol, latest.get("status", status), "Alpaca entry has filled or completed.")
                        continue
                    broker.cancel(keys, order["id"])
                    status, detail = "cancel_pending", "Cancel requested for an unfilled entry: session ended or setup cannot be verified."
            self._record(client_id, symbol, status, detail, broker_id=order["id"])
            if (status not in TERMINAL and order.get("side") == "buy"
                    and not any(item.get("id") == order["id"] for item in snapshot["orders"])):
                snapshot["orders"] = [*snapshot["orders"], order]
        return unresolved

    def execute(self, candidates, *, allow_entries=True):
        with self._lock:
            return self._execute(candidates, allow_entries=allow_entries)

    def _execute(self, candidates, *, allow_entries):
        max_entry_gap_pct()
        keys = alpaca.credentials()
        clock, now = _clock(keys)
        snapshot = alpaca.fetch_snapshot(keys)
        account = snapshot["account"]
        if self._account_id != account["id"]:
            self._records.clear()
            self._account_id = account["id"]
        if self._reconcile(keys, snapshot, clock, now):
            return "Submission outcome unknown; new entries paused pending broker reconciliation."
        if not allow_entries:
            return "New paper entries paused until market screening and the DR1 watchlist are available."
        if (account.get("status") != "ACTIVE" or account.get("currency") != "USD"
                or any(account.get(k) is not False for k in ("trading_blocked", "account_blocked"))):
            return "Paper account is not active for trading."
        if not clock["is_open"]:
            return "Paper execution enabled; waiting for the next regular market session."
        if market_selection().version != STRATEGY:
            return "Paper execution requires DR1 rules mode."
        session_day = now.date().isoformat()
        days = broker.calendar(keys, (now.date() - timedelta(days=14)).isoformat(), session_day)
        dates = sorted(day["date"] for day in days)
        if not dates or dates[-1] != session_day or len(dates) < 2:
            raise alpaca.AlpacaError("Cannot verify the preceding market session.")
        cap_floor, price_floor = screen_limits()
        considered = submitted = 0
        acknowledged = []
        for candidate in sorted(candidates, key=lambda candidate: candidate["symbol"]):
            symbol, stamp, signal = candidate["symbol"], candidate["bar"], candidate["evidence"]
            if (not stamp or not isinstance(signal, dict)
                    or candidate.get("market_cap", 0) < cap_floor or candidate.get("last_price", 0) < price_floor
                    or candidate.get("screened_at", 0) < now.timestamp() - 2 * 86400
                    or candidate.get("checked", 0) < now.timestamp() - 86400
                    or decimal(signal.get("close", 0)) < decimal(price_floor)
                    or session_date(stamp).isoformat() != dates[-2] or signal.get("time") != stamp
                    or monday(stamp) != monday(now.timestamp()) - 7 or signal.get("strategy") != STRATEGY):
                continue
            setup = next((event for event in signal.get("events", []) if event.get("kind") == "setup"
                          and event.get("signal_time") == stamp), None)
            if not setup or setup.get("blocked"):
                continue
            considered += 1
            client_id = identifier(account["id"], symbol, stamp)
            if self._records.get(client_id, {}).get("state", "waiting") != "waiting":
                continue
            prior = broker.by_client_id(keys, client_id)
            if prior:
                _identity(prior, client_id)
                self._record(client_id, symbol, prior.get("status", "recovered"),
                             "Recovered existing Alpaca order; submission suppressed.", broker_id=prior["id"])
                continue
            info = broker.asset(keys, symbol.replace("-", "."))
            if (not info or info.get("status") != "active" or info.get("tradable") is not True
                    or info.get("class") != "us_equity"):
                self._record(client_id, symbol, "skipped", "Asset is not an active tradable US equity.")
                continue
            try:
                observation = market_observation(symbol, now.timestamp())
                gap = _session_gap(signal, observation)
                payload, detail = ((None, gap) if gap else order_payload(
                    signal, symbol, client_id, account, snapshot["positions"], snapshot["orders"], observation))
            except (alpaca.AlpacaError, OSError, ValueError, KeyError, TypeError):
                self._record(client_id, symbol, "waiting", "Waiting for valid, fresh market data.")
                continue
            if payload is None:
                state = "invalidated" if detail.startswith("Invalidated") else "skipped" if detail.startswith("Skipped") else "waiting"
                self._record(client_id, symbol, state, detail)
                continue
            fresh_clock, fresh_time = _clock(keys)
            close = datetime.fromisoformat(fresh_clock["next_close"].replace("Z", "+00:00"))
            if (not fresh_clock["is_open"] or fresh_time.date().isoformat() != session_day
                    or (close - fresh_time).total_seconds() < 60):
                return "Waiting: market closed or within one minute of closing; no new entries."
            self._record(client_id, symbol, "submitting", "Submission in progress.")
            try:
                order = _identity(broker.submit(keys, payload), client_id)
                self._record(client_id, symbol, order.get("status", "accepted"),
                             "Paper bracket submitted to Alpaca.", broker_id=order["id"])
                submitted += 1
                acknowledged.append(dict(payload, id=order["id"], filled_qty="0"))
                snapshot = alpaca.fetch_snapshot(keys)
                account = snapshot["account"]
                # Reserve the acknowledged order even if the account snapshot is
                # briefly behind the POST response.
                for pending in acknowledged:
                    if (not any(item.get("client_order_id") == pending["client_order_id"] for item in snapshot["orders"])
                            and not any(item.get("symbol") == pending["symbol"] for item in snapshot["positions"])):
                        snapshot = dict(snapshot, orders=[*snapshot["orders"], pending])
            except alpaca.AlpacaError as exc:
                state = "rejected" if getattr(exc, "status", None) in (400, 401, 403) else "unknown"
                self._record(client_id, symbol, state, str(exc))
                return f"Paper submission {state}; awaiting Alpaca reconciliation."
        return f"Paper execution checked {considered} current setups; submitted {submitted} new brackets."
