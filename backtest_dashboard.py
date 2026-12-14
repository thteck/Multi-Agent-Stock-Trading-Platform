"""Read-only DR1 backtests for US listings, watchlists and individual stocks."""
import csv
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date, datetime, timedelta, timezone
from functools import partial
from html import escape
from http.client import HTTPException
from itertools import islice
from time import monotonic
from urllib.parse import urlencode

import market_scan
from alpaca import AlpacaError
from alpaca_watchlist import SELECTOR_WATCHLISTS, WATCHLIST_NAME
from dr1 import REWARD_R
from evaluate_signals import download_daily_bars
from journal_view import chart, performance, share_count
from monitor import valid_symbol
from paper import STARTING_CASH
from review_cases import demo_bars
from risk_agent import RISK_FRACTION
from signal_selection import RULES, session_date
from strategy_review import BACKTEST_RISK, ENTRY_RULES, PortfolioBacktest, backtest
from watchlist_dashboard import watchlist_symbols


SCOPES = {"market": "All supported US listings", "dr1": f"{WATCHLIST_NAME} watchlist",
          "all": "Market signals · All",
          **SELECTOR_WATCHLISTS, "single": "Single stock"}


def _options(choices, selected):
    return "".join(f'<option value="{key}"' + (' selected' if key == selected else '')
                   + f'>{escape(label)}</option>' for key, label in choices.items())


def _form(scope, symbol, mode, start, end, latest):
    return f'''<section class="backtest-controls"><h2>Backtest settings</h2>
        <form action="/backtest" method="get">
        <label>Stocks<select name="scope">{_options(SCOPES, scope)}</select></label>
        <label>US stock ticker<input name="symbol" value="{escape(symbol)}" maxlength="8"
            placeholder="AAPL" autocapitalize="characters" spellcheck="false"></label>
        <label>Entry rule<select name="mode">{_options(ENTRY_RULES, mode)}</select></label>
        <label>Start date<input type="date" name="start" value="{escape(start)}" max="{latest}" required></label>
        <label>End date<input type="date" name="end" value="{escape(end)}" max="{latest}" required></label>
        <button type="submit">Run backtest</button></form>
        <p id="market-note"{'' if scope == 'market' else ' hidden'}>A full scan can take a while.
        It uses today’s US listing directories, which can omit delisted stocks.
        Only historical candles determine setups and fills.</p></section>''' + '''
        <script>
        const form = document.querySelector('.backtest-controls form');
        const {scope, symbol} = form.elements;
        const button = form.querySelector('button');
        function updateForm() {
            symbol.required = scope.value === 'single';
            symbol.disabled = symbol.closest('label').hidden = !symbol.required;
            document.getElementById('market-note').hidden = scope.value !== 'market';
            button.disabled = false;
            button.textContent = 'Run backtest';
        }
        scope.addEventListener('change', updateForm);
        window.addEventListener('pageshow', updateForm);
        form.addEventListener('formdata', event => {
            if (scope.value === 'market') event.formData.set('progress', '1');
        });
        form.addEventListener('submit', () => {
            button.disabled = true;
            button.textContent = 'Running…';
        });
        updateForm();
        </script>'''


def _outcome(ledger):
    from dashboard import pending_text

    if "positions" in ledger:
        return (f'Pending entries {len(ledger["pending"])} · '
                '<a href="#stocks">Results by stock</a> · <a href="#activity">Portfolio trades</a>')
    if ledger["position"]:
        position = ledger["position"]
        return (f'{share_count(position["qty"])} shares open · {_pattern(position)} · '
                f'Entry {position["entry_time"]} at ${position["entry"]:,.2f} · '
                f'Stop ${position["stop"]:,.2f} · Target ${position["target"]:,.2f} · '
                f'Unrealised P&amp;L ${ledger["unrealised"]:+,.2f}.')
    if ledger["pending"]:
        return _pattern(ledger["pending"]) + " ·" + pending_text(ledger)
    if ledger["history"]:
        return "The account ended in cash."
    if ledger["blocked"]:
        last = ledger["blocked"][-1]
        return (f'Latest unfilled entry · {escape(last.get("time", last["signal"]))} · '
                f'{escape(last["reason"])}.')
    if ledger["decisions"]:
        return escape(ledger["decisions"][-1]["reason"])
    return "No setup matched this entry rule during the selected period."


