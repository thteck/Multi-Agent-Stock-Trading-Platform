"""Render the selector's saved decisions without rerunning the ranking."""
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from html import escape
import json
import re
import time
from urllib.parse import urlencode

from alpaca_dashboard import slot_counts
from dr1 import REWARD_R, STRATEGY as DAILY_STRATEGY, profit_target
from journal_view import share_count
from market_scan import SCAN_INTERVAL
from monitor import valid_symbol
from risk_agent import FIXED_RISK, RISK_FRACTION, STARTING_CASH, fixed_risk_quantity
from selector_summary import fallback, setup_description
from signal_chart import session_date, signal_detail
from weekly import STRATEGY as WEEKLY_STRATEGY


SNAPSHOT_GRACE = 180


def _url(frame, symbol=None):
    args = {"frame": frame}
    if symbol:
        args["signal"] = symbol
    return "/?" + escape(urlencode(args))


def _trace(snapshot):
    trace_id = snapshot.get("langfuse_trace_id")
    if not trace_id or not re.fullmatch("[a-f0-9]{32}", trace_id):
        return ""
    host = snapshot.get("langfuse_host")
    if host not in ("cloud.langfuse.com", "jp.cloud.langfuse.com",
                    "us.cloud.langfuse.com", "hipaa.cloud.langfuse.com"):
        return f" · Langfuse trace ID {trace_id}"
    return (f' · <a href="https://{host}/trace/{trace_id}" target="_blank" rel="noopener noreferrer">'
            'View selector trace on Langfuse</a>')


def _capacity_text(capacity):
    if not isinstance(capacity, dict):
        return ""
    held, reserved, free = (capacity.get(k) for k in ("held_count", "reserved_count", "free_slots"))
    if not all(type(n) is int and n >= 0 for n in (held, reserved, free)):
        return ""
    return slot_counts(held, reserved, capacity.get("reserved_symbols")) + f" · {free} free"


def snapshot_note(snapshot):
    updated = snapshot["updated"]
    stamp = datetime.fromtimestamp(updated, timezone.utc).strftime("%d %b %Y %H:%M:%S UTC")
    warning = ("" if 0 <= time.time() - updated <= SNAPSHOT_GRACE else
               '<strong class="negative">Stale snapshot · Check the selector before relying on these decisions.</strong> ')
    mode = ('<strong>Paper mode</strong> · Only the trade selector can submit daily or weekly plans to Alpaca paper.'
            if snapshot["mode"] == "paper" else
            '<strong>Shadow mode</strong> · New paper orders are disabled. Existing orders and positions remain at Alpaca.')
    counts = _capacity_text(snapshot.get("capacity"))
    portfolio = f'<br><strong>Portfolio</strong> · {counts}' if counts else ""
    return (f'<div class="selector-status" role="status">{mode}{portfolio}<br>{warning}'
            f'Local scan updated {stamp} · {escape(snapshot["status"])}{_trace(snapshot)}</div>')


def _state(plan):
    if plan["state"] == "verifying":
        return "Awaiting screening"
    return "Would select" if plan["state"] == "selected" else escape(plan["state"].capitalize())


def _amount(value):
    return "Unavailable" if value is None else "$" + escape(str(value))


def _priority(plan):
    gap = plan.get("gap_pct")
    try:
        gap = Decimal(str(gap)) if gap is not None else Decimal("Infinity")
    except ArithmeticError:
        gap = Decimal("Infinity")
    return (plan["state"] == "verifying", plan["state"] not in ("selected", "submitted"),
            gap if gap.is_finite() else Decimal("Infinity"),
            plan["bar"], plan["symbol"], plan["frame"])


def decision_key(plan):
    # Quote refreshes leave the summary valid. A change to the setup or decision invalidates it.
    fields = [plan.get(k) for k in ("symbol", "frame", "bar", "state", "detail")]
    fields.append(setup_description(plan))
    return sha256(json.dumps(fields).encode()).hexdigest()


def _detail(plan, plans):
    from dashboard import quote_panel
    symbol = plan["symbol"]
    try:
        chart = signal_detail(symbol, plan["bar"], plan["evidence"], plan=True)
    except (KeyError, TypeError, ValueError, IndexError, ArithmeticError):
        chart = '<section><p>Candle snapshot unavailable for this plan.</p></section>'
    chart_links = ''.join(f' &middot; <a href="{_url(p["frame"], symbol)}">Show {escape(p["frame"])} chart</a>'
                          for p in plans if p is not plan)
    return f'''<div class="signal-chart">{quote_panel([symbol])}
        <p>{escape(plan["frame"].title())} analyst &middot; Saved setup at confirmation.
        <a href="/orders#orders">View actual Alpaca orders</a>{chart_links}</p>{chart}</div>'''


