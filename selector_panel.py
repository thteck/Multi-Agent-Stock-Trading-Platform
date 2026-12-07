"""Render the selector's saved decisions without rerunning the ranking."""
from datetime import datetime, timezone
from decimal import Decimal
from html import escape
import re
import time
from urllib.parse import urlencode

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
            f'Updated {stamp} · {escape(snapshot["status"])}{_trace(snapshot)}</div>')


def _state(plan):
    return "Would select" if plan["state"] == "selected" else escape(plan["state"].capitalize())


def _amount(value):
    return "Unavailable" if value is None else "$" + escape(str(value))


def _priority(plan):
    gap = plan.get("gap_pct")
    return (plan["state"] not in ("selected", "submitted"),
            Decimal(str(gap)) if gap is not None else Decimal("Infinity"),
            plan["bar"], plan["symbol"], plan["frame"])


def _risk_summary(plan):
    risk = plan.get("risk") or plan.get("submitted_risk")
    if not risk:
        return ""
    qty = risk["qty"]
    share_label = "share" if qty == 1 else "shares"
    after = ""
    heading = "Risk Agent"
    if "submitted_at" in risk:
        when = datetime.fromtimestamp(risk["submitted_at"], timezone.utc).strftime("%d %b %Y %H:%M UTC")
        heading = f"Risk Agent · Paper submission on {when}"
    if plan["state"] in ("selected", "submitted") or "submitted_at" in risk:
        label = "After shadow selection" if plan["state"] == "selected" else "After submission"
        after = f' · {label} · {escape(str(risk["remaining_trades_after"]))}'
    quota = (f'<br>Order allowance left in this pass · {escape(str(risk["orders_left"]))}'
             if risk.get("orders_left") is not None else "")
    return (f'<p><strong>{heading}</strong><br>Buy size at decision · {escape(str(qty))} {share_label} · '
            f'{_amount(risk["notional"])} at entry<br>Planned loss at stop · {_amount(risk["stop_risk"])}<br>'
            f'Entry slots at decision · {escape(str(risk["remaining_trades"]))}{after}{quota}</p>')


def _plan_card(plan, current, traced):
    frame = plan["frame"]
    chart_link = ('Chart shown' if plan is current else
                  f'<a href="{_url(frame, plan["symbol"])}">Show {escape(frame)} chart</a>')
    gap = plan.get("gap_pct")
    distance = "" if gap is None else f' · {Decimal(str(gap)):.3f}% from entry'
    reference = (f'<small>Trace reference {escape(plan["plan_id"])}</small>'
                 if traced and plan.get("plan_id") else "")
    return f'''<div class="selector-plan" data-state="{escape(plan["state"])}">
        <h3>{escape(frame.title())} · {_state(plan)}</h3>
        <small>{session_date(plan["bar"])} candle · {chart_link}</small>
        <p>{escape(plan["detail"])}</p>
        <p>Quote at decision · {_amount(plan.get("price"))}{distance}<br>
        Entry {_amount(plan["entry"])} · Stop {_amount(plan["stop"])} · Target {_amount(plan["target"])}</p>
        {_risk_summary(plan)}{reference}</div>'''


def _detail(plan, plans, snapshot, simulation):
    from dashboard import quote_panel
    symbol = plan["symbol"]
    try:
        chart = signal_detail(symbol, plan["bar"], plan["evidence"], plan=True)
    except (KeyError, TypeError, ValueError, IndexError, ArithmeticError):
        chart = '<section><p>Candle snapshot unavailable for this plan.</p></section>'
    cards = ''.join(_plan_card(p, plan, snapshot.get("langfuse_trace_id")) for p in plans)
    return f'''<div class="signal-chart">{quote_panel([symbol])}
        <p>{escape(plan["frame"].title())} analyst · Saved setup at confirmation.
        <a href="/orders#orders">View actual Alpaca orders</a></p>{chart}</div>
        <section class="selector-panel"><h2>{escape(symbol)} · Trade selector</h2>
        {cards}
        <details><summary>How plans are ranked</summary>
        <p>The smallest absolute price gap as a percentage of entry wins among eligible plans.
        Earlier confirmation breaks a tie. The selector picks at most one plan per ticker.
        Positions and working buys share five slots.</p>
        <p>A fresh quote more than 2% above entry removes that plan. Exactly 2% above or a price
        below entry does not trigger removal. This rule leaves existing orders and positions alone.</p></details>
        <details><summary>Separate simulation and OpenAI review</summary>{simulation(symbol)}</details>
        </section>'''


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


def selector_page(snapshot, selected, frame, simulation):
    groups = {}
    for plan in sorted(snapshot["plans"], key=_priority):
        groups.setdefault(plan["symbol"], []).append(plan)
    lists = {"all": {symbol: plans[0] for symbol, plans in groups.items()}}
    for name in ("daily", "weekly"):
        lists[name] = {p["symbol"]: p for p in snapshot["plans"] if p["frame"] == name}
    plans = sorted(lists[frame].values(), key=_priority)
    requested = selected
    if selected not in lists[frame]:
        selected = plans[0]["symbol"] if plans else None
    tabs = []
    for name, members in lists.items():
        active = ' aria-current="page"' if frame == name else ""
        url = _url(name, selected if selected in members else None)
        tabs.append(f'<a href="{url}"{active}>{name.title()} <span>{len(members)}</span></a>')
    rows = []
    for plan in plans:
        symbol = plan["symbol"]
        label = "Both" if frame == "all" and len(groups[symbol]) > 1 else plan["frame"].title()
        active = ' aria-current="true"' if selected == symbol else ''
        rows.append(f'<a class="signal-row" data-symbol="{escape(symbol)}" '
                    f'href="{_url(frame, symbol)}"{active}><strong>{escape(symbol)}</strong>'
                    f'<small>{escape(label)} · {_state(plan)}</small></a>')
    detail = ('<section><h2>No active plans in this watchlist</h2>'
              '<p>New setups can appear after a daily or weekly candle closes.</p></section>')
    if selected:
        detail = _detail(lists[frame][selected], groups[selected], snapshot, simulation)
        if requested and requested != selected:
            detail = f'<p role="status">Ticker no longer in this list. Showing {escape(selected)}.</p>' + detail
    return f'''{snapshot_note(snapshot)}
        <div class="market-toolbar"><p>Local analyst watchlists · <a href="/?frame=legacy">Read-only Alpaca DR1 list</a>
        · <a href="/history#risk-capacity">Account trade capacity</a></p>
        <a href="/review-demo">Explore the strategy review with fictional prices</a></div>
        <div class="signal-workspace"><section class="signal-list"><h2>Watchlists</h2>
        <nav class="watchlist-tabs" aria-label="Analyst watchlists">{''.join(tabs)}</nav>
        <div class="signal-scroll" tabindex="0" aria-label="{frame.title()} watchlist">
        {''.join(rows) or '<p>No tickers to display.</p>'}</div></section>
        <div><div id="signal-status" role="status"></div>
        <div id="setup" data-snapshot="{snapshot['updated']}">{detail}</div></div></div>
        {_history(snapshot, frame)}'''
