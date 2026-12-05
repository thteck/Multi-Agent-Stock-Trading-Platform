"""Submit confirmed DR1 entries to Alpaca paper and reconcile broker-owned brackets."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID
from datetime import datetime, timedelta, timezone

import alpaca
import alpaca_execution as broker
from execution import MAX_POSITIONS, TERMINAL, decimal, identifier, occupied_symbols, order_payload
from market_scan import SCAN_INTERVAL, screen_limits
from monitor import fetch_quote
from signal_selection import RULES, market_selection, session_date
from weekly import DAY, STRATEGY, monday


def _clock(keys):
    try:
        clock = broker.clock(keys)
        stamp = clock["timestamp"]
        now = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if now.tzinfo is None or abs(now.timestamp() - time.time()) > 120 or type(clock.get("is_open")) is not bool:
            raise ValueError()
        return now, clock["is_open"]
    except (KeyError, TypeError, ValueError, AttributeError):
        raise alpaca.AlpacaError("Broker clock is stale or invalid.") from None


def _sessions(keys, now, is_open, *, dual=False):
    # The weekly scanner releases Friday's candle on Saturday UTC. Use the
    # exchange calendar for the actual final session, including holiday weeks.
    start = datetime.fromtimestamp((monday(now.timestamp() + 2 * DAY) - 7) * DAY, timezone.utc).date()
    end = start + timedelta(days=4)
    today = now.date().isoformat()
    days = broker.calendar(keys, start.isoformat(), today)
    confirmation = max((d["date"] for d in days if start.isoformat() <= d["date"] <= end.isoformat()), default=None)
    quote_session = max((d["date"] for d in days if d["date"] < today or
                         (d["date"] == today and (is_open or now.strftime("%H:%M") >= d["close"]))), default=None)
    if not dual:
        return confirmation, quote_session
    utc_day = now.astimezone(timezone.utc).date().isoformat()
    daily = max((d["date"] for d in days if d["date"] < utc_day), default=None)
    quoting = next((day for day in days if day["date"] == quote_session), None)
    return {"daily": daily, "weekly": confirmation}, quoting


def _distance(candidate, now, is_open, quote_session):
    quote = candidate.get("quote") or {}
    try:
        stamp = quote["quote_time"]
        price = decimal(quote["price"])
        if (price <= 0 or quote["currency"] != "USD" or quote.get("symbol") != candidate["symbol"]
                or stamp > now.timestamp() or session_date(stamp).isoformat() != quote_session
                or (is_open and now.timestamp() - stamp > 2 * SCAN_INTERVAL)):
            return None
        return abs(decimal(candidate["evidence"]["entry"]) - price) / price
    except (alpaca.AlpacaError, KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def _active_account(account):
    return (account.get("status") == "ACTIVE" and account.get("currency") == "USD"
            and all(account.get(k) is False for k in ("trading_blocked", "account_blocked")))


def _identity(order, client_id, symbol):
    if (not isinstance(order, dict) or not order.get("id") or not order.get("status")
            or not alpaca.is_dr1_entry(order) or order["client_order_id"] != client_id
            or order.get("symbol") != symbol.replace("-", ".")):
        raise alpaca.AlpacaError("Broker order identity could not be verified.")
    return order


def _confirmed(candidate, session, now, cap_floor, price_floor, *, strategy=STRATEGY):
    signal, stamp = candidate["evidence"], candidate["bar"]
    return (isinstance(signal, dict) and stamp and signal.get("time") == stamp
            and signal.get("strategy") == strategy and session_date(stamp).isoformat() == session
            and candidate.get("market_cap", 0) >= cap_floor and candidate.get("last_price", 0) >= price_floor
            and decimal(signal.get("close", 0)) >= decimal(price_floor)
            and 0 <= now - candidate.get("screened_at", 0) <= 2 * DAY
            and 0 <= now - candidate.get("checked", 0) <= DAY
            and any(e.get("kind") == "setup" and e.get("signal_time") == stamp and not e.get("blocked")
                    for e in signal.get("events", [])))


def _selector_price(symbol, quote, now, is_open, session):
    """Require the current session or the closing quote of the last session."""
    if not session or not quote or quote.get("currency") != "USD" or quote.get("symbol") != symbol:
        return None
    stamp = quote.get("quote_time")
    if type(stamp) is not int or stamp > now.timestamp():
        return None

    def when(field):
        return datetime.fromisoformat(session["date"] + "T" + session[field]).replace(tzinfo=now.tzinfo).timestamp()

    reference = now.timestamp() if is_open else when("close")
    if stamp < when("open") or abs(reference - stamp) > 120 or (is_open and stamp > when("close")):
        return None
    try:
        price = decimal(quote.get("price"))
    except alpaca.AlpacaError:
        return None
    return price if price > 0 else None


def _check_cutoff(row, price):
    entry = decimal(row["entry"])
    if entry <= 0:
        row.update(state="skipped", detail="Invalid entry price.")
        return None
    gap = abs(price - entry) / entry
    row.update(price=str(price), gap_pct=float(gap * 100))
    if price * 100 > entry * 102:
        row.update(state="removed", detail="Price is more than 2% above this entry.")
        return None
    return gap


def _assess(row, candidate, price, sessions, now):
    """Monitor expiry and removal before testing whether an order can rest."""
    signal = candidate["evidence"]
    frame = row["frame"]
    expected = sessions[frame]
    date = session_date(row["bar"]).isoformat()
    if expected and date < expected:
        row.update(state="removed", detail="A newer completed candle superseded this setup.")
        return None
    if date != expected:
        row.update(detail="Confirmation session could not be verified.")
        return None
    if price is None:
        row.update(detail="Fresh regular-session quote unavailable.")
        return None
    gap = _check_cutoff(row, price)
    if gap is None:
        return None
    strategy = RULES.version if frame == "daily" else STRATEGY
    if (not _confirmed(candidate, expected, now.timestamp(), *screen_limits(), strategy=strategy)
            or now.timestamp() - candidate["checked"] >= SCAN_INTERVAL):
        row.update(detail="Waiting for a current, screened DR1 confirmation.")
        return None
    if price <= decimal(signal["stop"]) or price >= decimal(signal["target"]):
        row.update(detail="Current price is outside the protective stop and target.")
        return None
    if signal["entry_type"] == "pullback" and price < decimal(signal["entry_floor"]):
        row.update(detail="Current price is below the pullback entry range.")
        return None
    if signal["entry_type"] == "breakout" and price >= decimal(signal["entry"]):
        row.update(detail="A resting buy stop must be above the current price.")
        return None
    return gap


def _unreported_buys(acknowledged, snapshot):
    """Reserve the part of each acknowledged entry missing from orders and positions."""
    open_ids = {o.get("client_order_id") for o in snapshot["orders"]}
    held = {p["symbol"]: decimal(p["qty"]) for p in snapshot["positions"]}
    missing = []
    for client_id, order in acknowledged.items():
        if client_id not in open_ids:
            shares = max(0, held.get(order["symbol"], 0))
            if shares < decimal(order["qty"]):
                missing.append(dict(order, filled_qty=str(shares)))
    return missing


class PaperExecutor:
    """One account worker. Alpaca stores each order under an account/symbol/setup ID."""

    def __init__(self, max_new_orders=None):
        self._records = {}
        self._account_id = None
        self._lock = threading.Lock()
        self._orders_left = max_new_orders

    @property
    def decisions(self):
        return [dict(row) for row in sorted(self._records.values(),
                                           key=lambda row: (-row["updated"], row["symbol"]))]

    def has_entry(self, symbol, stamp):
        row = self._records.get(identifier(self._account_id, symbol, stamp), {})
        return bool(row.get("broker_id") and row["state"] not in ("unknown", "rejected", "canceled", "expired"))

    def entry_state(self, symbol, stamp):
        return self._records.get(identifier(self._account_id, symbol, stamp), {}).get("state")

    def _record(self, client_id, symbol, state, detail, broker_id=None):
        self._records[client_id] = dict(client_id=client_id, symbol=symbol, state=state,
                                        detail=detail, updated=int(time.time()), broker_id=broker_id)

    def _record_order(self, order, client_id, symbol):
        _identity(order, client_id, symbol)
        self._record(client_id, symbol, order["status"], f"Alpaca: {order['status']}", order["id"])

    def _reconcile(self, keys, snapshot):
        orders = {o["client_order_id"]: o for o in snapshot["orders"] if alpaca.is_dr1_entry(o)}
        unresolved = False
        for client_id, row in list(self._records.items()):
            if client_id in orders or row["state"] in ("blocked", "deferred", "skipped", *TERMINAL):
                continue
            order = broker.by_client_id(keys, client_id)
            if order is None:
                self._record(client_id, row["symbol"], "unknown", "Submission outcome unknown at Alpaca.")
                unresolved = True
                continue
            _identity(order, client_id, row["symbol"])
            orders[client_id] = order
        for client_id, order in orders.items():
            self._record_order(order, client_id, order["symbol"].replace(".", "-"))
        if unresolved:
            return None
        return orders

    def _reserve(self, keys, order, snapshot, acknowledged):
        """A just-filled buy can precede its position in the account snapshot."""
        if order["status"] in TERMINAL:
            if decimal(order.get("filled_qty", 0)) <= 0:
                return
            if order["symbol"].replace(".", "-") in occupied_symbols(snapshot["positions"], snapshot["orders"]):
                return
            # A long-closed bracket must release its slot. Read its exit legs
            # when the parent has a fill but the snapshot shows no exposure.
            order_id = str(UUID(order["id"]))
            full = broker._request("/v2/orders/" + order_id + "?nested=true", keys)
            _identity(full, order["client_order_id"], order["symbol"])
            if full["id"] != order["id"]:
                raise alpaca.AlpacaError("Broker order identity could not be verified.")
            legs = full.get("legs") or []
            closed = sum(decimal(leg.get("filled_qty", 0)) for leg in legs
                         if leg.get("side") == "sell" and leg.get("symbol", order["symbol"]) == order["symbol"])
            if closed >= decimal(order["filled_qty"]):
                return
            order = dict(order, qty=order["filled_qty"])
        acknowledged[order["client_order_id"]] = order

    def execute(self, candidates, *, allow_entries=True, watchlist=()):
        with self._lock:
            return self._execute(candidates, allow_entries, watchlist)

    def select(self, candidates, *, shadow=True, allow_entries=True):
        """Rank daily and weekly plans together. Shadow reservations are local to one pass."""
        with self._lock:
            keys = alpaca.credentials()
            symbols = sorted({c["symbol"] for c in candidates})
            with ThreadPoolExecutor(max_workers=4) as pool:
                quotes = dict(zip(symbols, pool.map(fetch_quote, symbols)))
            now, is_open = _clock(keys)
            sessions, quoting = _sessions(keys, now, is_open, dual=True)
            decisions, ranked = [], []
            for c in candidates:
                symbol, frame, bar = c["symbol"], c["frame"], c["bar"]
                row = dict(symbol=symbol, frame=frame, bar=bar, price=None, gap_pct=None,
                           state="deferred", detail="Waiting for the monitor to complete screening.",
                           **{k: str(c["evidence"][k]) for k in ("entry", "stop", "target")})
                decisions.append(row)
                price = _selector_price(symbol, quotes[symbol], now, is_open, quoting)
                # Don't miss a breach observed by the analyst just before
                # this poll, even if the quote has since fallen back.
                observed = _selector_price(symbol, c.get("quote"), now, is_open, quoting)
                if observed is not None and observed * 100 > decimal(row["entry"]) * 102:
                    price = observed
                gap = _assess(row, c, price, sessions, now)
                if gap is not None:
                    available = bar // DAY + 1 if frame == "daily" else monday(bar) + 5
                    ranked.append((gap, available, symbol, frame, c, row))
            if ranked and allow_entries:
                ranked.sort(key=lambda item: item[:4])
                for *_, row in ranked:
                    row["detail"] = "Account or broker checks incomplete. Selection paused."
                try:
                    self._choose(keys, ranked, shadow, decisions, quotes)
                except alpaca.AlpacaError:
                    # Retain already observed removals and accepted orders, but
                    # never forward broker error text or continue after uncertainty.
                    pass
            return decisions

    def _choose(self, keys, ranked, shadow, decisions, quotes):
        snapshot = alpaca.fetch_snapshot(keys)
        account = snapshot["account"]
        if self._account_id != account["id"]:
            self._records.clear()
            self._account_id = account["id"]
        known = self._reconcile(keys, snapshot)
        if known is None or not _active_account(account) or market_selection().version != STRATEGY:
            return
        acknowledged, pending = {}, []
        for gap, _, symbol, frame, candidate, row in ranked:
            # Keep old weekly IDs so switching modes cannot duplicate a weekly order.
            stamp = row["bar"] if frame == "weekly" else f"daily:{row['bar']}"
            cid = identifier(account["id"], symbol, stamp)
            prior = known.get(cid) or broker.by_client_id(keys, cid)
            if prior is not None:
                self._record_order(prior, cid, symbol)
                known[cid] = prior
            state = self._records.get(cid, {}).get("state")
            if prior is None and state == "filled":
                return
            if prior is not None or state in TERMINAL:
                row.update(state="skipped", detail="Already submitted to Alpaca for this setup.")
                continue
            pending.append((gap, cid, candidate, row))
        for prior in known.values():
            self._reserve(keys, prior, snapshot, acknowledged)

        chosen = set()
        for index, (gap, cid, candidate, row) in enumerate(pending):
            symbol = row["symbol"]
            if row["state"] == "removed":
                continue
            if symbol in chosen:
                row["detail"] = "A higher-ranked plan was chosen for this ticker."
                continue
            if self._orders_left is not None and self._orders_left <= (len(chosen) if shadow else 0):
                row["detail"] = "One-pass submission limit reached."
                continue
            missing = _unreported_buys(acknowledged, snapshot)
            occupied = occupied_symbols(snapshot["positions"], [*snapshot["orders"], *missing])
            if symbol in occupied:
                row.update(state="skipped", detail="Ticker already has a position or working order.")
                continue
            if len(occupied) >= MAX_POSITIONS:
                row["detail"] = "All five trade slots are occupied."
                continue
            info = broker.asset(keys, symbol.replace("-", "."))
            if (not info or info.get("status") != "active" or info.get("tradable") is not True
                    or info.get("class") != "us_equity"):
                row.update(state="skipped", detail="Asset is not an active tradable US equity.")
                continue
            if not shadow:
                quote = fetch_quote(symbol)
                snapshot = alpaca.fetch_snapshot(keys)
                account = snapshot["account"]
                if account["id"] != self._account_id or not _active_account(account):
                    return
                now, is_open = _clock(keys)
                sessions, quoting = _sessions(keys, now, is_open, dual=True)
                price = _selector_price(symbol, quote, now, is_open, quoting)
                if price is not None:
                    if quote["quote_time"] < quotes[symbol]["quote_time"]:
                        row["detail"] = "Price recheck returned an older quote."
                        continue
                    quotes[symbol] = quote
                    # The same observation applies to both watchlists.
                    for other in decisions:
                        if (other is not row and other["symbol"] == symbol and other["state"] != "removed"
                                and session_date(other["bar"]).isoformat() == sessions[other["frame"]]):
                            _check_cutoff(other, price)
                updated = _assess(row, candidate, price, sessions, now)
                if updated is None:
                    continue
                overtaken = any(
                    other["symbol"] == symbol and other["state"] == "deferred"
                    and abs(price - decimal(other["entry"])) / decimal(other["entry"]) < updated
                    for *_, other in pending[index + 1:])
                if overtaken or (updated > gap and index + 1 < len(pending) and updated >= pending[index + 1][0]):
                    for *_, deferred in pending[index:]:
                        if deferred["state"] == "deferred":
                            deferred["detail"] = "Entry prices moved. Waiting for a fresh ranking."
                    return
            missing = _unreported_buys(acknowledged, snapshot)
            if symbol in occupied_symbols(snapshot["positions"], [*snapshot["orders"], *missing]):
                row.update(state="skipped", detail="Ticker already has a position or working order.")
                continue
            payload, reason = order_payload(candidate["evidence"], symbol, cid, account,
                                            snapshot["positions"], snapshot["orders"], broker_entry=True,
                                            unreported=missing, daily=row["frame"] == "daily")
            if payload is None:
                row.update(state="skipped" if reason.startswith("Skipped") else "deferred", detail=reason)
                continue
            if shadow:
                acknowledged[cid] = dict(payload, filled_qty="0")
                row.update(state="selected", detail="Closest eligible entry for an available slot. Shadow only.")
                chosen.add(symbol)
                continue
            sent, pause = self._submit(keys, payload, cid, symbol, updated, snapshot, acknowledged)
            if pause:
                row["detail"] = "Paper submission paused pending broker reconciliation."
                return
            if sent:
                chosen.add(symbol)
                row.update(state="submitted", detail="Closest eligible entry for an available slot. Paper order submitted.")
            else:
                row.update(state="skipped", detail="Order rejected or already recorded at Alpaca.")

    def _execute(self, candidates, allow_entries, watchlist):
        keys = alpaca.credentials()
        snapshot = alpaca.fetch_snapshot(keys)
        account = snapshot["account"]
        if self._account_id != account["id"]:
            self._records.clear()
            self._account_id = account["id"]
        known = self._reconcile(keys, snapshot)
        if known is None:
            return "Submission outcome unknown. New entries paused pending broker reconciliation."
        if not allow_entries:
            return "New paper entries paused until market screening and the DR1 watchlist are available."
        if not _active_account(account):
            return "Paper account is not active for trading."
        if market_selection().version != STRATEGY:
            return "Paper execution requires DR1 rules mode."
        if not candidates:
            return "No confirmed setups to submit."
        now, is_open = _clock(keys)
        session, quote_session = _sessions(keys, now, is_open)
        cap, price = screen_limits()
        eligible = [c for c in candidates if _confirmed(c, session, now.timestamp(), cap, price)]
        acknowledged = {}
        pending = []
        for candidate in eligible:
            symbol, stamp = candidate["symbol"], candidate["bar"]
            client_id = identifier(account["id"], symbol, stamp)
            state = self.entry_state(symbol, stamp)
            if state in ("skipped", "rejected", "canceled", "expired", "replaced"):
                continue
            prior = known.get(client_id) or broker.by_client_id(keys, client_id)
            if prior is not None:
                self._record_order(prior, client_id, symbol)
                known[client_id] = prior
                continue
            if state == "filled":
                raise alpaca.AlpacaError("Cannot verify a previously filled DR1 entry.")
            pending.append(candidate)
        for prior in known.values():
            self._reserve(keys, prior, snapshot, acknowledged)
        missing = _unreported_buys(acknowledged, snapshot)
        occupied = occupied_symbols(snapshot["positions"], [*snapshot["orders"], *missing])
        ranked = []
        missing_quotes = []
        for candidate in pending:
            symbol = candidate["symbol"]
            client_id = identifier(account["id"], symbol, candidate["bar"])
            if self._orders_left == 0:
                self._record(client_id, symbol, "deferred", "One-pass submission limit reached.")
                continue
            if symbol in occupied or len(occupied) >= MAX_POSITIONS:
                self._record(client_id, symbol, "deferred", "Existing symbol exposure or all five slots are occupied.")
                continue
            gap = _distance(candidate, now, is_open, quote_session)
            if gap is None:
                missing_quotes.append(symbol)
                self._record(client_id, symbol, "blocked", "Current regular-session price unavailable.")
            else:
                ranked.append((gap, symbol, client_id, candidate))
        if missing_quotes:
            return "Cannot rank confirmed entries until prices are available for " + ", ".join(sorted(missing_quotes)) + "."
        submitted = 0
        for gap, symbol, client_id, candidate in sorted(ranked, key=lambda r: (r[0], r[1])):
            if self._orders_left == 0:
                self._record(client_id, symbol, "deferred", "One-pass submission limit reached.")
                continue
            missing = _unreported_buys(acknowledged, snapshot)
            occupied = occupied_symbols(snapshot["positions"], [*snapshot["orders"], *missing])
            if symbol in occupied or len(occupied) >= MAX_POSITIONS:
                self._record(client_id, symbol, "deferred", "Existing symbol exposure or all five slots are occupied.")
                continue
            info = broker.asset(keys, symbol.replace("-", "."))
            if (not info or info.get("status") != "active" or info.get("tradable") is not True
                    or info.get("class") != "us_equity"):
                self._record(client_id, symbol, "skipped", "Asset is not an active tradable US equity.")
                continue
            payload, detail = order_payload(candidate["evidence"], symbol, client_id, account, snapshot["positions"],
                                            snapshot["orders"], broker_entry=True, unreported=missing)
            if payload is None:
                state = "skipped" if detail.startswith("Skipped") else "blocked"
                self._record(client_id, symbol, state, detail)
                continue
            sent, pause = self._submit(keys, payload, client_id, symbol, gap, snapshot, acknowledged)
            if pause:
                return pause
            if not sent:
                continue
            submitted += 1
            snapshot = alpaca.fetch_snapshot(keys)
            account = snapshot["account"]
            if account["id"] != self._account_id:
                raise alpaca.AlpacaError("Paper account changed during order submission.")
            if not _active_account(account):
                return "Paper account is not active for trading."
        return f"Paper execution checked {len(eligible)} confirmed setups and submitted {submitted} new brackets."

    def _submit(self, keys, payload, client_id, symbol, gap, snapshot, acknowledged):
        self._record(client_id, symbol, "submitting", "Submission in progress.")
        if self._orders_left is not None:
            self._orders_left -= 1
        try:
            order = broker.submit(keys, payload)
            self._record_order(order, client_id, symbol)
        except alpaca.AlpacaError as exc:
            status = getattr(exc, "status", None)
            if status in (401, 429):
                self._record(client_id, symbol, "blocked", str(exc))
                return False, f"Paper submission paused. {exc}"
            if status == 422:
                # A duplicate client ID also returns 422. Recover its actual
                # order before treating a validation failure as a rejection.
                prior = broker.by_client_id(keys, client_id)
                if prior is not None:
                    self._record_order(prior, client_id, symbol)
                    self._reserve(keys, prior, snapshot, acknowledged)
                    return False, None
            if status in (400, 403, 422):
                self._record(client_id, symbol, "rejected", str(exc))
                return False, None
            self._record(client_id, symbol, "unknown", str(exc))
            return False, f"{symbol} submission outcome unknown. New entries paused pending Alpaca reconciliation."
        acknowledged[client_id] = dict(payload, id=order["id"], filled_qty="0")
        self._records[client_id]["detail"] = f"Alpaca: {order['status']}. Entry distance {100 * gap:.3f}%."
        return True, None