def _sharpe(ledger):
    return "N/A" if ledger["sharpe"] is None else f'{ledger["sharpe"]:,.2f}'


def _pattern(order):
    return escape(f'{order["frame"].title()} · {order["confirmation"]}')


def _exit_counts(ledger):
    history = ledger["history"]
    targets = sum(trade["reason"] in ("target", "gap target") for trade in history)
    stops = sum(trade["reason"] in ("stop", "gap stop") for trade in history)
    return targets, stops


def _open_positions(ledger):
    positions = ledger["positions"]
    heading = f'<h2>Open positions · {len(positions)}</h2>'
    if not positions:
        return heading + "<p>The portfolio ended in cash.</p>"
    rows = "".join(f'<tr><td>{escape(symbol)}</td><td>{share_count(position["qty"])}</td>'
                   f'<td>{_pattern(position)}</td><td>{position["entry"]:,.2f}</td>'
                   f'<td>{position["stop"]:,.2f}</td><td>{position["target"]:,.2f}</td>'
                   f'<td>{performance(position["unrealised"])}</td></tr>'
                   for symbol, position in sorted(positions.items()))
    return (heading + '<table><thead><tr><th>Ticker</th><th>Shares</th><th>Pattern</th>'
            '<th>Entry</th><th>Stop</th><th>Target</th><th>Open P&amp;L (USD)</th></tr></thead>'
            f'<tbody>{rows}</tbody><tfoot><tr><td colspan="6">Total</td>'
            f'<td>{performance(ledger["unrealised"])}</td></tr></tfoot></table>')


def _details(ledger):
    assumptions = f'''<p>Shares = ${BACKTEST_RISK:,.0f} ÷ (fill price − stop price). The risk budget stays
        fixed after wins and losses. The simulation allows fractional shares and skips entries
        when cash cannot cover the full position. Gaps settle at the stop or target price.</p>
        <p>Pre-period candles supply context only. Each session uses completed daily
        candles and weeks available by then. Breakout and pullback orders become trades only when
        filled on a later session. Stops and targets apply from the fill through the last session.
        When both exits are touched and their order is unknown, the simulator takes the stop.</p>
        <p>ROI includes open shares at the final close. Sharpe divides the mean daily return by its
        sample standard deviation and scales it by √252. Cash days count and the risk-free rate is 0%.
        Returns exclude commissions, slippage and dividends. The broker applies separate screening
        and intraday quote checks when submitting orders.</p>'''
    if "positions" not in ledger:
        return "<h2>Replay assumptions</h2>" + assumptions
    return f'''{_open_positions(ledger)}
        <details><summary>Replay assumptions</summary>
        <p>The portfolio uses Yahoo Finance daily prices. Earlier signals get
        priority, then ticker order. Sale proceeds become available the next session.</p>
        {assumptions}</details>'''


