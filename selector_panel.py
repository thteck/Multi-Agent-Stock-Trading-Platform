"""Render the selector's saved decisions without rerunning the ranking."""
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
from html import escape
import json
import re
import time
from urllib.parse import urlencode

from selector_summary import fallback, setup_description
from signal_chart import session_date, signal_detail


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


def snapshot_note(snapshot):
    updated = snapshot["updated"]
    stamp = datetime.fromtimestamp(updated, timezone.utc).strftime("%d %b %Y %H:%M:%S UTC")
    warning = ("" if 0 <= time.time() - updated <= 180 else
               '<strong class="negative">Stale snapshot · Check the selector before relying on these decisions.</strong> ')
    mode = ('<strong>Paper mode</strong> · Only the trade selector can submit daily or weekly plans to Alpaca paper.'
            if snapshot["mode"] == "paper" else
            '<strong>Shadow mode</strong> · New paper orders are disabled. Existing orders and positions remain at Alpaca.')
    return (f'<div class="selector-status" role="status">{mode}<br>{warning}'
            f'Local scan updated {stamp} · {escape(snapshot["status"])}{_trace(snapshot)}</div>')


def _state(plan):
    return "Would select" if plan["state"] == "selected" else escape(plan["state"].capitalize())


def _amount(value):
    return "Unavailable" if value is None else "$" + escape(str(value))


def _priority(plan):
    gap = plan.get("gap_pct")
    return (plan["state"] not in ("selected", "submitted"),
            Decimal(str(gap)) if gap is not None else Decimal("Infinity"),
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


def watchlist_views(snapshot, memberships):
    # Alpaca supplies membership. A local scan supplies optional evidence for
    # the same symbol and timeframe, even when only one machine has scanned it.
    frames = {name: dict.fromkeys(sorted(memberships.get(name, ()))) for name in ("daily", "weekly")}
    all_symbols = dict.fromkeys(sorted(frames["daily"].keys() | frames["weekly"].keys()))
    for plan in sorted(snapshot["plans"] if snapshot else [], key=_priority):
        symbol = plan["symbol"]
        members = frames[plan["frame"]]
        if symbol in members:
            members[symbol] = plan
            if all_symbols[symbol] is None:
                all_symbols[symbol] = plan
    return {"all": all_symbols, **frames}


def member_setup(lists, frame, symbol):
    plan = lists[frame][symbol]
    if plan is not None:
        return plan
    if frame == "all":
        frame = " and ".join(name for name in ("daily", "weekly") if symbol in lists[name])
    return dict(symbol=symbol, frame=frame)


def selector_page(snapshot, selected, frame, memberships, warning=""):
    lists = watchlist_views(snapshot, memberships)
    visible = lists[frame]
    ranked = sorted((plan for plan in visible.values() if plan), key=_priority)
    symbols = [plan["symbol"] for plan in ranked] + [s for s, plan in visible.items() if plan is None]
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
        status = f" · {_state(plan)}" if plan else ""
        active = ' aria-current="true"' if selected == symbol else ''
        rows.append(f'<a class="signal-row" data-symbol="{escape(symbol)}" '
                    f'href="{_url(frame, symbol)}"{active}><strong>{escape(symbol)}</strong>'
                    f'<small>{label}{status}</small></a>')
    detail = ('<section><h2>No active plans in this watchlist</h2>'
              '<p>New setups can appear after a daily or weekly candle closes.</p></section>')
    if not memberships or (frame != "all" and frame not in memberships):
        detail = '<section><h2>Awaiting first sync to Alpaca</h2></section>'
    if selected:
        plan = visible[selected]
        setup = member_setup(lists, frame, selected)
        heading = "Setup summary"
        if plan:
            local = [lists[name][selected] for name in ("daily", "weekly") if lists[name].get(selected)]
            detail = _detail(plan, local)
        else:
            heading = f"{escape(selected)} · {heading}"
            detail = ""
        detail += (f'<section class="selector-panel"><h2>{heading}</h2>'
                   f'<p data-selector-summary="{decision_key(setup)}" aria-live="polite">'
                   f'{escape(fallback(setup))}</p></section>')
        if requested and requested != selected:
            detail = f'<p role="status">Ticker no longer in this list. Showing {escape(selected)}.</p>' + detail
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
