"""Local assessment UI. Start the collector separately with python monitor.py."""
import html
import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from agents import run
from planner import choose_report
from monitor import WATCHLIST

DB = Path(__file__).with_name("market.sqlite3")
FIXTURE = [(100,102,99,101)] * 5 + [(100,102,98,101),(100,102,99,101),(101,105,100,104)]


def portfolio_panel(ledger):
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
    pending = " A confirmed signal awaits the next bar." if ledger["pending"] else ""
    trades = "".join(
        f'<tr><td>{t["exit_time"][11:16]}</td><td>{t["qty"]}</td><td>{t["entry"]:,.2f}</td>'
        f'<td>{t["exit"]:,.2f}</td><td>{t["reason"]}</td><td>{t["pnl"]:+,.2f}</td>'
        f'<td>{t["realised_r"]:+.2f}R</td></tr>' for t in reversed(history))
    table = (f"<table><caption>Latest exits first · prices and P&L in USD</caption>"
             "<tr><th>Exit UTC</th><th>Shares</th><th>Entry</th><th>Exit</th>"
             f"<th>Reason</th><th>P&L</th><th>Realised R</th></tr>{trades}</table>"
             if history else "<p>No trades have closed in this replay.</p>")
    return f"<dl>{cards}</dl><article><h2>Position</h2>{exposure}{pending}<h2>Trade history</h2>{table}</article>"


