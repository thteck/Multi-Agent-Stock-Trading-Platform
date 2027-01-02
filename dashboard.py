"""Local assessment UI for selector decisions, simulations and broker records."""
import errno
import html
import json
import socket
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from functools import lru_cache
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from agents import analyse, run
from signal_selection import RULES, market_selection
from weekly import completed_weeks
from benchmark import benchmark_chart
from planner import choose_report
from monitor import WATCHLIST
from paper import STARTING_CASH
from portfolio import load_account
from ibkr_dashboard import ibkr_overview
from alpaca_dashboard import alpaca_overview
from journal_view import EXIT_REASONS, replay_journal, share_count, trade_date
from langfuse_trace import call_tool, observe, workflow
from signal_chart import entry_label, price
from market_scan import continuous_tail

DB = Path(__file__).with_name("market.sqlite3")
FIXTURE = [
    (104,107,102,104), (103,106,101,103), (104,108,102,106),
    (106,108,101,103), (103,110,103,104),  # Retest $101, then rebound.
    (104,104.25,100.01,100.50),  # The setup low closes below the $101 LP.
    (104,104.99,100.11,103.75),  # A later bullish pin reclaims the LP.
    (104,104.75,102,103.50), (104,106,103,105), (106,110,104,109), (109,115,105,114),
]


@lru_cache(maxsize=256)
def _feed_quote(symbol, minute):
    from monitor import fetch_quote
    try:
        return fetch_quote(symbol)
    except (OSError, ValueError, KeyError, TypeError, IndexError):
        return None


_quote_memory = {}


