"""Local assessment UI. Start the collector separately with python monitor.py."""
import html
import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.parse import urlencode
from agents import analyse, run
from signal_selection import RULES, configured_selection, market_selection
from weekly import completed_weeks
from benchmark import benchmark_chart
from planner import choose_report
from monitor import WATCHLIST
from paper import STARTING_CASH
from portfolio import load_account
from ibkr_dashboard import ibkr_overview
from alpaca_dashboard import alpaca_overview
from signal_chart import entry_label, event_label, price, session_date, signal_detail
from market_scan import ELIGIBLE, continuous_tail, primary_event, screen_params

DB = Path(__file__).with_name("market.sqlite3")
FIXTURE = [
    (104,107,102,104), (103,106,101,103), (104,108,102,106),
    (106,110,104,107), (106,108,103,104),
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


def latest_quote(symbol):
    """Prefer the newest timestamp and identify a fallback when the request failed."""
    from monitor import valid_symbol
    if not valid_symbol(symbol):
        raise ValueError("Invalid stock symbol")
    live = _feed_quote(symbol, int(time.monotonic() // 60))
    saved = None
    if DB.exists():
        with closing(sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_quotes'").fetchone():
                saved = db.execute("SELECT price,currency,quote_time FROM market_quotes WHERE symbol=?", (symbol,)).fetchone()
    if saved and (not live or saved[2] > live["quote_time"]):
        return dict(symbol=symbol, price=saved[0], currency=saved[1], quote_time=saved[2], source="saved")
    return dict(live, source="feed") if live else dict(symbol=symbol, source="unavailable")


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


def trade_date(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).date().isoformat() if isinstance(stamp, int) else stamp[:10]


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


def trade_history(history, title="Trade history", *, show_symbol=False):
    reasons = {"target": "Take profit (TP)", "stop": "Stop loss (SL)",
               "gap target": "Take profit (gap)", "gap stop": "Stop loss (gap)"}
    symbol_heading = "<th>Symbol</th>" if show_symbol else ""
    rows = []
    for t in reversed(history):
        symbol_cell = f'<td>{html.escape(t["symbol"])}</td>' if show_symbol else ""
        rows.append(f'<tr>{symbol_cell}<td>{trade_date(t["signal"])}</td><td>{trade_date(t["entry_time"])}</td>'
                    f'<td>{trade_date(t["exit_time"])}</td><td>{t["sessions_held"]}</td><td>{t["qty"]}</td>'
                    f'<td>{t["entry"]:,.2f}</td><td>{t["exit"]:,.2f}</td><td>{reasons[t["reason"]]}</td>'
                    f'<td>{t["pnl"]:+,.2f}</td><td>{t["realised_r"]:+.2f}R</td></tr>')
    table = (f"<table><caption>Latest exits first · prices and P&L in USD</caption>"
             f"<tr>{symbol_heading}<th>Placed</th><th>Entry date</th><th>Exit date</th><th>Sessions held</th><th>Shares</th><th>Entry</th><th>Exit</th>"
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
        return layout("Existing trades", account_overview("/trades", question))
    if source == "demo":
        symbol = "DEMO"
    label, records = candles(source, symbol)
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
    {' · '.join(f'<a href="/?source=live&symbol={ticker}">{ticker}</a>' for ticker in WATCHLIST)}</nav>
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


def simulation_overview(section="/trades", question=None):
    source = DB.as_uri() + "?mode=ro" if DB.exists() else ":memory:"
    with closing(sqlite3.connect(source, uri=True)) as db:
        db.execute("BEGIN")
        ledger = load_account(db)
    if section == "/orders":
        orders = sorted(ledger["pending"].items(), key=lambda item: (-item[1]["signal"], item[0]))
        return order_table(orders)
    if section == "/history":
        history = ledger["history"]
        pnl = sum(t["pnl"] for t in history)
        win = f'{ledger["win_rate_pct"]:.1f}%' if history else "-"
        return (f"<dl><div><dt>Closed trades</dt><dd>{len(history)}</dd></div>"
                f"<div><dt>Realised P&amp;L</dt><dd>${pnl:,.2f}</dd></div>"
                f"<div><dt>Win rate</dt><dd>{win}</dd></div></dl>"
                + trade_history(history, "Paper trade history", show_symbol=True))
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


ACCOUNT_PAGES = {"/orders": "Orders", "/trades": "Existing trades", "/history": "Historical trades"}
SIMULATION_PAGES = {"/simulation" + path: title for path, title in ACCOUNT_PAGES.items()}


def layout(title, body, *, simulation=False):
    styles = Path(__file__).with_name("portfolio.css").read_text(encoding="utf-8")
    refresh = '<meta http-equiv="refresh" content="60">'
    if title == "Market signals":
        refresh = f"<noscript>{refresh}</noscript>"
    broker_links = ()
    if title == "IBKR paper":
        broker_links += (("/ibkr", "IBKR paper"),)
    account_links = SIMULATION_PAGES if simulation else ACCOUNT_PAGES
    nav = "".join(f'<a href="{url}"' + (' aria-current="page"' if name == title else '')
                  + f'>{name}</a>' for url, name in (("/", "Market signals"), *account_links.items(), *broker_links))
    label = "Local simulation" if simulation else "Alpaca paper account"
    if title == "Market signals":
        label = ""
    elif title == "IBKR paper":
        label = "IBKR paper account"
    heading = f"Local simulation · {title}" if simulation else title
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">{refresh}
    <meta name="viewport" content="width=device-width"><title>{title} · DR1</title><style>{styles}
    header a[aria-current]{{color:white;text-decoration:underline;text-underline-offset:7px}}</style>
    <header><div><strong>DR1 Portfolio</strong><nav aria-label="Main navigation">{nav}</nav></div></header>
    <main><div class="page-heading"><h1>{heading}</h1>{f'<span>{label}</span>' if label else ''}</div>{body}</main></html>"""


def selection_notice(selection):
    return "" if selection.version == RULES.version or not selection.status else f"<p>{html.escape(selection.status)}</p>"


def scanner_page(selected=None):
    now = int(time.time())
    selection = market_selection()
    params = screen_params(now)
    cap_floor, price_floor, fresh_since = params
    screen_note = ""
    counts = {}
    matches = []
    worker = {}
    executions = []
    if DB.exists():
        with closing(sqlite3.connect(DB.as_uri()+"?mode=ro", uri=True)) as db:
            db.execute("BEGIN")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "worker_status" in tables:
                worker = dict(db.execute("SELECT name,value FROM worker_status"))
            if "alpaca_signal_orders" in tables:
                executions = db.execute("""SELECT symbol,state,detail,updated FROM alpaca_signal_orders
                    ORDER BY updated DESC,symbol LIMIT 20""").fetchall()
            columns = {col[1] for col in db.execute("PRAGMA table_info(daily_market_scan)")}
            if "screened_at" in columns:
                last_screen, = db.execute("SELECT max(screened_at) FROM daily_market_scan").fetchone()
                if last_screen is not None and last_screen < fresh_since:
                    # The list can display the last bulk screen while new orders require fresh data.
                    params = (cap_floor, price_floor, last_screen)
                    as_of = datetime.fromtimestamp(last_screen, timezone.utc).strftime("%d %b %Y at %H:%M UTC")
                    screen_note = f"<p>Saved shortlist · market screen updated {as_of}</p>"
            if "strategy" in columns:
                counts = dict(db.execute(f"""SELECT CASE WHEN strategy=? THEN state ELSE 'queued' END AS status,
                    count(*) FROM daily_market_scan WHERE {ELIGIBLE} GROUP BY status""", (selection.version, *params)))
                matches = db.execute(f"""SELECT symbol,bar,evidence,market_cap FROM daily_market_scan
                    WHERE {ELIGIBLE} AND strategy=? AND state='match' AND CAST(json_extract(evidence,'$.close') AS REAL) >= ?
                    ORDER BY bar DESC,symbol""", (*params, selection.version, price_floor)).fetchall()
            elif "screened_at" in columns:
                counts["queued"] = db.execute(f"SELECT count(*) FROM daily_market_scan WHERE {ELIGIBLE}", params).fetchone()[0]
    total = sum(counts.values())
    fresh = sum(now-bar < 7*86400 for _,bar,_,_ in matches)
    by_symbol = {s: (t,json.loads(data),cap) for s,t,data,cap in matches}
    missing_selection = selected is not None and selected not in by_symbol
    if selected not in by_symbol and matches:
        selected = matches[0][0]
    items = []
    for symbol, (bar, evidence, cap) in by_symbol.items():
        active = ' aria-current="true"' if symbol == selected else ''
        url = html.escape(urlencode({"signal":symbol}), quote=True)
        event = primary_event(evidence["events"])
        items.append(f'<a class="signal-row" data-symbol="{html.escape(symbol, quote=True)}" href="/?{url}"{active}>'
                     f'<strong>{html.escape(symbol)}</strong>'
                     f'<b>${price(float(event["price"]))}</b><small>{event_label(event)} · {session_date(bar)}</small>'
                     f'<small>${cap/1e9:,.2f}B cap</small></a>')
    if selected in by_symbol:
        stamp, evidence, _ = by_symbol[selected]
        detail = signal_detail(selected, stamp, evidence)
        if missing_selection:
            detail = f"<p role='status'>Signal unavailable. Showing {html.escape(selected)} from the shortlist.</p>" + detail
    elif selected:
        detail = '<section><h2>Signal unavailable</h2><p>This symbol is outside the current match list. Select another signal.</p></section>'
    else:
        detail = '<section><h2>No matching signals yet</h2><p>A stock chart will appear here when the scanner detects a setup.</p></section>'
    assessed = counts.get("match",0)+counts.get("clear",0)
    checked = total-counts.get("queued",0)
    health = []
    if worker.get("screen_error"):
        health.append("Market screen refresh failed: " + html.escape(worker["screen_error"]))
    if worker.get("heartbeat") and now-int(worker["heartbeat"]) > 180:
        health.append("Scanner has not reported progress for over three minutes. Check the monitor process.")
    execution_status = worker.get("execution_status") or ("Paper execution starting." if worker.get("paper_execution") == "enabled"
                                                         else "Paper submission disabled. Start monitor.py --submit-paper to enable it.")
    execution_rows = "".join(f"<tr><td>{html.escape(symbol)}</td><td>{html.escape(state)}</td>"
                             f"<td>{html.escape(detail)}</td></tr>" for symbol,state,detail,_ in executions)
    execution_panel = (f"<section><h2>Alpaca paper execution</h2><p>{html.escape(execution_status)}</p>"
                       "<p>Up to 1% planned risk per trade, 10% equity per position, five symbols and available cash. "
                       "Entries require 20-session average dollar volume of at least $10m and a fresh regular-session price.</p>"
                       + ("<table><thead><tr><th>Symbol</th><th>Status</th><th>Reason</th></tr></thead><tbody>"
                          + execution_rows + "</tbody></table>" if executions else "<p>No paper orders submitted yet.</p>")
                       + '<p><a href="/orders">View broker orders</a></p></section>')
    coverage = ""
    if worker.get("listed_count"):
        listed = int(worker["listed_count"])
        complete = int(worker.get("fundamentals_count", 0))
        coverage = (f"<p>{listed:,} exchange listings screened · {complete:,} with complete fundamentals · "
                    f"{listed-complete:,} without supported equity fundamentals.</p>")
    health_note = f"<p>{' · '.join(health)}</p>" if health else ""
    return layout("Market signals", f"""{screen_note}{selection_notice(selection)}{health_note}<div class="signal-workspace">
    <section class="signal-list"><h2>Weekly DR1 signals <span>{len(items)}</span></h2>
    <div class="signal-scroll">{''.join(items) or '<p>Awaiting matches.</p>'}</div></section>
    <div><div id="signal-status" role="status"></div><div id="setup">{quote_panel([selected] if selected in by_symbol else WATCHLIST)}{detail}</div></div></div>
    <details class="coverage"><summary>Market coverage · {checked:,} of {total:,} eligible listings checked</summary>
    {coverage}
    <p>{assessed:,} evaluated · {counts.get('unavailable',0):,} unavailable · {counts.get('insufficient',0):,} insufficient bars.
    {fresh} symbols with activity within the past week. Each setup requires a sideways base and a majority flush.
    The candle at the setup low must close below the LP. A later bullish formation must close back at or above the LP.</p></details>
    {execution_panel}
    {quote_script()}<script>{Path(__file__).with_name("signal_list.js").read_text(encoding="utf-8")}</script>""")


class Handler(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        self.log_message("portfolio request status=%s", code)

    def do_GET(self):
        url = urlsplit(self.path)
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
        if url.path not in ("/", "/ibkr", "/alpaca") and url.path not in ACCOUNT_PAGES and url.path not in SIMULATION_PAGES:
            self.send_error(404)
            return
        query = parse_qs(url.query)
        try:
            if url.path == "/ibkr":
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
                content = scanner_page(query.get("signal",[None])[0])
        except sqlite3.Error:
            self.send_error(503, "Candle store unavailable")
            return
        except ValueError as exc:
            self.send_error(400, str(exc))
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content.encode())


if __name__ == "__main__":
    print("Open http://127.0.0.1:8765", flush=True)
    ThreadingHTTPServer(("127.0.0.1", 8765), Handler).serve_forever()
