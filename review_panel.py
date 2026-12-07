"""Read-only strategy evidence and browser handles for server-owned snapshots."""
import secrets
import time
from html import escape
from pathlib import Path
from threading import Lock

from paper import STARTING_CASH

_snapshots = {}
_lock = Lock()
_labels = dict(daily="Daily DR1", weekly="Weekly DR1", combined="Either signal",
               confirmed="Daily with weekly confirmation")


def _register(evidence):
    token = secrets.token_urlsafe(24)
    with _lock:
        if len(_snapshots) >= 256:
            del _snapshots[next(iter(_snapshots))]
        _snapshots[token] = (time.monotonic() + 900, evidence)
    return token


def request_review(token):
    """Browser provides a handle only. Never accept client-authored evidence."""
    with _lock:
        stamp, evidence = _snapshots.get(token, (0, None))
    if evidence is None or time.monotonic() > stamp:
        return None
    from openai_review import explain
    return explain(evidence)


def script():
    return '<script>' + Path(__file__).with_name("review_panel.js").read_text(encoding="utf-8") + '</script>'


def _e(value):
    return escape(str(value)) if value is not None else "—"


def _levels(signal):
    if not signal:
        return ""
    return (f'<p>{_e(signal["confirmation"])} · Support ${_e(signal["support"])} · '
            f'Sweep low ${_e(signal["sweep_low"])}<br>'
            f'{_e(signal["entry_type"].capitalize())} entry ${_e(signal["entry"])} · '
            f'Stop ${_e(signal["stop"])} · Target ${_e(signal["target"])}</p>')


def _timeframe(key, evidence):
    data = evidence[key]
    current = ('<p>Current week · Waiting for close</p>'
               if data.get("current_week_status") == "Waiting for close" else "")
    price = f' · ${_e(data["close"])}' if data["close"] is not None else ""
    active = " positive" if data["status"] == "Triggered" else ""
    return f'''<div><h3>{_labels[key]}</h3><strong class="review-state{active}">{_e(data["status"])}</strong>
        <p>Last completed bar · {_e(data["bar_date"])}{price}<br>
        Available from (UTC) · {_e(data["available_date"])}</p>{current}{_levels(data["signal"])}
        <p data-note="{key}"></p></div>'''


def _ledgers(ledgers):
    rows, logs = [], []
    for key, name in _labels.items():
        book = ledgers[key]
        state = "Open" if book["open_count"] else "Pending" if book["pending"] else "Flat"
        rows.append(f'<tr><th scope="row">{name}</th><td>{state}</td><td>{len(book["history"])}</td>'
                    f'<td>{book["unrealised"]:+,.2f}</td><td>{book["equity"]:,.2f}</td></tr>')
        items = []
        for decision in reversed(book["decisions"]):
            tags = " + ".join(_labels[k] for k in decision["strategies"])
            items.append(f'<li><strong>{_e(decision["available_date"])} · {tags} · '
                         f'{_e(decision["action"])}</strong> · {_e(decision["reason"])}'
                         + ''.join(f'<p>{_labels[k]} · {_e(s["time"])}</p>' + _levels(s)
                                   for k, s in decision["signals"].items()) + '</li>')
        if items:
            logs.append(f'<details><summary>{name} · {len(items)} decisions</summary>'
                        f'<ul>{"".join(items)}</ul></details>')
    return f'''<details class="ledger-review"><summary>Compare four paper ledgers</summary>
        <p>Each replay starts with ${STARTING_CASH:,.0f} and simulates fills on daily bars.
        The confirmation rule admits a daily signal only when the most recently available week triggered.</p>
        <div class="ledger-scroll" tabindex="0" role="region" aria-label="Paper ledger comparison">
        <table><caption>USD before costs · Equity includes open profit or loss</caption>
        <thead><tr><th>Entry rule</th><th>State</th><th>Closed trades</th><th>Open P&amp;L</th><th>Equity</th></tr></thead>
        <tbody>{"".join(rows)}</tbody></table></div>
        {''.join(logs) or '<p>No signals in the replay window.</p>'}</details>'''


def render(comparison, *, demo=False, manual=False):
    if comparison is None:
        return ('<section class="strategy-panel"><h2>Strategy review</h2>'
                '<p>Data unavailable. Check the price feed and DR1 rule configuration.</p></section>')
    evidence = comparison["evidence"]
    decision = evidence["decision"]
    auto = not (demo or manual) and decision["action"] in ("Queue", "Skip")
    return f'''<section class="strategy-panel" data-review="{_register(evidence)}" data-auto="{int(auto)}">
        <h2>{_e(evidence["symbol"])} · Strategy review</h2>
        <p>Local paper simulation. This review cannot place orders. Only the trade selector in paper mode
        can submit new orders to Alpaca.</p>
        <div class="paper-decision"><strong>{_e(decision["action"])} · {_e(decision["available_date"])}</strong>
        <p>{_e(decision["reason"])}</p></div>
        <h3>Daily and weekly evidence</h3>
        <div class="strategy-pair">{_timeframe("daily", evidence)}{_timeframe("weekly", evidence)}</div>
        <p>These timeframes share DR1 rules. Agreement does not provide independent confirmation.</p>
        <h3>How the simulation decides</h3>
        <p>Either signal can queue a simulated entry. Daily takes priority on a tie.
        Only one pending entry or open position is allowed per ticker. A queued entry may never fill.</p>
        {_ledgers(comparison["ledgers"])}
        <h3>OpenAI review</h3>
        <p data-note="reviewer"></p><p role="status"></p>
        <button type="button" hidden>Explain with OpenAI</button>
        <noscript>Enable JavaScript to request an explanation.</noscript>
        <small>Each new team review can make up to six billable OpenAI requests. Each analyst reads
        its own timeframe through a tool. The reviewer reads both bars, the analysts’ findings and
        the paper decision. The ticker and ledgers stay local. OpenAI traces include tool names.
        When enabled, OpenAI and Langfuse traces record role names, timings
        and success or failure for each step. Expand a role in Langfuse to see its tool call and validation.
        Langfuse also records the model and token counts for each model request.
        Viewing a trace requires access to the corresponding project.</small>
        </section>'''