def _results(title, mode, ledger, stock_table=""):
    from dashboard import trade_history

    curve = ledger["equity_curve"]
    dates = [day for day, _ in curve]
    gains = [(equity / STARTING_CASH - 1) * 100 for _, equity in curve]
    reason = ""
    if ledger["sharpe"] is None:
        reason = ("Sharpe needs at least two sessions." if len(curve) < 2
                  else "Sharpe is undefined because daily returns had zero variability.")
    metrics = (("Return on investment (ROI)", performance(100 * ledger["roi"], "%")),
               ("Annualized Sharpe ratio", _sharpe(ledger)),
               ("Ending equity", f'${ledger["equity"]:,.2f}'),
               ("Trades filled", len(ledger["history"]) + ledger["open_count"]))
    cards = "".join(f"<div><dt>{name}</dt><dd>{value}</dd></div>" for name, value in metrics)
    portfolio = "positions" in ledger
    targets, stops = _exit_counts(ledger)
    skips = f' · Skipped for insufficient cash {ledger["cash_skips"]:,}' if ledger["cash_skips"] else ""
    return f'''<div class="backtest-heading"><h2>{escape(title)}</h2>
        <p>{ENTRY_RULES[mode]} · {dates[0]} to {dates[-1]} · {len(curve)} sessions</p>
        <p><strong>1R = ${BACKTEST_RISK:,.0f}</strong> ({RISK_FRACTION:.0%} of ${STARTING_CASH:,.0f} starting capital)
        · Stop −${BACKTEST_RISK:,.0f} (−1R) · Target +${BACKTEST_RISK * REWARD_R:,.0f} (+{REWARD_R}R)</p>
        <p>Closed trades {len(ledger["history"]):,} · Take profits {targets:,} · Stop losses {stops:,}
        · Realised {ledger["realised_r"]:+,.0f}R{skips}</p></div>
        <dl class="backtest-metrics">{cards}</dl>
        <p class="backtest-outcome">{_outcome(ledger)}{' ' + reason if reason else ''}</p>
        <div class="backtest-analysis">{chart("Cumulative return", dates, gains, "%")}
        <section class="backtest-details">{_details(ledger)}</section></div>
        {stock_table}
        {trade_history(ledger["history"], "Portfolio trades" if portfolio else "Simulated trades",
                       show_symbol=portfolio, show_setup=True)}'''


def _run_stock(symbol, *, start, end, mode, include_sessions=False):
    # Cover the 252-session daily lookback and the 52 completed weekly candles.
    warmup = date.fromordinal(max(1, start.toordinal() - 400))
    try:
        bars = download_daily_bars(symbol, warmup, end + timedelta(days=1))
    except (HTTPException, OSError, ValueError, ArithmeticError, LookupError, TypeError, AttributeError):
        return 503, f"Daily price history for {symbol} is unavailable. Check the ticker or retry."
    try:
        return 200, backtest(bars, start, end, mode, selection=RULES, include_sessions=include_sessions)
    except ValueError as exc:
        return 422, str(exc)
    except (ArithmeticError, OSError, TypeError, IndexError):
        return 422, f"Invalid daily price history for {symbol}."


def _scan_stocks(symbols, run):
    """Keep at most one history per worker in flight, including on browser disconnect."""
    remaining = iter(symbols)
    pending = {}
    with ThreadPoolExecutor(max_workers=market_scan.SCAN_WORKERS) as pool:
        while True:
            for symbol in islice(remaining, market_scan.SCAN_WORKERS - len(pending)):
                pending[pool.submit(run, symbol)] = symbol
            if not pending:
                return
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                yield pending.pop(future), future.result()


def _stock_row(symbol, result, fills, mode, start, end):
    params = urlencode(dict(scope="single", symbol=symbol, mode=mode, start=start, end=end))
    link = f'<a href="/backtest?{escape(params)}">{escape(symbol)}</a>'
    status = "Open" if result["open_count"] else "Closed"
    targets, stops = _exit_counts(result)
    return f'''<tr><td>{link}</td><td>{len(result["equity_curve"])}</td>
        <td>{status}</td><td>{fills}</td>
        <td>{targets}</td><td>{stops}</td>
        <td>{performance(result["realised_r"], "R")}</td>
        <td>{performance(result["equity"] - STARTING_CASH)}</td>
        <td>{performance(100 * result["roi"], "%")}</td><td>{_sharpe(result)}</td></tr>'''


def _stock_table(rows, fills):
    heading = '<article class="backtest-stocks" id="stocks"><h2>Results by stock</h2>'
    if not fills:
        return heading + '<p>No trades filled during the selected period.</p></article>'
    return f'''{heading}
        <div class="account-scroll" tabindex="0"><table><caption>{fills:,} {'trade' if fills == 1 else 'trades'} filled across independent tests.
        Only stocks with filled trades are shown. Each stock starts with ${STARTING_CASH:,.0f}.
        The shared portfolio skips any entry it cannot fund in full.
        Select a ticker to see its trades.</caption>
        <thead><tr><th>Ticker</th><th>Sessions</th><th>Status</th><th>Trades filled</th>
        <th>Take profits</th><th>Stop losses</th><th>Realised R</th>
        <th>P&amp;L (USD)</th><th>ROI</th><th>Annualized Sharpe</th></tr></thead>
        <tbody>{"".join(rows)}</tbody></table></div></article>'''


