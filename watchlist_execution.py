"""Submit confirmed DR1 entries to Alpaca paper and reconcile broker-owned brackets."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID
from datetime import datetime, timedelta, timezone

import alpaca
import alpaca_execution as broker
from execution import TERMINAL, decimal, identifier, order_plan
from langfuse_trace import call_tool, observe, with_context
from market_scan import SCAN_INTERVAL, screen_limits
from monitor import fetch_quote
from risk_agent import RiskAgent, held_symbols, order_symbols
from signal_selection import RULES, market_selection, session_date
from weekly import DAY, STRATEGY, monday


def _read_quote(symbol):
    with observe("fetch_quote") as fields:
        quote = fetch_quote(symbol)
        if quote is None:
            fields.update(failed=True, outcome="unavailable")
        return quote


@observe("read_broker_clock")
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


@observe("read_trading_calendar")
def _sessions(keys, now, is_open):
    # The weekly scanner releases Friday's candle on Saturday UTC. Use the
    # exchange calendar for the actual final session, including holiday weeks.
    start = datetime.fromtimestamp((monday(now.timestamp() + 2 * DAY) - 7) * DAY, timezone.utc).date()
    end = start + timedelta(days=4)
    today = now.date().isoformat()
    days = broker.calendar(keys, start.isoformat(), today)
    confirmation = max((d["date"] for d in days if start.isoformat() <= d["date"] <= end.isoformat()), default=None)
    quote_session = max((d["date"] for d in days if d["date"] < today or
                         (d["date"] == today and (is_open or now.strftime("%H:%M") >= d["close"]))), default=None)
    utc_day = now.astimezone(timezone.utc).date().isoformat()
    daily = max((d["date"] for d in days if d["date"] < utc_day), default=None)
    quoting = next((day for day in days if day["date"] == quote_session), None)
    return {"daily": daily, "weekly": confirmation}, quoting


def confirmation_sessions():
    """Read only the paper clock and calendar used for DR1 confirmation dates."""
    keys = alpaca.credentials()
    now, is_open = _clock(keys)
    return _sessions(keys, now, is_open)[0]


def _active_account(account):
    return (account.get("status") == "ACTIVE" and account.get("currency") == "USD"
            and all(account.get(k) is False for k in ("trading_blocked", "account_blocked")))


def _identity(order, client_id, symbol):
    if (not isinstance(order, dict) or not order.get("id") or not order.get("status")
            or not alpaca.is_dr1_entry(order) or order["client_order_id"] != client_id
            or order.get("symbol") != symbol.replace("-", ".")):
        raise alpaca.AlpacaError("Broker order identity could not be verified.")
    return order


def _setup_id(account_id, frame, symbol, bar):
    # Preserve the original weekly IDs across upgrades.
    return identifier(account_id, symbol, bar if frame == "weekly" else f"daily:{bar}")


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


def _rank(row, gap):
    """Timeframes become available on different UTC days in holiday weeks."""
    frame, bar = row["frame"], row["bar"]
    available = bar // DAY + 1 if frame == "daily" else monday(bar) + 5
    return gap, available, row["symbol"], frame


@observe("assess_plan")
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
        self._unsettled = set()
        self._account_id = None
        self._lock = threading.Lock()
        self._orders_left = max_new_orders
        self.capacity = None

    @property
    def decisions(self):
        return [dict(row) for row in sorted(self._records.values(),
                                           key=lambda row: (-row["updated"], row["symbol"]))]

    def _record(self, client_id, symbol, state, detail, broker_id=None):
        self._records[client_id] = dict(client_id=client_id, symbol=symbol, state=state,
                                        detail=detail, updated=int(time.time()), broker_id=broker_id)

    def _record_order(self, order, client_id, symbol):
        _identity(order, client_id, symbol)
        self._record(client_id, symbol, order["status"], f"Alpaca: {order['status']}", order["id"])
        if order["status"] in TERMINAL:
            # A canceled parent may still have fills. Recheck even after its
            # original plan retires, until _reserve can account for them.
            self._unsettled.add(client_id)

    @observe("reconcile_orders")
    def _reconcile(self, keys, snapshot):
        orders = {o["client_order_id"]: o for o in snapshot["orders"] if alpaca.is_dr1_entry(o)}
        unresolved = False
        for client_id, row in list(self._records.items()):
            if client_id in orders or row["state"] in ("blocked", "deferred", "skipped"):
                continue
            if row["state"] in TERMINAL and client_id not in self._unsettled:
                continue
            order = call_tool("lookup_order", broker.by_client_id, keys, client_id)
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
            filled = decimal(order.get("filled_qty"))
            if filled < 0 or (order["status"] == "filled" and not filled):
                raise alpaca.AlpacaError("Broker fill quantity could not be verified.")
            symbol = order["symbol"].replace(".", "-")
            if not filled or symbol in held_symbols(snapshot["positions"]):
                self._unsettled.discard(order["client_order_id"])
                return
            if symbol in order_symbols(snapshot["orders"]):
                return
            # A long-closed bracket must release its slot. Read its exit legs
            # when the parent has a fill but the snapshot shows no exposure.
            order_id = str(UUID(order["id"]))
            full = call_tool("read_bracket_legs", broker._request, "/v2/orders/" + order_id + "?nested=true", keys)
            _identity(full, order["client_order_id"], order["symbol"])
            if full["id"] != order["id"]:
                raise alpaca.AlpacaError("Broker order identity could not be verified.")
            legs = full.get("legs") or []
            closed = sum(decimal(leg.get("filled_qty", 0)) for leg in legs
                         if leg.get("side") == "sell" and leg.get("symbol", order["symbol"]) == order["symbol"])
            if closed >= filled:
                self._unsettled.discard(order["client_order_id"])
                return
            order = dict(order, qty=order["filled_qty"])
        acknowledged[order["client_order_id"]] = order

    def _cancel_retired(self, keys, snapshot, retired):
        """Only target the untouched buy parent for an explicitly retired confirmation."""
        held = held_symbols(snapshot["positions"])
        retired_ids = {_setup_id(self._account_id, frame, symbol, bar): symbol
                       for frame, symbol, bar in retired if frame in ("daily", "weekly")}

        def unfilled(order):
            return (order.get("status") in ("new", "accepted") and order.get("time_in_force") == "gtc"
                    and order.get("position_intent") == "buy_to_open"
                    and decimal(order.get("filled_qty")) == 0)

        for order in snapshot["orders"]:
            if not alpaca.is_dr1_entry(order):
                continue
            cid = order["client_order_id"]
            symbol = retired_ids.get(cid)
            if not symbol or symbol in held or not unfilled(order):
                continue
            _identity(order, cid, symbol)
            latest = call_tool("lookup_order", broker.by_client_id, keys, cid)
            _identity(latest, cid, symbol)
            if latest["id"] != order["id"] or not unfilled(latest):
                continue
            # A cancel request is not confirmation. Keep the original reservation
            # through this pass and reconcile by client ID on the next one.
            call_tool("cancel_retired_paper_entry", broker.cancel, keys, order["id"])

    def select(self, candidates, *, shadow=True, allow_entries=True, cancel_retired=()):
        """Rank daily and weekly plans together. Shadow reservations are local to one pass."""
        if type(shadow) is not bool or type(allow_entries) is not bool:
            raise ValueError("Selector mode and entry permission must be explicit booleans.")
        with self._lock:
            self.capacity = None
            if not candidates and (shadow or not allow_entries):
                return []
            keys = alpaca.credentials()
            symbols = sorted({c["symbol"] for c in candidates})
            quotes = {}
            if symbols:
                with ThreadPoolExecutor(max_workers=4) as pool:
                    quotes = dict(zip(symbols, pool.map(with_context(_read_quote), symbols)))
                now, is_open = _clock(keys)
                sessions, quoting = _sessions(keys, now, is_open)
            decisions, ranked = [], []
            for c in candidates:
                symbol, frame, bar = c["symbol"], c["frame"], c["bar"]
                row = dict(symbol=symbol, frame=frame, bar=bar, price=None, gap_pct=None, risk=None,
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
                    ranked.append((*_rank(row, gap), c, row))
            # During the initial scan, show broker exposure without placing or
            # canceling anything. Ranking still requires a completed screen.
            if not shadow and not allow_entries:
                try:
                    self._update_capacity(call_tool("read_account_snapshot", alpaca.fetch_snapshot, keys), {})
                except alpaca.AlpacaError:
                    self.capacity = None
            # Reconcile the paper account each completed pass, even between setups.
            if allow_entries and (ranked or not shadow):
                with observe("rank_candidates"):
                    ranked.sort(key=lambda item: item[:4])
                for *_, row in ranked:
                    row["detail"] = "Account or broker checks incomplete. Selection paused."
                try:
                    with observe("Choose entries", "chain"):
                        self._choose(keys, ranked, shadow, decisions, quotes, cancel_retired)
                except alpaca.AlpacaError:
                    # Retain already observed removals and accepted orders, but
                    # never forward broker error text or continue after uncertainty.
                    self.capacity = None
            return decisions

    def _update_capacity(self, snapshot, acknowledged):
        missing = _unreported_buys(acknowledged, snapshot)
        self.capacity = RiskAgent(snapshot["account"], snapshot["positions"], snapshot["orders"],
                                  unreported=missing).slot_summary()

    def _choose(self, keys, ranked, shadow, decisions, quotes, cancel_retired):
        snapshot = call_tool("read_account_snapshot", alpaca.fetch_snapshot, keys)
        account = snapshot["account"]
        if self._account_id != account["id"]:
            self._records.clear()
            self._unsettled.clear()
            self._account_id = account["id"]
        known = self._reconcile(keys, snapshot)
        if known is None or not _active_account(account) or market_selection().version != STRATEGY:
            return
        if not shadow and cancel_retired:
            self._cancel_retired(keys, snapshot, cancel_retired)
        acknowledged, pending = {}, []
        for gap, _, symbol, frame, candidate, row in ranked:
            cid = _setup_id(account["id"], frame, symbol, row["bar"])
            prior = known.get(cid) or call_tool("lookup_order", broker.by_client_id, keys, cid)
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
        self._update_capacity(snapshot, acknowledged)

        chosen = set()
        for index, (gap, cid, candidate, row) in enumerate(pending):
            with observe("Evaluate candidate", "chain", plan_id=candidate.get("plan_id")):
                symbol = row["symbol"]
                if row["state"] == "removed":
                    continue
                orders_left = self._orders_left
                if shadow and orders_left is not None:
                    orders_left -= len(chosen)
                missing = _unreported_buys(acknowledged, snapshot)
                with observe("Risk Agent", "agent") as fields:
                    risk = RiskAgent(account, snapshot["positions"], snapshot["orders"],
                                     unreported=missing, orders_left=orders_left)
                    if symbol in chosen or symbol in risk.occupied or not risk.trade_capacity():
                        assessment = risk.size_position(symbol, row["entry"], row["stop"])
                        fields["outcome"] = assessment["code"]
                        row.update(risk=assessment, detail=assessment["reason"])
                        if symbol in chosen:
                            row["detail"] = "A higher-ranked plan was chosen for this ticker."
                        elif assessment["code"] == "duplicate_symbol":
                            row["state"] = "skipped"
                        continue
                info = call_tool("read_asset", broker.asset, keys, symbol.replace("-", "."))
                if (not info or info.get("status") != "active" or info.get("tradable") is not True
                        or info.get("class") != "us_equity"):
                    row.update(state="skipped", detail="Asset is not an active tradable US equity.")
                    continue
                if not shadow:
                    quote = _read_quote(symbol)
                    snapshot = call_tool("read_account_snapshot", alpaca.fetch_snapshot, keys)
                    account = snapshot["account"]
                    if account["id"] != self._account_id or not _active_account(account):
                        self.capacity = None
                        return
                    self._update_capacity(snapshot, acknowledged)
                    now, is_open = _clock(keys)
                    sessions, quoting = _sessions(keys, now, is_open)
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
                    overtaken = False
                    for other_gap, _, _, other in pending[index + 1:]:
                        if other["state"] != "deferred" or other["symbol"] in chosen:
                            continue
                        if other["symbol"] == symbol:
                            entry = decimal(other["entry"])
                            other_gap = abs(price - entry) / entry
                        if _rank(other, other_gap) < _rank(row, updated):
                            overtaken = True
                            break
                    if overtaken:
                        for *_, deferred in pending[index:]:
                            if deferred["state"] == "deferred":
                                deferred["detail"] = "Entry prices moved. Waiting for a fresh ranking."
                        return
                missing = _unreported_buys(acknowledged, snapshot)
                payload, reason, assessment = order_plan(candidate["evidence"], symbol, cid, account,
                                                          snapshot["positions"], snapshot["orders"], broker_entry=True,
                                                          unreported=missing, daily=row["frame"] == "daily",
                                                          orders_left=orders_left)
                row["risk"] = assessment
                if payload is None:
                    skipped = reason.startswith("Skipped") or (assessment and assessment["code"] == "duplicate_symbol")
                    row.update(state="skipped" if skipped else "deferred", detail=reason)
                    continue
                if shadow:
                    acknowledged[cid] = dict(payload, filled_qty="0")
                    row.update(state="selected", detail="Closest eligible entry for an available slot. Shadow only.")
                    chosen.add(symbol)
                    continue
                sent, pause = self._submit(keys, payload, cid, symbol, updated, snapshot, acknowledged)
                if pause:
                    self.capacity = None
                    row["detail"] = "Paper submission paused pending broker reconciliation."
                    return
                self._update_capacity(snapshot, acknowledged)
                if sent:
                    chosen.add(symbol)
                    row.update(state="submitted", detail="Closest eligible entry for an available slot. Paper order submitted.")
                else:
                    row.update(state="skipped", detail="Order rejected or already recorded at Alpaca.")

    def _submit(self, keys, payload, client_id, symbol, gap, snapshot, acknowledged):
        self._record(client_id, symbol, "submitting", "Submission in progress.")
        if self._orders_left is not None:
            self._orders_left -= 1
        try:
            order = call_tool("submit_paper_order", broker.submit, keys, payload)
            self._record_order(order, client_id, symbol)
        except alpaca.AlpacaError as exc:
            status = getattr(exc, "status", None)
            if status in (401, 429):
                self._record(client_id, symbol, "blocked", str(exc))
                return False, f"Paper submission paused. {exc}"
            if status == 422:
                # A duplicate client ID also returns 422. Recover its actual
                # order before treating a validation failure as a rejection.
                prior = call_tool("lookup_order", broker.by_client_id, keys, client_id)
                if prior is not None:
                    self._record_order(prior, client_id, symbol)
                    self._reserve(keys, prior, snapshot, acknowledged)
                    return False, None
            if status in (400, 403, 422):
                self._record(client_id, symbol, "rejected", str(exc))
                return False, None
            self._record(client_id, symbol, "unknown", str(exc))
            return False, f"{symbol} submission outcome unknown. New entries paused pending Alpaca reconciliation."
        # A successful HTTP response can already describe a failed entry. Only a
        # definite zero-fill outcome lets the next ranked plan use the slot.
        if order["status"] in ("rejected", "expired", "canceled") and decimal(order.get("filled_qty")) == 0:
            self._unsettled.discard(client_id)
            return False, None
        acknowledged[client_id] = dict(payload, id=order["id"], filled_qty="0")
        self._records[client_id]["detail"] = f"Alpaca: {order['status']}. Entry distance {100 * gap:.3f}%."
        return True, None
