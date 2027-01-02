"""Read-only DR1 backtests for US listings, watchlists and individual stocks."""
import csv
import sqlite3
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import date, datetime, timedelta, timezone
from functools import partial
from html import escape
from http.client import HTTPException
from itertools import islice
from time import monotonic
from urllib.parse import urlencode

import learning
import market_scan
from alpaca import AlpacaError
from alpaca_watchlist import SELECTOR_WATCHLISTS, WATCHLIST_NAME
from dr1 import REWARD_R
from evaluate_signals import download_daily_bars
from journal_view import chart, performance, share_count
from learning_experiment import action_for
from learning_replay import sparse_sessions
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


def _default_start(end):
    """Count back ten calendar years from the day after the inclusive end."""
    until = end + timedelta(days=1)
    if until.year <= 10:
        return date.min
    if until.month == 2 and until.day == 29:
        until = until.replace(day=28)
    return until.replace(year=until.year - 10)


def _options(choices, selected):
    return "".join(f'<option value="{key}"' + (' selected' if key == selected else '')
                   + f'>{escape(label)}</option>' for key, label in choices.items())


def _form(scope, symbol, choice, start, end, latest, choices, notice):
    return f'''<section class="backtest-controls"><h2>Backtest settings</h2>
        <form action="/backtest" method="get">
        <label>Stocks<select name="scope">{_options(SCOPES, scope)}</select></label>
        <label>US stock ticker<input name="symbol" value="{escape(symbol)}" maxlength="8"
            placeholder="AAPL" autocapitalize="characters" spellcheck="false"></label>
        <label>Backtesting model<select name="mode">{_options(choices, choice)}</select></label>
        <label>Start date<input type="date" name="start" value="{escape(start)}" max="{latest}" required></label>
        <label>End date<input type="date" name="end" value="{escape(end)}" max="{latest}" required></label>
        <button type="submit">Run backtest</button></form>
        {notice}
        <p id="market-note"{'' if scope == 'market' else ' hidden'}>A full scan can take a while.
        It uses today’s US listing directories, which can omit delisted stocks.
        Newer listings may have less history than the selected range.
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
                f'Stop ${position.get("active_stop", position["stop"]):,.2f} · Target ${position["target"]:,.2f} · '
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
                   f'<td>{position.get("active_stop", position["stop"]):,.2f}</td><td>{position["target"]:,.2f}</td>'
                   f'<td>{performance(position["unrealised"])}</td></tr>'
                   for symbol, position in sorted(positions.items()))
    return (heading + '<table><thead><tr><th>Ticker</th><th>Shares</th><th>Pattern</th>'
            '<th>Entry</th><th>Stop</th><th>Target</th><th>Open P&amp;L (USD)</th></tr></thead>'
            f'<tbody>{rows}</tbody><tfoot><tr><td colspan="6">Total</td>'
            f'<td>{performance(ledger["unrealised"])}</td></tr></tfoot></table>')


def _details(ledger, model):
    risk = "the selected risk budget" if model else f"${BACKTEST_RISK:,.0f}"
    execution = model["model"].get("execution") if model else None
    gaps = "Gaps settle at the stop or target price."
    friction = "Slippage and dividends are excluded."
    if execution:
        gaps = "Stops gapped through settle at the open. Targets settle at their limit."
        friction = (f'Costs include {execution["slippage_bps"]:g} bps of slippage per side. '
                    f'Open and pending orders use at most {execution["max_positions"]} slots and '
                    f'{execution["max_open_risk"]:.1%} of equity in planned risk at order placement. '
                    'Dividends are excluded.')
    if execution and execution.get("research"):
        friction += (" Same-day signals are screened and ranked before orders reserve portfolio risk. "
                     "Policy exits and raised stops take effect from the next session. "
                     "Sizing and realised R use the original stop.")
    costs = ("P&amp;L and returns include simulated fees. Realised R measures the price move before fees."
             if model else "Returns exclude commissions.")
    assumptions = f'''<p>Shares = {risk} ÷ (fill price − stop price).
        The simulation allows fractional shares and skips entries
        when cash cannot cover the full position. {gaps}</p>
        <p>Pre-period candles supply context only. Each session uses completed daily
        candles and weeks available by then. Breakout and pullback orders become trades only when
        filled on a later session. Stops and targets apply from the fill through the last session.
        When both exits are touched and their order is unknown, the simulator takes the stop.</p>
        <p>ROI includes open shares at the final close. Sharpe divides the mean daily return by its
        sample standard deviation and scales it by √252. Cash days count and the risk-free rate is 0%.
        {costs} {friction} The broker applies separate screening
        and intraday quote checks when submitting orders.</p>'''
    if "positions" not in ledger:
        return "<h2>Replay assumptions</h2>" + assumptions
    return f'''{_open_positions(ledger)}
        <details><summary>Replay assumptions</summary>
        <p>The portfolio uses Yahoo Finance daily prices. Earlier signals get
        priority, then ticker order. Sale proceeds become available the next session.</p>
        {assumptions}</details>'''


def _terms(model, ledger):
    if not model:
        return (f'<strong>1R = ${BACKTEST_RISK:,.0f}</strong> ({RISK_FRACTION:.0%} of ${STARTING_CASH:,.0f} starting capital)'
                f' · Stop −${BACKTEST_RISK:,.0f} (−1R) · Target +${BACKTEST_RISK * REWARD_R:,.0f} (+{REWARD_R}R)')
    policy = model["model"]
    if policy["method"] in ("RL", "PPO", "Hierarchical", "Ensemble"):
        sizes = "$250, $500 or $1,000" if policy.get("execution") else "$500 or $1,000"
        terms = f'Skip or risk {sizes} · Targets from 1R to 3R'
    else:
        risk = policy["risk"] if policy["method"] == "Fixed" else policy["size"]
        target = policy["target_r"] if policy["method"] == "Fixed" else policy["target"]
        terms = f'Risk ${float(BACKTEST_RISK) * risk:,.0f} · Target {target:g}R'
    cycle = f' · Cycle {model["cycle"]}' if model["cycle"] else ""
    total_bps = model["cost_bps"] + policy.get("execution", {}).get("slippage_bps", 0)
    cost_label = "Costs" if policy.get("execution") else "Fees"
    return (f'<strong>{escape(model["method"])} · Run {model["run_id"]}{cycle}</strong>'
            f' · {terms} · {total_bps:g} bps per side · {cost_label} ${ledger["fees"]:,.2f}')


def _results(title, mode, ledger, stock_table="", *, model=None):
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
    realised = format(ledger["realised_r"], "+,.2f" if model else "+,.0f")
    skips = f' · Skipped for insufficient cash {ledger["cash_skips"]:,}' if ledger["cash_skips"] else ""
    if ledger.get("risk_skips"):
        skips += f' · Blocked by portfolio limits {ledger["risk_skips"]:,}'
    if ledger.get("screen_skips"):
        skips += f' · Screened out {ledger["screen_skips"]:,}'
    if ledger.get("exit_actions"):
        skips += f' · Policy exits {sum(t["reason"] == "policy exit" for t in ledger["history"]):,}'
    return f'''<div class="backtest-heading"><h2>{escape(title)}</h2>
        <p>{ENTRY_RULES[mode]} · {dates[0]} to {dates[-1]} · {len(curve)} sessions</p>
        <p>{_terms(model, ledger)}</p>
        <p>Closed trades {len(ledger["history"]):,} · Take profits {targets:,} · Stop losses {stops:,}
        · Realised {realised}R{skips}</p></div>
        <dl class="backtest-metrics">{cards}</dl>
        <p class="backtest-outcome">{_outcome(ledger)}{' ' + reason if reason else ''}</p>
        <div class="backtest-analysis">{chart("Cumulative return", dates, gains, "%")}
        <section class="backtest-details">{_details(ledger, model)}</section></div>
        {stock_table}
        {trade_history(ledger["history"], "Portfolio trades" if portfolio else "Simulated trades",
                       show_symbol=portfolio, show_setup=True)}'''


def _run_stock(symbol, *, start, end, mode, include_sessions=False, policy=None, cost_bps=0):
    # Cover the 252-session daily lookback and the 52 completed weekly candles.
    warmup = date.fromordinal(max(1, start.toordinal() - 400))
    try:
        bars = download_daily_bars(symbol, warmup, end + timedelta(days=1))
    except (HTTPException, OSError, ValueError, ArithmeticError, LookupError, TypeError, AttributeError):
        return 503, f"Daily price history for {symbol} is unavailable. Check the ticker or retry."
    try:
        return 200, backtest(bars, start, end, mode, selection=RULES, include_sessions=include_sessions,
                             symbol=symbol, policy=policy, cost_bps=cost_bps)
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
    # Pin one tested checkpoint throughout the request, including all download workers.
    notice = ""
    try:
        active = learning.backtest_model()
    except (sqlite3.Error, OSError, ValueError):
        active = None
        notice = '<p role="status">The learning archive is unavailable. Only original DR1 rules are available.</p>'
    choices = ENTRY_RULES
    default = "combined"
    if active:
        default = f'tested-{active["run_id"]}'
        rule = ENTRY_RULES[active["entry_rule"]]
        stocks = "1 stock" if active["symbols"] == 1 else f'{active["symbols"]:,} stocks'
        choices = {default: f'{active["method"]} · {rule} (tested)', **ENTRY_RULES}
        notice = (f'<p class="backtest-model"><strong>Default model · Run {active["run_id"]}</strong>'
                  f' · {escape(active["method"])} · {rule} · Test Sharpe {active["sharpe"]:.3f}'
                  f' · {escape(active["source"])} · {stocks}'
                  f' · {escape(active["test_start"])} to {escape(active["end"])}'
                  ' · <a href="/learning">Learning results</a></p>')
    choice = query.get("mode", [default])[0]
    model = active if choice == default else None
    mode = model["entry_rule"] if model else choice
    settings = dict(policy=action_for(model["model"]), cost_bps=model["cost_bps"]) if model else {}
    if model:
        settings["policy"].context_root = learning.ROOT
    start_text = query.get("start", [""])[0]
    end_text = query.get("end", [latest.isoformat()])[0]
    try:
        end = date.fromisoformat(end_text)
        if "start" not in query:
            start_text = _default_start(min(end, latest)).isoformat()
        start = date.fromisoformat(start_text)
    except ValueError:
        start = None
    form = _form(scope, symbol, choice, start_text, end_text, latest, choices, notice)
    if not query:
        bars = demo_bars()
        ledger = backtest(bars, session_date(bars[0][0]), session_date(bars[-1][0]), mode,
                          selection=RULES, symbol="DEMO", **settings)
        return 200, form + _results("Fictional example", mode, ledger, model=model)

    def message(status, detail):
        return status, (form + f'<section role="status"><p>{escape(detail)}</p>'
                        '<a href="/backtest">View the fictional example</a></section>')

    if scope not in SCOPES:
        return message(400, "Choose US listings, a watchlist or a single stock.")
    if scope == "single" and not valid_symbol(symbol):
        return message(400, "Enter a US stock ticker such as AAPL or BRK-B.")
    if choice not in choices:
        if choice.startswith("tested-"):
            return message(409, "The tested model has changed or is unavailable. Select a model and run again.")
        return message(400, "Choose a supported DR1 entry rule.")
    if start is None:
        return message(400, "Enter both dates in YYYY-MM-DD format.")
    if start > end or end > latest:
        return message(400, f"Choose dates in order, ending on or before {latest}.")
    run = partial(_run_stock, start=start, end=end, mode=mode, include_sessions=scope != "single", **settings)
    if scope == "single":
        status, result = run(symbol)
        if status != 200:
            return message(status, result)
        return 200, form + _results(f"{symbol} · Yahoo Finance daily prices", mode, result, model=model)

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

    portfolio = PortfolioBacktest(**settings)
    rows = {}
    tested = fills = error = 0
    if progress:
        progress(0, len(symbols))
    last_update = monotonic()
    for checked, (symbol, (status, result)) in enumerate(_scan_stocks(symbols, run), 1):
        if status == 200:
            if scope == "market" and not model:
                # Keep cash days for Sharpe, but only store candles that could affect a bracket.
                # Tested models already do this in PortfolioBacktest.add.
                for day, _ in result["equity_curve"]:
                    portfolio.days.setdefault(day, [])
                result["sessions"] = sparse_sessions(result["sessions"])
            portfolio.add(symbol, result)
            tested += 1
            stock_fills = len(result["history"]) + result["open_count"]
            if stock_fills:
                rows[symbol] = _stock_row(symbol, result, stock_fills, choice, start, end)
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
    return 200, form + _results(title, mode, portfolio.replay(), table, model=model)