def backtest_page(query, *, progress=None):
    """Render market results on submission and a labelled offline example on first visit."""
    latest = datetime.now(timezone.utc).date() - timedelta(days=1)
    scope = query.get("scope", ["single" if "symbol" in query else "market"])[0]
    symbol = query.get("symbol", ["AAPL"])[0].strip().upper()
    mode = query.get("mode", ["combined"])[0]
    start_text = query.get("start", [(latest - timedelta(days=364)).isoformat()])[0]
    end_text = query.get("end", [latest.isoformat()])[0]
    form = _form(scope, symbol, mode, start_text, end_text, latest)
    if not query:
        bars = demo_bars()
        ledger = backtest(bars, session_date(bars[0][0]), session_date(bars[-1][0]), mode, selection=RULES)
        return 200, form + _results("Fictional example", mode, ledger)

    def message(status, detail):
        return status, (form + f'<section role="status"><p>{escape(detail)}</p>'
                        '<a href="/backtest">View the fictional example</a></section>')

    if scope not in SCOPES:
        return message(400, "Choose US listings, a watchlist or a single stock.")
    if scope == "single" and not valid_symbol(symbol):
        return message(400, "Enter a US stock ticker such as AAPL or BRK-B.")
    if mode not in ENTRY_RULES:
        return message(400, "Choose a supported DR1 entry rule.")
    try:
        start, end = date.fromisoformat(start_text), date.fromisoformat(end_text)
    except ValueError:
        return message(400, "Enter both dates in YYYY-MM-DD format.")
    if start > end or end > latest:
        return message(400, f"Choose dates in order, ending on or before {latest}.")
    run = partial(_run_stock, start=start, end=end, mode=mode, include_sessions=scope != "single")
    if scope == "single":
        status, result = run(symbol)
        if status != 200:
            return message(status, result)
        return 200, form + _results(f"{symbol} · Yahoo Finance daily prices", mode, result)

    label = SCOPES[scope]
    if scope == "market":
        # Listing identifiers only. Today's price, cap and signal screen would
        # select the historical universe using information from a later date.
        try:
            symbols = sorted(market_scan.universe())
        except (HTTPException, OSError, ValueError, LookupError, TypeError, AttributeError, csv.Error):
            return message(503, "Could not load the US listing directories. Check the connection or retry.")
    else:
        try:
            symbols, warning = watchlist_symbols(scope)
        except AlpacaError:
            return message(503, f"Could not load {label} from Alpaca. Check the connection or retry.")
        if warning:
            form += f'<p role="status">{escape(warning)}</p>'
    if not symbols:
        return message(422, f"{label} has no stocks to test. Choose another watchlist or a single stock.")

    portfolio = PortfolioBacktest()
    rows = {}
    tested = fills = error = 0
    if progress:
        progress(0, len(symbols))
    last_update = monotonic()
    for checked, (symbol, (status, result)) in enumerate(_scan_stocks(symbols, run), 1):
        if status == 200:
            portfolio.add(symbol, result)
            tested += 1
            stock_fills = len(result["history"]) + result["open_count"]
            if stock_fills:
                rows[symbol] = _stock_row(symbol, result, stock_fills, mode, start, end)
                fills += stock_fills
        else:
            error = max(error, status)
        if progress and (checked == len(symbols) or monotonic() - last_update >= 1):
            progress(checked, len(symbols))
            last_update = monotonic()
    if not tested:
        return message(error, "No stocks could be tested for this period. Check price history or retry.")
    table = _stock_table((rows[symbol] for symbol in symbols if symbol in rows), fills)
    count = f"{tested} of {len(symbols)} stocks" if len(symbols) > 1 else "1 stock"
    title = f"{label} portfolio · {count}"
    return 200, form + _results(title, mode, portfolio.replay(), table)
