"""Render Alpaca paper-account pages using broker values and execution records."""
import html
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from alpaca import AlpacaError, load_history, load_orders, load_snapshot
from journal_view import journal
from langfuse_trace import observe, workflow
from risk_agent import FIXED_RISK, MAX_POSITIONS, RISK_FRACTION, STARTING_CASH, RiskAgent
from trade_journal import broker_journal, broker_open_risk


def text(value):
    return html.escape(str(value), quote=True) if value is not None else "—"


def amount(value):
    """Group broker decimals without rounding fractional quantities or prices."""
    if value is None or value == "":
        return "—"
    try:
        number = Decimal(str(value))
        if not number.is_finite() or abs(number.adjusted()) > 100:
            return "—"
        return text(format(number, ",f"))
    except (InvalidOperation, ValueError):
        return text(value)


def money(value):
    if value is None or value == "":
        return "—"
    try:
        number = Decimal(str(value))
        if not number.is_finite() or abs(number.adjusted()) > 100:
            return "—"
        return text(format(number, ",.2f") if number.as_tuple().exponent >= -2 else format(number, ",f"))
    except (InvalidOperation, ValueError):
        return text(value)


def timestamp(value):
    if not value:
        return "—"
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return text(value)
        formatted = parsed.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        return f'<time datetime="{text(value)}">{formatted}</time>'
    except (ValueError, TypeError, OverflowError):
        return text(value)


def table(anchor, title, records, columns, empty, caption, *, action="", pagination=""):
    """Columns are (field, label, HTML-safe formatter)."""
    heading = (f'<article id="{anchor}" class="account-table">'
               f'<div class="account-table-heading"><h2>{text(title)}</h2>{action}</div>')
    if not records:
        return heading + f"<p>{text(empty)}</p>{pagination}</article>"
    headers = "".join(f"<th scope='col'>{text(label)}</th>" for _, label, _ in columns)
    rows = "".join("<tr>" + "".join(f"<td>{formatter(row.get(key))}</td>" for key, _, formatter in columns)
                   + "</tr>" for row in records)
    return (heading + f'<p id="{anchor}-note" class="journal-meta">{text(caption)}</p>'
            f'<div class="account-scroll" role="region" aria-label="{text(title)}" tabindex="0">'
            f'<table aria-label="{text(title)}" aria-describedby="{anchor}-note"><thead><tr>{headers}</tr></thead>'
            f"<tbody>{rows}</tbody></table></div>{pagination}</article>")


def identity(snapshot, fetched_at):
    account = snapshot["account"]
    return (f"Alpaca paper account {text(account.get('account_number') or account['id'])} · "
            f"{text(account.get('status'))} · Updated {timestamp(fetched_at)}")


def balances(account):
    currency = text(account["currency"])
    metrics = (("Account equity", "equity"), ("Cash balance", "cash"),
               ("Buying power", "buying_power"), ("Previous close equity", "last_equity"),
               ("Long market value", "long_market_value"), ("Short market value", "short_market_value"))
    body = f'<section class="account-balances"><h2>Account balances · {currency}</h2><dl>'
    body += "".join(f"<div><dt>{label}</dt><dd>{money(account.get(key))}</dd></div>"
                    for label, key in metrics)
    body += '</dl><p class="journal-meta">Buying power is the amount Alpaca allows you to trade.</p>'
    extra = (("Initial margin", "initial_margin"), ("Maintenance margin", "maintenance_margin"),
             ("Non-marginable buying power", "non_marginable_buying_power"),
             ("Accrued fees", "accrued_fees"), ("Pending transfer in", "pending_transfer_in"),
             ("Pending transfer out", "pending_transfer_out"))
    available = [(label, key) for label, key in extra if account.get(key) is not None]
    if available:
        body += "<details><summary>Additional balances</summary><dl>"
        body += "".join(f"<div><dt>{label}</dt><dd>{money(account[key])}</dd></div>"
                        for label, key in available)
        body += "</dl></details>"
    return body + "</section>"


def positions_table(positions, currency):
    return table("positions", "Current positions", positions,
        (("symbol", "Symbol", text), ("side", "Side", text), ("qty", "Quantity", amount),
         ("unrealized_pl", "Unrealised P&L", money), ("market_value", "Market value", money),
         ("avg_entry_price", "Average entry", money), ("current_price", "Current price", money),
         ("unrealized_intraday_pl", "Intraday unrealised P&L", money), ("cost_basis", "Cost basis", money),
         ("qty_available", "Available quantity", amount), ("asset_class", "Asset class", text)),
        "No open positions in this Alpaca paper account.",
        f"Broker-reported holdings and valuations in {currency}. A dash means Alpaca did not supply a value.")


ORDER_COLUMNS = (
    ("symbol", "Symbol", text), ("side", "Side", text), ("status", "Status", text),
    ("type", "Order type", text), ("qty", "Quantity", amount),
    ("filled_qty", "Filled quantity", amount), ("filled_avg_price", "Average fill", money),
    ("limit_price", "Limit price", money), ("stop_price", "Stop price", money),
    ("submitted_at", "Submitted (UTC)", timestamp), ("filled_at", "Filled (UTC)", timestamp),
    ("expires_at", "Expires (UTC)", timestamp), ("order_class", "Order class", text),
    ("time_in_force", "Duration", text))