def candles(source, symbol="AAPL"):
    if symbol not in WATCHLIST:
        raise ValueError("Unknown US equity")
    if source == "demo":
        return "Synthetic walkthrough", [(i*60, *bar) for i, bar in enumerate(FIXTURE)]
    if source != "live":
        raise ValueError("Unknown dataset")
    with closing(sqlite3.connect(DB.as_uri()+"?mode=ro", uri=True)) as db:
        records = db.execute("SELECT time,open,high,low,close FROM candles WHERE symbol=? ORDER BY time DESC LIMIT 300", (symbol,)).fetchall()[::-1]
    if not records:
        raise ValueError("No stock candles. Start the collector for this symbol.")
    # US regular trading hours fall within one UTC calendar date.
    records = [bar for bar in records if bar[0] // 86400 == records[-1][0] // 86400]
    if any(b[0]-a[0] != 60 for a,b in zip(records, records[1:])):
        raise ValueError("Missing candle in replay window. Simulation paused.")
    fresh = time.time()-records[-1][0]-60 < 120
    mode = "Current session replay" if fresh else "Historical session replay · feed outside freshness window"
    return f"{symbol} · {mode}", records


def page(source, question, symbol="AAPL"):
    label, records = candles(source, symbol)
    rows = [dict(time=datetime.fromtimestamp(t, timezone.utc).isoformat(),
                 open=str(o),high=str(h),low=str(l),close=str(c)) for t,o,h,l,c in records]
    route = "explicit report selection"
    if question not in ("performance", "exposure"):
        question, route = choose_report(question)
    result = run(rows, question)
    result["routing"] = route
    evidence = html.escape(json.dumps(result, indent=2, default=str))
    return f"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width">
    <title>Paper portfolio</title><style>body{{font:18px system-ui;background:#f1f5f4;color:#19342e;max-width:960px;margin:5vh auto;padding:20px}}a{{color:#075e51}} nav,article{{padding:20px;background:white;border-radius:12px;margin:12px 0}}pre{{overflow:auto;font:14px monospace}}</style>
    <style>dl{{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:8px}}dl div{{background:#163e36;color:white;padding:14px;border-radius:8px}}dt,caption{{font-size:14px}}dd{{margin:6px 0 0;font-size:22px}}article{{overflow:auto}}table{{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}}th,td{{padding:8px;text-align:left;border-bottom:1px solid #cedbd5}}caption{{text-align:left;margin-bottom:8px}}</style>
    <h1>U.S. stock paper portfolio</h1><nav><a href="/?source=demo">Synthetic walkthrough</a> ·
    {' · '.join(f'<a href="/?source=live&symbol={ticker}">{ticker}</a>' for ticker in WATCHLIST)}</nav>
    <section id="market"><h2>{label}</h2><p>Latest bar opened {rows[-1]['time']} · Close USD {float(rows[-1]['close']):,.2f}</p>
    {portfolio_panel(result["ledger"])}</section><article>
    <p><a href="/?source={source}&symbol={symbol}&q=exposure">Current exposure</a> · <a href="/?source={source}&symbol={symbol}&q=performance">Trade performance</a></p>
    <form><input type="hidden" name="symbol" value="{symbol}"><input type="hidden" name="source" value="{source}"><label>Ask about this portfolio <input name="q" maxlength="240"></label><button>Analyse</button></form>
    <strong id="report">{result['explanation']}</strong></article>
    <details><summary>Signal evidence and trade ledger</summary><pre id="evidence">{evidence}</pre></details>
    <p>Starting equity USD 100,000 · simulated fills before costs.</p>
    <p id="refresh" role="status"></p>
    {refresh_script(question) if source == "live" else ''}</html>"""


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


def scanner_page():
    now = int(time.time())
    counts = {}
    matches = []
    if DB.exists():
        with closing(sqlite3.connect(DB.as_uri()+"?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='market_scan'").fetchone():
                db.execute("BEGIN")
                counts = dict(db.execute("SELECT state,count(*) FROM market_scan GROUP BY state"))
                matches = db.execute("SELECT symbol,bar,evidence FROM market_scan WHERE state='match' ORDER BY bar DESC,symbol").fetchall()
    total = sum(counts.values())
    fresh = sum(now-bar-60 < 120 for _,bar,_ in matches)
    rows = []
    for symbol, bar, payload in matches:
        evidence = json.loads(payload)
        status = "Fresh" if now-bar-60 < 120 else "Historical"
        stamp = datetime.fromtimestamp(bar+60, timezone.utc).strftime("%b %d %H:%M")
        rows.append(f"<tr><td>{html.escape(symbol)}</td><td>{status}</td><td>{stamp}</td>"
                    f"<td>{float(evidence['close']):.2f}</td><td>{float(evidence['support']):.2f}</td>"
                    f"<td>{float(evidence['stop']):.2f}</td></tr>")
    assessed = counts.get("match",0)+counts.get("clear",0)
    return f"""<!doctype html><html lang="en"><meta charset="utf-8"><meta http-equiv="refresh" content="60">
    <meta name="viewport" content="width=device-width"><title>U.S. market scanner</title>
    <style>body{{font:17px system-ui;color:#19342e;background:#f1f5f4;max-width:960px;margin:5vh auto;padding:18px}}
    section{{background:white;padding:20px;border-radius:12px;overflow:auto}}td,th{{padding:8px;text-align:left}}a{{color:#075e51}}</style>
    <h1>U.S. market scanner</h1><p>{total:,} eligible listings · {assessed:,} evaluated on their latest check ·
    {counts.get('queued',0):,} awaiting first check · {counts.get('unavailable',0):,} unavailable ·
    {counts.get('insufficient',0):,} insufficient bars</p>
    <section><h2>{fresh} fresh setup matches</h2><p>Latest completed candle per stock. A bullish close reclaims the prior five-minute low after trading below it. Sorted by candle time.</p>
    {'<table><tr><th>Stock</th><th>Status</th><th>Close UTC</th><th>Price</th><th>Prior low</th><th>Signal low</th></tr>'+''.join(rows)+'</table>' if rows else '<p>No matching setups in the available scan results.</p>'}</section>
    <p>Coverage rotates through the listing directory. A result becomes historical two minutes after its candle closes.
    This page refreshes every minute.</p><a href="/?source=demo">Open the paper-trade walkthrough</a></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        self.log_message("portfolio request status=%s", code)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path != "/":
            self.send_error(404)
            return
        query = parse_qs(url.query)
        try:
            content = (scanner_page() if "source" not in query else
                       page(query["source"][0], query.get("q", ["performance"])[0], query.get("symbol", ["AAPL"])[0]))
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
