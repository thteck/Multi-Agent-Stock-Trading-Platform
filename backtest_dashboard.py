"""Read-only, single-stock DR1 backtesting page."""
from datetime import date, datetime, timedelta, timezone
from html import escape
from http.client import HTTPException

from evaluate_signals import download_daily_bars
from journal_view import chart, performance
from monitor import valid_symbol
from paper import STARTING_CASH
from review_cases import demo_bars
from risk_agent import RISK_FRACTION
from signal_selection import RULES, session_date
from strategy_review import ENTRY_RULES, backtest


def _form(symbol, mode, start, end, latest):
    options = "".join(f'<option value="{key}"' + (' selected' if key == mode else '')
                      + f'>{label}</option>' for key, label in ENTRY_RULES.items())
    return f'''<section class="backtest-controls"><h2>Test a stock</h2>
        <form action="/backtest" method="get">
        <label>US stock ticker<input name="symbol" value="{escape(symbol)}" maxlength="8"
            placeholder="AAPL" required autocapitalize="characters" spellcheck="false"></label>
        <label>Entry rule<select name="mode">{options}</select></label>
        <label>Start date<input type="date" name="start" value="{escape(start)}" max="{latest}" required></label>
        <label>End date<input type="date" name="end" value="{escape(end)}" max="{latest}" required></label>
        <button type="submit">Run backtest</button></form></section>'''


def _results(title, mode, ledger):
    from dashboard import pending_text, trade_history

    curve = ledger["equity_curve"]
    dates = [day for day, _ in curve]
    gains = [(equity / STARTING_CASH - 1) * 100 for _, equity in curve]
    sharpe = ledger["sharpe"]
    reason = ""
    if sharpe is None:
        reason = ("Sharpe needs at least two sessions." if len(curve) < 2
                  else "Sharpe is undefined because daily returns had zero variability.")
    metrics = (("Return on investment (ROI)", performance(100 * ledger["roi"], "%")),
               ("Annualized Sharpe ratio", "N/A" if sharpe is None else f"{sharpe:,.2f}"),
               ("Ending equity", f'${ledger["equity"]:,.2f}'),
               ("Closed trades", len(ledger["history"])))
    cards = "".join(f"<div><dt>{name}</dt><dd>{value}</dd></div>" for name, value in metrics)
    position = ledger["position"]
    if position:
        holding = (f'{position["qty"]} shares open at the end of the period · '
                   f'Unrealised P&amp;L ${ledger["unrealised"]:+,.2f}.')
    elif ledger["pending"] or ledger["history"]:
        holding = "The account ended in cash." + pending_text(ledger)
    elif ledger["blocked"]:
        last = ledger["blocked"][-1]
        holding = (f'Latest unfilled entry · {escape(last.get("time", last["signal"]))} · '
                   f'{escape(last["reason"])}.')
    elif ledger["decisions"]:
        holding = escape(ledger["decisions"][-1]["reason"])
    else:
        holding = "No setup matched this entry rule during the selected period."
    return f'''<div class="backtest-heading"><h2>{escape(title)}</h2>
        <p>{ENTRY_RULES[mode]} · {dates[0]} to {dates[-1]} · {len(curve)} sessions</p></div>
        <dl class="backtest-metrics">{cards}</dl>
        <p class="backtest-outcome">{holding}{' ' + reason if reason else ''}</p>
        <div class="backtest-analysis">{chart("Cumulative return", dates, gains, "%")}
        <section class="backtest-details"><h2>Replay assumptions</h2>
        <p>The account starts with ${STARTING_CASH:,.0f} and risks up to {RISK_FRACTION:.0%} of equity
        per trade. Earlier candles establish setups. Breakout and pullback orders can fill from
        the session after confirmation. When both exits are touched and their order is unknown,
        the simulator takes the stop.</p>
        <p>ROI includes open shares at the final close. Sharpe divides the mean daily return by its
        sample standard deviation and scales it by √252. Cash days count and the risk-free rate is 0%.
        Returns exclude commissions, slippage and dividends. The broker applies separate screening
        and intraday quote checks when submitting orders.</p></section></div>
        {trade_history(ledger["history"], "Simulated trades")}'''


def backtest_page(query):
    """Render market results on submission and a labelled offline example on first visit."""
    latest = datetime.now(timezone.utc).date() - timedelta(days=1)
    symbol = query.get("symbol", ["AAPL"])[0].strip().upper()
    mode = query.get("mode", ["combined"])[0]
    start_text = query.get("start", [(latest - timedelta(days=364)).isoformat()])[0]
    end_text = query.get("end", [latest.isoformat()])[0]
    form = _form(symbol, mode, start_text, end_text, latest)
    if not query:
        bars = demo_bars()
        ledger = backtest(bars, session_date(bars[0][0]), session_date(bars[-1][0]), mode, selection=RULES)
        return 200, form + _results("Fictional example", mode, ledger)

    def message(status, detail):
        return status, (form + f'<section role="status"><p>{escape(detail)}</p>'
                        '<a href="/backtest">View the fictional example</a></section>')

    if not valid_symbol(symbol):
        return message(400, "Enter a US stock ticker such as AAPL or BRK-B.")
    if mode not in ENTRY_RULES:
        return message(400, "Choose a supported DR1 entry rule.")
    try:
        start, end = date.fromisoformat(start_text), date.fromisoformat(end_text)
    except ValueError:
        return message(400, "Enter both dates in YYYY-MM-DD format.")
    if start > end or end > latest:
        return message(400, f"Choose dates in order, ending on or before {latest}.")
    # Cover the 252-session daily lookback and the 52 completed weekly candles.
    warmup = date.fromordinal(max(1, start.toordinal() - 400))
    try:
        bars = download_daily_bars(symbol, warmup, end + timedelta(days=1))
    except (HTTPException, OSError, ValueError, ArithmeticError, KeyError, TypeError, IndexError):
        return message(503, f"Daily price history for {symbol} is unavailable. Check the ticker or retry.")
    try:
        ledger = backtest(bars, start, end, mode)
    except ValueError as exc:
        return message(422, str(exc))
    return 200, form + _results(f"{symbol} · Yahoo Finance daily prices", mode, ledger)