def _risk_panel(plan, *, show_capacity=True):
    """Distinguish the model size from the selector's saved whole-share decision."""
    submitted = plan.get("submitted_risk")
    current = plan.get("risk") or {}
    risk = submitted or current
    sent = bool(submitted) or plan.get("state") == "submitted"
    try:
        # The original order size survives later checks. Its slot counts do not.
        counts = _capacity_text(current) if show_capacity else ""
        capacity = f"<p><strong>Portfolio slots at this check</strong><br>{counts}</p>" if counts else ""
        entry, stop, target = (Decimal(str(plan[k])) for k in ("entry", "stop", "target"))
        if not all(p.is_finite() for p in (entry, stop, target)) or target != profit_target(entry, stop):
            return ""
        budget = Decimal(risk.get("risk_budget", FIXED_RISK))
        model = (Decimal(risk["model_qty"]) if "model_qty" in risk
                 else fixed_risk_quantity(entry, stop, risk=budget))
        if not model.is_finite() or model <= 0:
            return ""
        order = "<p>No paper size approved for this setup.</p>"
        if risk.get("code") == "slots_reserved":
            order = ("<p>Orders can reserve slots before they fill. "
                     "The selector checks for a free slot on each pass.</p>")
        elif risk.get("code") in ("insufficient_funds", "risk_limit", "uncapped_buy"):
            order = f'<p>{escape(risk["reason"])}</p>'
        qty = risk.get("qty")
        if qty and "model_qty" not in risk and not sent:
            # A pre-upgrade proposal could still reflect the previous value cap.
            order = "<p>Waiting for a fresh risk assessment.</p>"
        elif type(qty) is int and qty > 0:
            label = "Submitted paper order" if sent else "Proposed paper order"
            note = ("Shares are rounded down at the planned entry." if "model_qty" in risk
                    else "This order used the earlier sizing rules.")
            cost, loss = Decimal(risk["notional"]), Decimal(risk["stop_risk"])
            gain = Decimal(risk.get("target_gain", qty * (target - entry)))
            order = f'''<h3>{label}</h3><dl>
                <div><dt>Whole shares</dt><dd>{qty:,}</dd></div>
                <div><dt>Purchase value</dt><dd>${cost:,.2f}</dd></div>
                <div><dt>At stop (−1R)</dt><dd class="negative">−${loss:,.2f}</dd></div>
                <div><dt>At target (+{REWARD_R}R)</dt><dd class="positive">+${gain:,.2f}</dd></div>
                </dl><p>{note} Actual fills may differ.</p>'''
    except (ArithmeticError, AttributeError, KeyError, TypeError, ValueError):
        return ""
    return f'''<section class="selector-risk"><h2>Risk Agent</h2>
        {capacity}
        <p>{RISK_FRACTION:.0%} of ${STARTING_CASH:,.0f} starting capital</p>
        <dl><div><dt>Risk budget (1R)</dt><dd>${budget:,.2f}</dd></div>
        <div><dt>Risk per share</dt><dd>${entry - stop:,.2f}</dd></div>
        <div><dt>Model shares</dt><dd>{share_count(model)}</dd></div></dl>
        {order}</section>'''


def _history(snapshot, frame):
    removed = [p for p in snapshot["removed"] if frame in ("all", p["frame"])]
    items = []
    for p in removed:
        stamp = datetime.fromtimestamp(p["removed_at"], timezone.utc).strftime("%d %b %Y %H:%M UTC")
        reference = f' · Trace reference {escape(p["plan_id"])}' if p.get("plan_id") else ""
        items.append(f'<li><strong>{escape(p["symbol"])} · {escape(p["frame"].title())}</strong> · '
                     f'{session_date(p["bar"])} candle · Entry {_amount(p["entry"])} · '
                     f'Quote {_amount(p.get("price"))} · {escape(p["detail"])}'
                     f'<br><small>Removed {stamp}{reference}</small></li>')
    return (f'<section><details><summary>Recent removals ({len(removed)})</summary>'
            f'<ul class="selector-removals">{"".join(items)}</ul></details></section>' if items else '')


def _confirmed(plan, now, *, screened):
    """A current analyst confirmation can remain active while an order is deferred."""
    try:
        frame, bar, symbol = plan["frame"], plan["bar"], plan["symbol"]
        strategy = {"daily": DAILY_STRATEGY, "weekly": WEEKLY_STRATEGY}[frame]
        evidence = plan["evidence"]
        candles = evidence["candles"]
        states = ("selected", "submitted", "deferred", "skipped") if screened else ("verifying",)
        return (valid_symbol(symbol) and plan["state"] in states
                and 0 < bar <= plan["checked"] <= now and now - plan["checked"] <= SCAN_INTERVAL + SNAPSHOT_GRACE
                and plan.get("strategy", strategy) == evidence["strategy"] == strategy
                and evidence.get("symbol", symbol) == symbol
                and evidence["time"] == bar == candles[-1][0]
                and any(c[0] == evidence["lp_time"] for c in candles)
                and all(plan[k] == evidence[k] for k in ("entry", "stop", "target"))
                and any(e["kind"] == "setup" and e["signal_time"] == bar and not e.get("blocked")
                        for e in evidence["events"]))
    except (KeyError, TypeError, IndexError):
        return False