def latest_quote(symbol):
    """Keep only transient quotes; Alpaca owns the persistent shortlist."""
    from monitor import valid_symbol
    if not valid_symbol(symbol):
        raise ValueError("Invalid stock symbol")
    live = _feed_quote(symbol, int(time.monotonic() // 60))
    saved = _quote_memory.get(symbol)
    if live and (not saved or live["quote_time"] >= saved["quote_time"]):
        if len(_quote_memory) >= 256 and symbol not in _quote_memory:
            _quote_memory.pop(next(iter(_quote_memory)))
        _quote_memory[symbol] = dict(live)
        return dict(live, source="feed")
    return dict(saved, source="saved") if saved else dict(symbol=symbol, source="unavailable")


def quote_panel(symbols):
    cells = "".join(f'<div><dt>{html.escape(symbol)}</dt><dd data-quote-symbol="{html.escape(symbol, quote=True)}">'
                    'Loading…</dd><small></small></div>' for symbol in symbols)
    return f'<section><h2>Latest regular-session prices</h2><dl>{cells}</dl></section>'


def pending_text(ledger):
    order = ledger["pending"]
    if not order:
        return ""
    label = entry_label(order.get("entry_type")).lower()
    return (f' Pending {label} at ${price(order["entry"])}. '
            f'Sell stop ${price(order["stop"])} · Sell target ${price(order["target"])}.')


def order_table(orders):
    if not orders:
        return "<article><h2>Pending orders</h2><p>No paper orders are awaiting a fill.</p></article>"
    buy_types = {"pullback": "Pullback buy limit", "breakout": "Breakout buy stop"}
    rows = "".join(
        f'<tr><td>{html.escape(symbol)}</td><td>{trade_date(order["signal"])}</td>'
        f'<td>{buy_types[order["entry_type"]]}</td><td>{price(order["entry"])}</td>'
        f'<td>{price(order["target"])}</td><td>{price(order["stop"])}</td></tr>'
        for symbol, order in orders)
    return ('<article><h2>Pending orders</h2><table><caption>Prices in USD. Share quantity is set at fill using available account cash.</caption>'
            '<tr><th>Symbol</th><th>Placed</th><th>Order type</th><th>Buy price</th>'
            f'<th>Take profit (TP)</th><th>Stop loss (SL)</th></tr>{rows}</table></article>')


def portfolio_panel(ledger, symbol=None, include_history=True):
    position = ledger["position"]
    history = ledger["history"]
    rate = ledger["win_rate_pct"]
    win_rate = "—" if rate is None else f"{rate:.1f}%"
    metrics = (("Equity", f'${ledger["equity"]:,.2f}'),
               ("Open positions", ledger["open_count"]),
               ("Unrealised P&L", f'${ledger["unrealised"]:,.2f}'),
               ("Closed trades", len(history)), ("Win rate", win_rate))
    cards = "".join(f"<div><dt>{k}</dt><dd>{v}</dd></div>" for k, v in metrics)
    exposure = (f'{position["qty"]} shares at ${position["entry"]:,.2f} · '
                f'Stop ${position["stop"]:,.2f} · Target ${position["target"]:,.2f}'
                if position else "No open position.")
    pending = pending_text(ledger)
    heading = "Holdings" if symbol is None else f"{symbol} holdings"
    holdings = f"<dl>{cards}</dl><article id='holdings'><h2>{heading}</h2>{exposure}{pending}</article>"
    return holdings + (trade_history(history) if include_history else "")


def trade_history(history, title="Trade history", *, show_symbol=False, show_setup=False):
    symbol_heading = "<th>Symbol</th>" if show_symbol else ""
    setup_heading = "<th>Pattern</th><th>Stop loss</th><th>Take profit</th><th>Risk/share</th>" if show_setup else ""
    rows = []
    for t in reversed(history):
        symbol_cell = f'<td>{html.escape(t["symbol"])}</td>' if show_symbol else ""
        setup = (f'<td>{html.escape(t["frame"].title())} · {html.escape(t["confirmation"])}</td>'
                 f'<td>{t["stop"]:,.2f}</td><td>{t["target"]:,.2f}</td>'
                 f'<td>{t["entry"] - t["stop"]:,.2f}</td>' if show_setup else "")
        rows.append(f'<tr>{symbol_cell}<td>{trade_date(t["signal"])}</td>{setup}<td>{trade_date(t["entry_time"])}</td>'
                    f'<td>{trade_date(t["exit_time"])}</td><td>{t["sessions_held"]}</td><td>{share_count(t["qty"])}</td>'
                    f'<td>{t["entry"]:,.2f}</td><td>{t["exit"]:,.2f}</td><td>{EXIT_REASONS[t["reason"]]}</td>'
                    f'<td>{t["pnl"]:+,.2f}</td><td>{t["realised_r"]:+.2f}R</td></tr>')
    table = (f"<table><caption>Latest exits first · prices and P&L in USD</caption>"
             f"<tr>{symbol_heading}<th>Placed</th>{setup_heading}<th>Entry date</th><th>Exit date</th><th>Sessions held</th><th>Shares</th><th>Entry</th><th>Exit</th>"
             f"<th>Reason</th><th>P&L</th><th>Realised R</th></tr>{''.join(rows)}</table>"
             if history else "<p>No trades have closed in this replay.</p>")
    return f"<article id='activity'><h2>{title}</h2>{table}</article>"


def candles(source, symbol=None):
    if source == "demo":
        return "Synthetic walkthrough", [((4+i+i//5*2)*86400, *bar) for i, bar in enumerate(FIXTURE)]
    if source != "live":
        raise ValueError("Unknown dataset")
    if symbol not in WATCHLIST:
        raise ValueError("Unknown US equity")
    query = "SELECT time,open,high,low,close FROM daily_candles WHERE symbol=? ORDER BY time DESC LIMIT 300"
    with closing(sqlite3.connect(DB.as_uri()+"?mode=ro", uri=True)) as db:
        records = db.execute(query, (symbol,)).fetchall()[::-1]
    records = continuous_tail(records)
    daily = [(t,lo,hi,op,cl,0) for t,op,hi,lo,cl in records]
    weeks = completed_weeks(daily, time.time())
    if not weeks:
        raise ValueError("No completed weekly candles in the past year for this symbol.")
    return symbol + " · 1 year · Weekly candles", [(t,op,hi,lo,cl) for t,lo,hi,op,cl,_ in weeks]


def account_start():
    with closing(sqlite3.connect(DB.as_uri()+"?mode=ro", uri=True)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='paper_account'").fetchone():
            row = db.execute("SELECT start_at FROM paper_account WHERE id=1").fetchone()
            return row[0] if row else None
    return None


def page(source, question, symbol=None):
    if source == "live" and symbol is None:
        return layout(ACCOUNT_PAGES["/orders"], account_overview("/trades", question))
    if source == "demo":
        symbol = "DEMO"
    with workflow("DR1 single-stock replay", scope="dr1.replay"):
        label, records = call_tool("load_candles", candles, source, symbol)
        rows = [dict(time=datetime.fromtimestamp(t, timezone.utc).isoformat(),
                     open=str(o),high=str(h),low=str(l),close=str(c)) for t,o,h,l,c in records]
        route = "explicit report selection"
        if question not in ("performance", "exposure"):
            question, route = choose_report(question)
        selection = RULES if source == "demo" else market_selection()
        result = run(rows, question, account_start() if source == "live" else None, symbol=symbol, selection=selection)
    result["routing"] = route
    evidence = html.escape(json.dumps(result, indent=2, default=str))
    return f"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
    <title>Paper portfolio</title><style>body{{font:18px system-ui;background:#f1f5f4;color:#19342e;max-width:960px;margin:5vh auto;padding:20px}}a{{color:#075e51}} nav,article{{padding:20px;background:white;border-radius:12px;margin:12px 0}}pre{{overflow:auto;font:14px monospace}}</style>
    <style>dl{{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:8px}}dl div{{background:#163e36;color:white;padding:14px;border-radius:8px}}dt,caption{{font-size:14px}}dd{{margin:6px 0 0;font-size:22px}}article{{overflow:auto}}table{{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}}th,td{{padding:8px;text-align:left;border-bottom:1px solid #cedbd5}}caption{{text-align:left;margin-bottom:8px}}</style>
    <h1>Single-stock strategy replay</h1><nav><a href="/trades">Paper account</a> · <a href="/?source=demo">Synthetic walkthrough</a> ·
    {' · '.join(f'<a href="/?source=live&symbol={ticker}">{ticker}</a>' for ticker in WATCHLIST)} · <a href="/backtest">Backtesting</a></nav>
    {quote_panel([symbol]) if source == "live" else ""}
    <section id="market"><h2>{label}</h2>{selection_notice(selection)}<p>Latest completed bar opened {rows[-1]['time']} · Close USD {float(rows[-1]['close']):,.2f}</p>
    {portfolio_panel(result["ledger"])}</section><article>
    <p><a href="/?source={source}&symbol={symbol}&q=exposure">Current exposure</a> · <a href="/?source={source}&symbol={symbol}&q=performance">Trade performance</a></p>
    <form><input type="hidden" name="symbol" value="{symbol}"><input type="hidden" name="source" value="{source}"><label>Ask about this portfolio <input name="q" maxlength="240"></label><button>Analyse</button></form>
    <strong id="report">{result['explanation']}</strong></article>
    <details><summary>Signal evidence and trade ledger</summary><pre id="evidence">{evidence}</pre></details>
    <p>Starting equity USD 100,000 · simulated fills before costs.</p>
    <p id="refresh" role="status"></p>
    {quote_script() + refresh_script(question) if source == "live" else ''}</html>"""


def quote_script():
    return '<script src="/market-quotes.js"></script>'


def refresh_script(report):
    # Refresh the selected, allowlisted report without rerunning free-text inference.
    return """<script>
    const endpoint = new URL(location.href);
    endpoint.searchParams.set('q', REPORT);
    const statusLine = document.querySelector('#refresh');
    statusLine.textContent = 'Checking for new bars every minute.';
    async function update() {
      try {
        const response = await fetch(endpoint, {cache:'no-store', signal:AbortSignal.timeout(15000)});
        if (!response.ok) throw Error();
        const next = new DOMParser().parseFromString(await response.text(), 'text/html');
        for (const id of ['market','report','evidence']) {
          document.getElementById(id).replaceChildren(...next.getElementById(id).childNodes);
        }
        statusLine.textContent = 'Last checked ' + new Date().toLocaleTimeString();
      } catch {
        statusLine.textContent = 'Update unavailable. Showing the last successful snapshot.';
      } finally { setTimeout(update, 60000); }
    }
    setTimeout(update, 60000);
    </script>""".replace("REPORT", json.dumps(report))


def account_overview(section="/trades", question=None, *, fill_token=None, order_token=None):
    return alpaca_overview(section, fill_token=fill_token, order_token=order_token)


@workflow("DR1 account replay", scope="dr1.replay")
def simulation_overview(section="/trades", question=None):
    source = DB.as_uri() + "?mode=ro" if DB.exists() else ":memory:"
    with closing(sqlite3.connect(source, uri=True)) as db:
        db.execute("BEGIN")
        with observe("Paper Simulator", "agent"):
            ledger = call_tool("load_simulated_account", load_account, db)
    if section == "/orders":
        orders = sorted(ledger["pending"].items(), key=lambda item: (-item[1]["signal"], item[0]))
        return order_table(orders)
    if section == "/history":
        return replay_journal(ledger)
    change = ledger["equity"] - STARTING_CASH
    cls = "positive" if change >= 0 else "negative"
    summary = f"""<h2>Paper account value</h2><strong class="value">${ledger['equity']:,.2f}</strong>
    <p class="{cls}">{change:+,.2f} USD ({100 * change / STARTING_CASH:+.2f}%)</p>
    <p>Available cash ${ledger['cash']:,.2f}</p>"""
    positions = ledger["positions"]
    if positions:
        rows = "".join(
            f'<tr><td>{html.escape(symbol)}</td><td>{trade_date(p["signal"])}</td>'
            f'<td>{trade_date(p["entry_time"])}</td><td>{p["qty"]}</td><td>{price(p["entry"])}</td>'
            f'<td>{price(p["stop"])}</td><td>{price(p["target"])}</td><td>{p["sessions_held"]}</td>'
            f'<td>{p["unrealised"]:+,.2f}</td></tr>' for symbol, p in sorted(positions.items()))
        exposure = ('<table><tr><th>Symbol</th><th>Placed</th><th>Entry date</th><th>Shares</th><th>Entry</th>'
                    '<th>Stop loss (SL)</th><th>Take profit (TP)</th><th>Sessions held</th><th>Open P&amp;L</th></tr>'
                    f'{rows}</table>')
    else:
        exposure = "<p>No open paper trades.</p>"
    body = f"<article><h2>Open positions · {len(positions)}</h2>{exposure}</article>"
    if question is None:
        return body + f"<div class='grid'><section>{summary}</section><section>{benchmark_chart()}</section></div>"
    body += f"<section>{summary}</section>"
    if question is not None:
        route = "explicit report selection"
        if question not in ("performance", "exposure"):
            question, route = choose_report(question)
        evidence = html.escape(json.dumps(dict(routing=route, ledger=ledger), indent=2, default=str))
        body += (f'<article><p id="report">{analyse(ledger, question)}</p>'
                 '<a href="/simulation/trades?q=exposure">Current exposure</a> · '
                 '<a href="/simulation/trades?q=performance">Trade performance</a>'
                 '<form action="/simulation/trades">'
                 '<label>Ask about this account <input name="q" maxlength="240"></label><button>Analyse</button></form>'
                 f'<details><summary>Account ledger</summary><pre>{evidence}</pre></details></article>')
    return body


ACCOUNT_LINKS = {"/orders": "Orders & trades", "/history": "Trade history"}
ACCOUNT_PAGES = {**ACCOUNT_LINKS, "/trades": ACCOUNT_LINKS["/orders"]}
SIMULATION_PAGES = {"/simulation/orders": "Orders", "/simulation/trades": "Existing trades",
                    "/simulation/history": "Trade history"}


def layout(title, body, *, simulation=False):
    styles = Path(__file__).with_name("portfolio.css").read_text(encoding="utf-8")
    refresh = '<meta http-equiv="refresh" content="60">'
    if title == "Market signals":
        refresh = f"<noscript>{refresh}</noscript>"
    if title in ("Backtesting", "Reinforcement learning", "Strategy review demo"):
        refresh = ""
    broker_links = ()
    if title == "IBKR paper":
        broker_links += (("/ibkr", "IBKR paper"),)
    account_links = SIMULATION_PAGES if simulation else ACCOUNT_LINKS
    pages = (("/", "Market signals"), *account_links.items(), *broker_links, ("/backtest", "Backtesting"))
    group = "Backtesting" if title == "Reinforcement learning" else title

    def links(items, current, kind="page"):
        return "".join(f'<a href="{url}"' + (f' aria-current="{kind}"' if name == current else '')
                       + f'>{html.escape(name)}</a>' for url, name in items)

    nav = links(pages, group, "page" if title == group else "true")
    label = "Local simulation" if simulation else "Alpaca paper account"
    if title == "Market signals":
        label = "DR1 scanner"
    elif group == "Backtesting":
        label = "DR1 paper simulation" if title == group else "Simulation only"
        tabs = (("/backtest", "Backtesting"), ("/learning", "Reinforcement learning"))
        body = f'<nav class="account-jumps" aria-label="Backtesting tools">{links(tabs, title)}</nav>' + body
        styles += '.account-jumps a[aria-current] {background:#175d85;color:white;border-color:#175d85}'
        if title == "Reinforcement learning":
            styles += Path(__file__).with_name("learning.css").read_text(encoding="utf-8")
    elif title == "IBKR paper":
        label = "IBKR paper account"
    title = html.escape(title)
    heading = f"Local simulation · {title}" if simulation else title
    page_heading = (f'<div class="page-heading"><h1>{heading}</h1>'
                    + (f'<span>{label}</span>' if label else '') + '</div>')
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">{refresh}
    <meta name="viewport" content="width=device-width"><title>{title} · Multi-Agent Stock Trading Platform</title><style>{styles}</style>
    <body class="dashboard"><header><div><strong>
    <svg width="32" height="32" viewBox="0 0 32 32" aria-hidden="true">
    <rect width="32" height="32" rx="9" fill="#75dfcb"/>
    <path d="M6 22l7-9 5 5 8-10m-6 0h6v6" fill="none" stroke="#12263a" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>
    </svg>Multi-Agent Stock Trading Platform</strong><nav aria-label="Main navigation">{nav}</nav></div></header>
    <main>{page_heading}{body}</main></body></html>"""


def selection_notice(selection):
    return "" if selection.version == RULES.version or not selection.status else f"<p>{html.escape(selection.status)}</p>"


def scanner_page(selected=None, frame="all"):
    from watchlist_dashboard import scanner_page as watchlist_page
    return watchlist_page(selected, frame)


class DashboardServer(ThreadingHTTPServer):
    """Keep different dashboard processes from serving the same local URL."""
    allow_reuse_port = False

    def server_bind(self):
        # Windows permits multiple listeners with HTTPServer's default SO_REUSEADDR.
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.allow_reuse_address = False
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class Handler(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        self.log_message("portfolio request status=%s", code)

    def local_page(self):
        port = self.server.server_port
        return (self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")
                and self.headers.get("Sec-Fetch-Site", "none") in ("none", "same-origin"))

    def send_html(self, status, content):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content.encode())

    def serve_backtest(self, query):
        from backtest_dashboard import backtest_page

        # Stream progress on the same request so a market scan needs no saved
        # jobs, polling or second download of the results.
        footer = None

        def progress(done, total):
            nonlocal footer
            if not done:
                header, footer = layout("Backtesting", "<!--scan-->").split("<!--scan-->")
                self.send_html(200, header + f'''<section id="scan">
                    <h2 id="scan-label">Checking {total:,} stocks</h2>
                    <progress aria-labelledby="scan-label" max="{total}" value="0"></progress>
                    <script>function reportScan(count, label) {{
                        document.querySelector('#scan progress').value = count;
                        document.getElementById('scan-label').textContent = label;
                    }}</script></section>''')
            else:
                label = (f"Checked {done:,} of {total:,} stocks" if done < total
                         else f"Checked {total:,} stocks · Replaying portfolio")
                self.wfile.write(f'<script>reportScan({done}, "{label}")</script>'.encode())

        stream = query.get("progress") == ["1"] and query.get("scope") == ["market"]
        try:
            status, body = backtest_page(query, progress=progress if stream else None)
            if footer is None:
                self.send_html(status, layout("Backtesting", body))
            else:
                self.wfile.write(('<script>document.getElementById("scan").remove()</script>' + body + footer).encode())
        except ConnectionError:
            return  # The browser closed the request during the scan.

    def do_POST(self):
        if self.path not in ("/strategy-review", "/selector-summary", "/learning"):
            self.send_error(404)
            return
        if (not self.local_page()
                or self.headers.get("Origin") != "http://" + self.headers["Host"]):
            self.send_error(403)
            return
        status = 200
        if self.path == "/learning":
            from learning_dashboard import request_control
            result = request_control(self.headers.get("X-Learning-Token"), self.headers.get("X-Learning-Action"),
                                     self.headers.get("X-Learning-Run"), self.headers.get("X-Learning-Cycle"))
            if result and "error" in result:
                status = 409
        elif self.path == "/selector-summary":
            from watchlist_dashboard import request_selector_summary
            result = request_selector_summary(self.headers.get("X-Selector-Decision"))
        else:
            from review_panel import request_review
            result = request_review(self.headers.get("X-Strategy-Review"))
        if result is None:
            self.send_error(403)
            return
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(result).encode())

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path in ("/", "/backtest", "/review-demo", "/learning", "/learning/status") and not self.local_page():
            self.send_error(403)
            return
        if url.path in ("/learning", "/learning/status"):
            from learning_dashboard import learning_page, learning_status
            try:
                content = (learning_status() if url.path == "/learning/status" else
                           layout("Reinforcement learning", learning_page()))
            except (OSError, ValueError, sqlite3.Error):
                self.send_error(503, "Learning status unavailable")
                return
            return self.send_html(200, content)
        if url.path in ("/market-quote", "/market-quotes.js"):
            try:
                if url.path == "/market-quote":
                    symbol = parse_qs(url.query).get("symbol", [""])[0].upper()
                    payload = json.dumps(latest_quote(symbol)).encode()
                    mime = "application/json"
                else:
                    payload = Path(__file__).with_name("market_quotes.js").read_bytes()
                    mime = "text/javascript"
            except ValueError as exc:
                self.send_error(400, str(exc))
                return
            except sqlite3.Error:
                self.send_error(503, "Quote store unavailable")
                return
            self.send_response(200)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)
            return
        if url.path == "/alpaca":
            self.send_response(302)
            self.send_header("Location", "/trades")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
        if url.path not in ("/", "/backtest", "/review-demo", "/ibkr", "/alpaca") and url.path not in ACCOUNT_PAGES and url.path not in SIMULATION_PAGES:
            self.send_error(404)
            return
        query = parse_qs(url.query, keep_blank_values=url.path == "/backtest")
        status = 200
        try:
            if url.path == "/backtest":
                return self.serve_backtest(query)
            elif url.path == "/review-demo":
                from review_cases import demo
                from review_panel import render, script
                with workflow("DR1 strategy replay", scope="dr1.replay"):
                    comparison = demo()
                content = layout("Strategy review demo",
                    '<p>This example uses fictional prices and requires no broker connection.</p>'
                    + render(comparison, demo=True) + script(), simulation=True)
            elif url.path == "/ibkr":
                content = layout("IBKR paper", ibkr_overview())
            elif url.path in ACCOUNT_PAGES:
                content = layout(ACCOUNT_PAGES[url.path], account_overview(url.path,
                    fill_token=query.get("fill_token", [None])[0], order_token=query.get("order_token", [None])[0]))
            elif url.path in SIMULATION_PAGES:
                content = layout(SIMULATION_PAGES[url.path], simulation_overview(
                    url.path.removeprefix("/simulation"), query.get("q", [None])[0]), simulation=True)
            elif "source" in query:
                content = page(query["source"][0], query.get("q", ["performance"])[0], query.get("symbol", [None])[0])
            else:
                content = scanner_page(query.get("signal", [None])[0], query.get("frame", ["all"])[0])
        except sqlite3.Error:
            self.send_error(503, "Candle store unavailable")
            return
        except ValueError as exc:
            self.send_error(400, str(exc))
            return
        self.send_html(status, content)


def dashboard_running(port):
    """Recognize the local dashboard without following redirects or loading broker data."""
    marker = b'<div id="learning-status" data-actions='
    try:
        with closing(HTTPConnection("127.0.0.1", port, timeout=2)) as connection:
            connection.request("GET", "/learning/status")
            with connection.getresponse() as response:
                return response.status == 200 and response.read(len(marker)) == marker
    except (OSError, HTTPException):
        return False


def main(argv=None):
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    port = parser.parse_args(argv).port
    try:
        server = DashboardServer(("127.0.0.1", port), Handler)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) == 10048:
            if dashboard_running(port):
                print(f"Dashboard already running at http://127.0.0.1:{port}/")
                print(f"Open Reinforcement learning at http://127.0.0.1:{port}/learning")
                return
            parser.exit(1, f"Port {port} is in use. Could not verify a running dashboard. "
                           "Choose another available port with --port.\n")
        parser.exit(1, f"Cannot start the dashboard on 127.0.0.1:{port}. {exc}\n")
    with server:
        print(f"Open http://127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    import sys

    # Lazy imports in the watchlist and replay views must use the running layout.
    sys.modules.setdefault("dashboard", sys.modules[__name__])
    main()