def orders_body(snapshot, order_token=None, *, open_only=False):
    action = ('<a href="https://app.alpaca.markets/account/orders" target="_blank" rel="noopener noreferrer">'
              'Open Alpaca orders ↗</a>')
    links = []
    if order_token:
        links.append('<a href="/orders#orders">Newest orders</a>')
    if snapshot.get("next_order_token"):
        query = urlencode(dict(order_token=snapshot["next_order_token"]))
        links.append(f'<a href="/orders?{text(query)}#orders">Older orders</a>')
    pagination = ('<nav class="order-pagination" aria-label="Order pages">'
                  + ''.join(links) + '</nav>') if links else ""
    empty = "No older orders on this page." if order_token else (
        f"No {'open orders' if open_only else 'orders'} in this Alpaca paper account.")
    currency = snapshot["account"]["currency"]
    return table("orders", "Open orders" if open_only else "Broker orders", snapshot["orders"],
                 ORDER_COLUMNS, empty, f"Newest first, including pending buys and bracket legs. Prices in {currency}.",
                 action=action, pagination=pagination)


def history_body(history, snapshot, fill_token):
    account = snapshot["account"]
    currency = account["currency"]
    trades = broker_journal(history, snapshot, fill_token)
    source = identity(snapshot, history["fetched_at"])
    if fill_token and history.get("next_fill_token"):
        empty = "The starting position is unknown for this batch of fills, so completed trades cannot be calculated."
    elif history["fills"]:
        empty = "No complete stock round trips could be matched on this page."
    else:
        empty = "No trade executions on this page." if fill_token else "No trade executions returned by Alpaca."
    links = []
    if fill_token:
        links.append('<a href="/history#trade-journal">Newest journal page</a>')
    if history.get("next_fill_token"):
        query = urlencode({"fill_token": history["next_fill_token"]})
        links.append(f'<a href="/history?{text(query)}#trade-journal">Older journal page</a>')
    return journal(trades, currency, source, broker_open_risk(snapshot),
                   "Totals cover stock trades opened and closed within this batch of fills, ordered by UTC exit time. "
                   "P&L is estimated from fills before fees and corporate actions. A dash means unavailable.", empty,
                   page_links=links)


def slot_counts(held, reserved, symbols):
    """Show reserved tickers locally alongside the count of distinct holdings."""
    counts = f"{held} held · {reserved} reserved"
    if (reserved and isinstance(symbols, (list, set)) and len(symbols) == reserved
            and all(isinstance(symbol, str) for symbol in symbols)):
        counts += f" ({text(', '.join(sorted(symbols)))})"
    return counts


def risk_capacity(snapshot):
    """Use the complete open-order snapshot, including when viewing older fills."""
    try:
        with workflow("DR1 account trade capacity", scope="dr1.risk"), observe("Risk Agent", "agent"):
            risk = RiskAgent(snapshot["account"], snapshot["positions"], snapshot["orders"])
            capacity = f"{risk.trade_capacity()} of {MAX_POSITIONS}"
            counts = " · " + slot_counts(len(risk.held), len(risk.reserved), risk.reserved)
    except (AlpacaError, KeyError, ValueError, TypeError):
        capacity = "Unavailable"
        counts = ""
    return (f'<section id="risk-capacity" class="account-balances"><h2>Risk Agent</h2>'
            f'<p><strong>Unoccupied portfolio slots · {capacity}</strong>{counts}</p>'
            f'<p>1R = ${FIXED_RISK:,.0f} ({RISK_FRACTION:.0%} of ${STARTING_CASH:,.0f} starting capital). '
            'The selector divides this budget by the entry-to-stop distance and rounds down to whole shares. '
            'It defers the order if cash or buying power cannot cover the full quantity.</p>'
            '<p>Each ticker with a position or working order occupies one slot. The selector also checks '
            'available funds and the order allowance for its current pass before each new buy.</p></section>')


def alpaca_overview(section="/alpaca", fill_token=None, order_token=None):
    """Render one account page, with no fallback to a simulated account ledger."""
    if section not in ("/alpaca", "/orders", "/trades", "/history"):
        raise ValueError("Unknown Alpaca account page")
    combined = section in ("/orders", "/trades")
    try:
        snapshot = load_orders("all", order_token) if combined else load_snapshot()
        history = load_history(fill_token=fill_token, order_token=order_token) if section == "/history" else None
    except AlpacaError as exc:
        return ("<section role='status'><h2>Alpaca connection unavailable</h2>"
            f"<p>{text(exc)}</p><p>No current broker snapshot is displayed.</p></section>"
            "<article><h2>Connect Alpaca paper trading</h2><p>Check your internet connection and paper API credentials. "
            "See docs/alpaca.md for local setup. Keep credentials out of chat and source control.</p>"
            "<p>Alpaca connects directly over the internet. TWS is not required.</p></article>")
    account = snapshot["account"]
    currency = account["currency"]
    body = ""
    if account.get("trading_blocked") or account.get("account_blocked") or account.get("trade_suspended_by_user"):
        body += "<p role='status'>Alpaca reports a trading or account restriction.</p>"
    if section == "/history":
        return body + risk_capacity(snapshot) + history_body(history, snapshot, fill_token)
    body += (f'<div class="journal-heading"><p>{identity(snapshot, snapshot["fetched_at"])}</p>'
             '<nav class="account-jumps" aria-label="Account sections">'
             '<a href="#positions">Positions</a><a href="#orders">Orders</a>'
             '<a href="/history#risk-capacity">Trade capacity</a></nav></div>')
    body += balances(account) + positions_table(snapshot["positions"], currency)
    body += orders_body(snapshot, order_token if combined else None, open_only=not combined)
    if snapshot.get("orders_truncated"):
        body += "<p role='status'>The broker order list is incomplete. More orders may exist in Alpaca.</p>"
    return body