def watchlist_views(snapshot, memberships):
    """Keep only shared members with a verified local setup on the same timeframe."""
    frames = {"daily": {}, "weekly": {}}
    all_symbols = {}
    if snapshot:
        now = time.time()
        retired = {(p["frame"], p["symbol"], p["bar"]) for p in snapshot.get("removed", [])}
        for source in ("plans", "verified"):
            for plan in snapshot.get(source, []):
                if not _confirmed(plan, now, screened=source == "plans"):
                    continue
                frame, symbol = plan["frame"], plan["symbol"]
                if symbol not in memberships.get(frame, ()) or (frame, symbol, plan["bar"]) in retired:
                    continue
                if symbol in frames[frame]:
                    continue
                frames[frame][symbol] = plan
                if symbol not in all_symbols or _priority(plan) < _priority(all_symbols[symbol]):
                    all_symbols[symbol] = plan
    return {"all": all_symbols, **frames}


def selector_page(snapshot, selected, frame, memberships, warning=""):
    lists = watchlist_views(snapshot, memberships)
    visible = lists[frame]
    symbols = sorted(visible, key=lambda symbol: _priority(visible[symbol]))
    requested = selected
    if selected not in visible:
        selected = symbols[0] if symbols else None
    tabs = []
    for name, members in lists.items():
        active = ' aria-current="page"' if frame == name else ""
        url = _url(name, selected if selected in members else None)
        tabs.append(f'<a href="{url}"{active}>{name.title()} <span>{len(members)}</span></a>')
    rows = []
    for symbol in symbols:
        plan = visible[symbol]
        label = frame.title()
        if frame == "all":
            timeframes = [name for name in ("daily", "weekly") if symbol in lists[name]]
            label = "Both" if len(timeframes) == 2 else timeframes[0].title()
        status = f" · {_state(plan)}"
        active = ' aria-current="true"' if selected == symbol else ''
        rows.append(f'<a class="signal-row" data-symbol="{escape(symbol)}" '
                    f'href="{_url(frame, symbol)}"{active}><strong>{escape(symbol)}</strong>'
                    f'<small>{label}{status}</small></a>')
    detail = ('<section><h2>No active plans in this watchlist</h2>'
              '<p>New setups can appear after a daily or weekly candle closes.</p></section>')
    if not memberships or (frame != "all" and frame not in memberships):
        detail = '<section><h2>Awaiting first sync to Alpaca</h2></section>'
    elif not visible and (any(memberships.values()) if frame == "all" else memberships[frame]):
        detail = ('<section><h2>Awaiting local verification</h2>'
                  '<p>Only setups confirmed by the latest local scan appear here. '
                  'This page checks for updates every minute.</p></section>')
    if selected:
        plan = visible[selected]
        local = [lists[name][selected] for name in ("daily", "weekly") if selected in lists[name]]
        detail = _detail(plan, local)
        risk = "" if plan["state"] == "verifying" else _risk_panel(plan, show_capacity=not snapshot.get("capacity"))
        detail += ('<div class="selector-stack"><section class="selector-panel"><h2>Setup summary</h2>'
                   f'<p data-selector-summary="{decision_key(plan)}" aria-live="polite">'
                   f'{escape(fallback(plan))}</p></section>{risk}</div>')
        if requested and requested != selected:
            detail = f'<p role="status">No active setup for that ticker in this list. Showing {escape(selected)}.</p>' + detail
    source = '<a href="/?frame=cloud">Alpaca paper watchlists</a>'
    if warning:
        source = f'<strong role="status">{escape(warning)} Showing local scan results.</strong> · {source}'
    version = [snapshot["updated"] if snapshot else None, warning, sorted(memberships),
               list(lists["daily"]), list(lists["weekly"])]
    revision = sha256(json.dumps(version).encode()).hexdigest()
    return f'''{snapshot_note(snapshot) if snapshot else ""}
        <div class="market-toolbar"><p>{source} · <a href="/?frame=legacy">Read-only Alpaca DR1 list</a>
        · <a href="/history#risk-capacity">Account trade capacity</a></p>
        <a href="/review-demo">Explore the strategy review with fictional prices</a></div>
        <div class="signal-workspace"><section class="signal-list"><h2>Watchlists</h2>
        <nav class="watchlist-tabs" aria-label="Analyst watchlists">{''.join(tabs)}</nav>
        <div class="signal-scroll" tabindex="0" aria-label="{frame.title()} watchlist">
        {''.join(rows) or '<p>No tickers to display.</p>'}</div></section>
        <div><div id="signal-status" role="status"></div>
        <div id="setup" data-snapshot="{revision}">{detail}</div></div></div>
        {_history(snapshot, frame) if snapshot else ""}'''
