"""Read-only local selector decisions and Alpaca watchlists."""
import html
import json
import time
from functools import lru_cache
from pathlib import Path
from threading import Lock
from urllib.parse import urlencode

import alpaca
from langfuse_trace import call_tool, observe, workflow
from alpaca_watchlist import SELECTOR_WATCHLISTS, load_watchlist, read_selector_watchlists
from market_scan import continuous_tail, read_url, latest_event
from monitor import chart_url, stock_bars
from signal_chart import candlesticks, signal_detail, session_date
from signal_selection import market_selection
from review_panel import render, script
from selector_panel import decision_key, selector_page, snapshot_note, watchlist_views
from selector_store import read_snapshot
from strategy_review import compare
from weekly import completed_weeks, price_rows


@lru_cache(maxsize=4)
def _watchlist(keys, minute):
    return load_watchlist(keys)


@lru_cache(maxsize=4)
def _entry_orders(keys, symbols, minute):
    return alpaca.latest_dr1_entries(keys, symbols)


@lru_cache(maxsize=128)
@workflow("DR1 watchlist replay", scope="dr1.replay")
def chart_data(symbol, interval, version):
    """Use one price snapshot for the weekly chart and the strategy review."""
    now = time.time()
    url = chart_url(symbol, interval="1d", range="2y", includePrePost="false")
    payload = json.loads(call_tool("read_chart_history", read_url, url))
    daily = continuous_tail(sorted((b for b in stock_bars(payload, symbol)
                                    if b[0] // 86400 < now // 86400), key=lambda b: b[0]))
    weeks = completed_weeks(daily, now)
    try:
        comparison = call_tool("compare_strategies", compare, symbol, daily, now)
    except (ValueError, KeyError, TypeError, IndexError, ArithmeticError):
        comparison = None
    if not weeks:
        return weeks, None, comparison
    with observe("Weekly Analyst", "agent"):
        annotated, matches = call_tool("scan_weekly_chart", market_selection().scan, price_rows(weeks), symbol)
    evidence = None
    if matches:
        # Reconstruct the latest confirmation even when it is no longer a new signal.
        stamp = matches[-1]["time"]
        through = [row for row in annotated if row["time"] <= stamp]
        _, _, raw = latest_event("clear", stamp, through, matches)
        if raw:
            evidence = json.loads(raw)
            evidence["following_candles"] = [list(b[:5]) for b in weeks if b[0] > stamp]
    return weeks, evidence, comparison


def selected_chart(symbol, selection):
    try:
        weeks, evidence, comparison = chart_data(symbol, int(time.time() // 900), selection.version)
        panel = render(comparison)
        if not weeks:
            return '<section><p>No completed weekly candles available.</p></section>', panel
        if evidence:
            return ('<p>Latest reconstructed DR1 setup · chart markers show strategy replay. '
                    '<a href="/orders#orders">View actual Alpaca orders</a>.</p>'
                    + signal_detail(symbol, weeks[-1][0], evidence)), panel
        bars = [list(b[:5]) for b in weeks]
        return (f'<section class="chart-card"><h2>{html.escape(symbol)}</h2>'
                f'<p>1 year · Weekly candles · Through {session_date(weeks[-1][0])}</p>'
                '<p>No confirmed setup in the current chart window.</p>'
                f'<div class="plot-scroll">{candlesticks(bars, [], 0, -1, interval="Weekly")}</div></section>'), panel
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return (f'<section><h2>{html.escape(symbol)}</h2><p>Chart temporarily unavailable. '
                'This ticker remains in the DR1 watchlist; prices will be retried on refresh.</p></section>'), render(None)


def _local_snapshot():
    try:
        return read_snapshot()
    except (OSError, ValueError):
        return None


_membership_lock = Lock()
_last_memberships = None


def _selector_memberships(snapshot, *, refresh, include_verified=True):
    """Page loads refresh Alpaca. Summary polls reuse that read for up to a minute."""
    global _last_memberships
    with _membership_lock:
        if refresh or _last_memberships is None or time.monotonic() >= _last_memberships[0]:
            try:
                memberships, warning = read_selector_watchlists(), ""
            except alpaca.AlpacaError as exc:
                memberships, warning = {}, f"Cloud watchlists unavailable. {exc}"
            _last_memberships = time.monotonic() + 60, memberships, warning
        _, memberships, warning = _last_memberships
    if warning and snapshot:
        local = snapshot["plans"] + (snapshot.get("verified", []) if include_verified else [])
        memberships = {name: [p["symbol"] for p in local if isinstance(p, dict)
                              and p.get("frame") == name and isinstance(p.get("symbol"), str)]
                       for name in SELECTOR_WATCHLISTS}
    return memberships, warning


def watchlist_symbols(scope):
    """Backtests use raw watchlist membership independently of active confirmations."""
    if scope == "dr1":
        return sorted(set(load_watchlist()["symbols"])), ""
    snapshot = _local_snapshot()
    memberships, warning = _selector_memberships(snapshot, refresh=True, include_verified=False)
    if warning:
        if not snapshot:
            raise alpaca.AlpacaError(warning)
        warning = f"Alpaca was unavailable. Using the local watchlists from {session_date(snapshot['updated'])}."
    names = SELECTOR_WATCHLISTS if scope == "all" else (scope,)
    return sorted({symbol for name in names for symbol in memberships.get(name, ())}), warning


def request_selector_summary(key):
    from selector_summary import summary_status
    if not key or len(key) != 64:
        return None
    snapshot = _local_snapshot()
    memberships, _ = _selector_memberships(snapshot, refresh=False)
    lists = watchlist_views(snapshot, memberships)
    for frame in SELECTOR_WATCHLISTS:
        for setup in lists[frame].values():
            if decision_key(setup) == key:
                text, pending = summary_status(setup)
                return dict(text=text, pending=pending)
    return None


def scanner_page(selected=None, frame="all"):
    # Local import keeps the existing layout/quote components reusable.
    from dashboard import layout, quote_script, selection_notice
    snapshot = _local_snapshot()
    selection = market_selection()
    if frame == "legacy":
        body = _legacy_page(selected, selection, snapshot)
    else:
        memberships, warning = _selector_memberships(snapshot, refresh=True)
        if frame == "cloud" or (warning and not any(memberships.values())):
            return layout("Market signals", _cloud_page(memberships, warning, snapshot))
        if frame not in ("daily", "weekly"):
            frame = "all"
        body = selector_page(snapshot, selected, frame, memberships, warning)
    return layout("Market signals", selection_notice(selection) + body +
                  f'''{quote_script()}{script()}<script>{Path(__file__).with_name("signal_list.js").read_text(encoding="utf-8")}</script>''')


def _cloud_page(lists, warning="", snapshot=None):
    links = ['<a href="/">Market signals</a>', '<a href="/?frame=legacy">Read-only Alpaca DR1 list</a>']
    if warning:
        content = f'<p role="status">{html.escape(warning)}</p>'
    else:
        active = watchlist_views(snapshot, lists)
        cards = []
        for frame, name in SELECTOR_WATCHLISTS.items():
            if frame not in lists:
                members = '<p>Awaiting first sync.</p>'
            elif not lists[frame]:
                members = '<p>No tickers in this watchlist.</p>'
            else:
                rows = []
                for symbol in sorted(lists[frame]):
                    if symbol not in active[frame]:
                        rows.append(f'<li>{html.escape(symbol)} · No verified local setup</li>')
                        continue
                    query = html.escape(urlencode(dict(frame=frame, signal=symbol)))
                    rows.append(f'<li><a href="/?{query}">{html.escape(symbol)}</a></li>')
                members = '<ul>' + ''.join(rows) + '</ul>'
            cards.append(f'<section><h2>{name}</h2>{members}</section>')
        content = '<div class="grid">' + ''.join(cards) + '</div>'
    return (f'<p>Alpaca paper watchlists · Refreshes every minute</p><nav>{" · ".join(links)}</nav>'
            f'{content}<script>setTimeout(() => location.reload(), 60000);</script>')


def _legacy_page(selected, selection, snapshot):
    from dashboard import quote_panel
    error = None
    try:
        keys = alpaca.credentials()
        interval = int(time.monotonic() // 30)
        watchlist = _watchlist(keys, interval)
    except alpaca.AlpacaError as exc:
        watchlist = dict(symbols=[], exists=False)
        error = str(exc)
    symbols = sorted(watchlist["symbols"])
    entries = {}
    order_error = None
    if symbols:
        try:
            entries = _entry_orders(keys, tuple(symbols), interval)
        except alpaca.AlpacaError as exc:
            order_error = str(exc)
    requested = selected
    selected = selected if selected in symbols else next(iter(symbols), None)
    rows = []
    for symbol in symbols:
        active = ' aria-current="true"' if symbol == selected else ''
        args = dict(signal=symbol, frame="legacy")
        query = html.escape(urlencode(args), quote=True)
        if order_error:
            status = "Order status unavailable"
        elif symbol in entries:
            status = "Latest DR1 buy · " + entries[symbol]["status"].replace("_", " ").capitalize()
        else:
            status = "No DR1 buy order"
        rows.append(f'<a class="signal-row" data-symbol="{html.escape(symbol, quote=True)}" '
                    f'href="/?{query}"{active}><strong>{html.escape(symbol)}</strong>'
                    f'<small>{html.escape(status)}</small></a>')
    if error:
        note = f'<p role="status">DR1 watchlist unavailable: {html.escape(error)}</p>'
        detail = '<section><h2>Watchlist unavailable</h2><p>Reconnect Alpaca to load the saved shortlist.</p></section>'
    elif not watchlist.get("exists"):
        note = ''
        detail = '<section><h2>No DR1 watchlist saved in Alpaca</h2></section>'
    elif not symbols:
        note = ''
        detail = '<section><h2>Alpaca DR1 list is empty</h2></section>'
    else:
        note = (f'<p role="status">Alpaca order status unavailable. {html.escape(order_error)}</p>'
                if order_error else f'<p>{len(entries)} of {len(symbols)} tickers have a DR1 buy order in Alpaca paper.</p>')
        chart, review = selected_chart(selected, selection)
        detail = f'<div class="signal-chart">{quote_panel([selected])}{chart}</div>{review}'
        if requested and requested not in symbols:
            detail = f'<p role="status">Symbol is not in DR1. Showing {html.escape(selected)}.</p>' + detail
    mode = (snapshot_note(snapshot) + '<p><a href="/">Open daily and weekly watchlists</a></p>' if snapshot
            else '<p>Trade selector snapshot unavailable. Its current mode and decisions cannot be verified.</p>')
    return f'''{mode}<p><a href="/?frame=cloud">Synced Alpaca watchlists</a></p>
    <p>Read-only Alpaca DR1 list. Membership cannot trigger an order.
    Only the trade selector in paper mode can submit new orders.</p>
    <div class="market-toolbar">{note}
    <a href="/review-demo">Explore the strategy review with fictional prices</a></div>
    <div class="signal-workspace"><section class="signal-list"><h2>Alpaca DR1 <span>{len(symbols)}</span></h2>
    <div class="signal-scroll" tabindex="0" aria-label="DR1 watchlist">{''.join(rows) or '<p>No tickers to display.</p>'}</div></section>
    <div><div id="signal-status" role="status"></div><div id="setup">{detail}</div></div></div>
    <section><h2>Alpaca paper orders</h2>
    <p>The watchlist and displayed prices refresh every minute. Weekly charts refresh every 15 minutes.</p>
    <p><a href="/orders#orders">View Alpaca orders</a> · <a href="/orders#positions">View positions</a></p></section>'''
