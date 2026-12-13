"""Read-only DR1 backtests for watchlists and single stocks."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from functools import partial
from html import escape
from http.client import HTTPException
from urllib.parse import urlencode

from alpaca import AlpacaError
from alpaca_watchlist import SELECTOR_WATCHLISTS, WATCHLIST_NAME
from evaluate_signals import download_daily_bars
from journal_view import chart, performance
from market_scan import SCAN_WORKERS
from monitor import valid_symbol
from paper import STARTING_CASH
from review_cases import demo_bars
from risk_agent import RISK_FRACTION
from signal_selection import RULES, session_date
from strategy_review import ENTRY_RULES, backtest, portfolio_backtest
from watchlist_dashboard import watchlist_symbols


SCOPES = {"dr1": f"{WATCHLIST_NAME} watchlist", "all": "Market signals · All",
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
        <button type="submit">Run backtest</button></form></section>''' + '''
        <script>
        const form = document.querySelector('.backtest-controls form');
        const {scope, symbol} = form.elements;
        const button = form.querySelector('button');
        function updateForm() {
            symbol.required = scope.value === 'single';
            symbol.disabled = symbol.closest('label').hidden = !symbol.required;
            button.disabled = false;
            button.textContent = 'Run backtest';
        }
        scope.addEventListener('change', updateForm);
        window.addEventListener('pageshow', updateForm);
        form.addEventListener('submit', () => {
            button.disabled = true;
            button.textContent = 'Running…';
        });
        updateForm();
        </script>'''


def _outcome(ledger):
    from dashboard import pending_text

    if "positions" in ledger:
        return (f'Shared starting balance ${STARTING_CASH:,.0f} · Pending entries {len(ledger["pending"])} · '
                '<a href="#stocks">Results by stock</a> · <a href="#activity">Portfolio trades</a>')
    if ledger["position"]:
        return (f'{ledger["position"]["qty"]} shares open at the end of the period · '
                f'Unrealised P&amp;L ${ledger["unrealised"]:+,.2f}.')
    if ledger["pending"] or ledger["history"]:
        return "The account ended in cash." + pending_text(ledger)
    if ledger["blocked"]:
        last = ledger["blocked"][-1]
        return (f'Latest unfilled entry · {escape(last.get("time", last["signal"]))} · '
                f'{escape(last["reason"])}.')
    if ledger["decisions"]:
        return escape(ledger["decisions"][-1]["reason"])
    return "No setup matched this entry rule during the selected period."


def _sharpe(ledger):
    return "N/A" if ledger["sharpe"] is None else f'{ledger["sharpe"]:,.2f}'


def _open_positions(ledger):
    positions = ledger["positions"]
    heading = f'<h2>Open positions · {len(positions)}</h2>'
    if not positions:
        return heading + "<p>The portfolio ended in cash.</p>"
    rows = "".join(f'<tr><td>{escape(symbol)}</td><td>{position["qty"]:,}</td>'
                   f'<td>{performance(position["unrealised"])}</td></tr>'
                   for symbol, position in sorted(positions.items()))
    return (heading + '<table><thead><tr><th>Ticker</th><th>Shares</th><th>Open P&amp;L (USD)</th></tr></thead>'
            f'<tbody>{rows}</tbody><tfoot><tr><td colspan="2">Total</td>'
            f'<td>{performance(ledger["unrealised"])}</td></tr></tfoot></table>')


def _details(ledger):
    assumptions = f'''<p>The account starts with ${STARTING_CASH:,.0f} and risks up to {RISK_FRACTION:.0%}
        of equity per trade. Earlier candles establish setups. Breakout and pullback orders can fill
        from the session after confirmation. When both exits are touched and their order is unknown,
        the simulator takes the stop.</p>
        <p>ROI includes open shares at the final close. Sharpe divides the mean daily return by its
        sample standard deviation and scales it by √252. Cash days count and the risk-free rate is 0%.
        Returns exclude commissions, slippage and dividends. The broker applies separate screening
        and intraday quote checks when submitting orders.</p>'''
    if "positions" not in ledger:
        return "<h2>Replay assumptions</h2>" + assumptions
    return f'''{_open_positions(ledger)}
        <details><summary>Replay assumptions</summary>
        <p>The portfolio uses a fixed watchlist and Yahoo Finance daily prices. Earlier signals get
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
               ("Closed trades", len(ledger["history"])))
    cards = "".join(f"<div><dt>{name}</dt><dd>{value}</dd></div>" for name, value in metrics)
    portfolio = "positions" in ledger
    return f'''<div class="backtest-heading"><h2>{escape(title)}</h2>
        <p>{ENTRY_RULES[mode]} · {dates[0]} to {dates[-1]} · {len(curve)} sessions</p></div>
        <dl class="backtest-metrics">{cards}</dl>
        <p class="backtest-outcome">{_outcome(ledger)}{' ' + reason if reason else ''}</p>
        <div class="backtest-analysis">{chart("Cumulative return", dates, gains, "%")}
        <section class="backtest-details">{_details(ledger)}</section></div>
        {stock_table}
        {trade_history(ledger["history"], "Portfolio trades" if portfolio else "Simulated trades",
                       show_symbol=portfolio)}'''


def _run_stock(symbol, *, start, end, mode, include_sessions=False):
    # Cover the 252-session daily lookback and the 52 completed weekly candles.
    warmup = date.fromordinal(max(1, start.toordinal() - 400))
    try:
        bars = download_daily_bars(symbol, warmup, end + timedelta(days=1))
    except (HTTPException, OSError, ValueError, ArithmeticError, KeyError, TypeError, IndexError):
        return 503, f"Daily price history for {symbol} is unavailable. Check the ticker or retry."
    try:
        return 200, backtest(bars, start, end, mode, include_sessions=include_sessions)
    except ValueError as exc:
        return 422, str(exc)


def _stock_status(ledger):
    if ledger["position"]:
        return "Open"
    if ledger["pending"]:
        return "Pending"
    if ledger["history"]:
        return "Closed"
    if ledger["blocked"]:
        return "Unfilled"
    return "No trade"


def _stock_table(results, mode, start, end):
    rows = []
    for symbol, (status, result) in results.items():
        params = urlencode(dict(scope="single", symbol=symbol, mode=mode, start=start, end=end))
        link = f'<a href="/backtest?{escape(params)}">{escape(symbol)}</a>'
        if status != 200:
            rows.append(f'<tr><td>{link}</td><td colspan="6" class="backtest-error">Excluded · {escape(result)}</td></tr>')
            continue
        rows.append(f'''<tr><td>{link}</td><td>{len(result["equity_curve"])}</td>
            <td>{_stock_status(result)}</td><td>{len(result["history"])}</td>
            <td>{performance(result["equity"] - STARTING_CASH)}</td>
            <td>{performance(100 * result["roi"], "%")}</td><td>{_sharpe(result)}</td></tr>''')
    return f'''<article class="backtest-stocks" id="stocks"><h2>Results by stock</h2>
        <table><caption>Each stock is tested separately with ${STARTING_CASH:,.0f}. Select a ticker to see its trades.</caption>
        <thead><tr><th>Ticker</th><th>Sessions</th><th>Status</th><th>Closed trades</th>
        <th>P&amp;L (USD)</th><th>ROI</th><th>Annualized Sharpe</th></tr></thead>
        <tbody>{"".join(rows)}</tbody></table></article>'''


def backtest_page(query):
    """Render market results on submission and a labelled offline example on first visit."""
    latest = datetime.now(timezone.utc).date() - timedelta(days=1)
    scope = query.get("scope", ["single" if "symbol" in query else "dr1"])[0]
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
        return message(400, "Choose a watchlist or a single stock.")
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
    try:
        symbols, warning = watchlist_symbols(scope)
    except AlpacaError:
        return message(503, f"Could not load {label} from Alpaca. Check the connection or retry.")
    if warning:
        form += f'<p role="status">{escape(warning)}</p>'
    if not symbols:
        return message(422, f"{label} has no stocks to test. Choose another watchlist or a single stock.")

    with ThreadPoolExecutor(max_workers=SCAN_WORKERS) as pool:
        results = dict(zip(symbols, pool.map(run, symbols)))
    stocks = {s: result for s, (status, result) in results.items() if status == 200}
    table = _stock_table(results, mode, start, end)
    if not stocks:
        status = max(code for code, _ in results.values())
        return status, form + '<p role="status">No stocks could be tested for this period.</p>' + table
    count = f"{len(stocks)} of {len(symbols)} stocks" if len(symbols) > 1 else "1 stock"
    title = f"{label} portfolio · {count}"
    return 200, form + _results(title, mode, portfolio_backtest(stocks), table)
