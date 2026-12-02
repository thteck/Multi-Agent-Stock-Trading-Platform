"""Render Alpaca paper-account pages using broker values and execution records."""
import html
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from alpaca import AlpacaError, load_history, load_orders, load_snapshot
from journal_view import journal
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


def table(title, records, columns, empty, caption):
    """Columns are (field, label, HTML-safe formatter)."""
    heading = f"<article><h2>{text(title)}</h2>"
    if not records:
        return heading + f"<p>{text(empty)}</p></article>"
    headers = "".join(f"<th scope='col'>{text(label)}</th>" for _, label, _ in columns)
    rows = "".join("<tr>" + "".join(f"<td>{formatter(row.get(key))}</td>" for key, _, formatter in columns)
                   + "</tr>" for row in records)
    return (heading + f"<table><caption>{text(caption)}</caption><thead><tr>{headers}</tr></thead>"
            f"<tbody>{rows}</tbody></table></article>")


def identity(snapshot):
    account = snapshot["account"]
    return ("<section><h2>Alpaca paper account</h2>"
            f"<p>Account {text(account.get('account_number') or account['id'])} · "
            f"{text(account.get('status'))}</p>"
            f"<p>Account snapshot fetched at {timestamp(snapshot['fetched_at'])}.</p></section>")


def balances(account):
    currency = text(account["currency"])
    metrics = (("Account equity", "equity"), ("Cash balance", "cash"),
               ("Buying power", "buying_power"), ("Previous close equity", "last_equity"),
               ("Long market value", "long_market_value"), ("Short market value", "short_market_value"))
    body = "<section><h2>Account balances</h2><dl>"
    body += "".join(f"<div><dt>{label} ({currency})</dt><dd>{money(account.get(key))}</dd></div>"
                    for label, key in metrics)
    body += "</dl><p>Buying power is the broker's trading allowance; it is separate from cash.</p>"
    extra = (("Initial margin", "initial_margin"), ("Maintenance margin", "maintenance_margin"),
             ("Non-marginable buying power", "non_marginable_buying_power"),
             ("Accrued fees", "accrued_fees"), ("Pending transfer in", "pending_transfer_in"),
             ("Pending transfer out", "pending_transfer_out"))
    available = [(label, key) for label, key in extra if account.get(key) is not None]
    if available:
        body += "<details><summary>Additional balances</summary><dl>"
        body += "".join(f"<div><dt>{label} ({currency})</dt><dd>{money(account[key])}</dd></div>"
                        for label, key in available)
        body += "</dl></details>"
    return body + "</section>"


def positions_table(positions, currency):
    return table("Current positions", positions,
        (("symbol", "Symbol", text), ("asset_class", "Asset class", text),
         ("side", "Side", text), ("qty", "Quantity", amount),
         ("qty_available", "Available quantity", amount), ("avg_entry_price", "Average entry", money),
         ("current_price", "Current price", money), ("cost_basis", "Cost basis", money),
         ("market_value", "Market value", money), ("unrealized_pl", "Unrealised P&L", money),
         ("unrealized_intraday_pl", "Intraday unrealised P&L", money)),
        "No open positions in this Alpaca paper account.",
        f"Broker-reported holdings and valuations in {currency}. A dash means Alpaca did not supply a value.")


ORDER_COLUMNS = (
    ("symbol", "Asset", text), ("type", "Order type", text),
    ("side", "Side", text), ("qty", "Quantity", amount),
    ("filled_qty", "Filled quantity", amount), ("filled_avg_price", "Average fill", money),
    ("status", "Status", text), ("limit_price", "Limit price", money), ("stop_price", "Stop price", money),
    ("submitted_at", "Submitted (UTC)", timestamp), ("filled_at", "Filled (UTC)", timestamp),
    ("expires_at", "Expires (UTC)", timestamp), ("order_class", "Order class", text),
    ("time_in_force", "Duration", text))


def orders_table(orders, currency, status="open"):
    title = {"all": "Broker orders", "open": "Open orders", "closed": "Closed orders"}[status]
    return table(title, orders, ORDER_COLUMNS,
                 f"No {'orders' if status == 'all' else status + ' orders'} in this Alpaca paper account.",
                 f"Broker-reported orders, including pending buys and bracket legs, newest first. Prices in {currency}.")


def orders_body(snapshot, order_token):
    body = ('<div class="orders-toolbar">'
            '<a href="https://app.alpaca.markets/account/orders" target="_blank" rel="noopener noreferrer">'
            'Open Alpaca orders ↗</a></div>')
    body += orders_table(snapshot["orders"], snapshot["account"]["currency"], "all")
    links = []
    if order_token:
        links.append('<a href="/orders">Newest orders</a>')
    if snapshot.get("next_order_token"):
        query = urlencode(dict(order_token=snapshot["next_order_token"]))
        links.append(f'<a href="/orders?{text(query)}">Older orders</a>')
    if links:
        body += '<nav class="order-pagination" aria-label="Order pages">' + ' · '.join(links) + '</nav>'
    return body


def history_body(history, snapshot, fill_token):
    account = snapshot["account"]
    currency = account["currency"]
    trades = broker_journal(history, snapshot, fill_token)
    source = (f'Alpaca paper account {text(account.get("account_number") or account["id"])} · '
              f'{text(account.get("status"))} · Updated {timestamp(history["fetched_at"])}')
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


def alpaca_overview(section="/alpaca", fill_token=None, order_token=None):
    """Render one account page, with no fallback to a simulated account ledger."""
    if section not in ("/alpaca", "/orders", "/trades", "/history"):
        raise ValueError("Unknown Alpaca account page")
    intro = ("<p>Source: Alpaca paper trading. Account values and activity are retrieved from your broker. "
             "This page refreshes every minute.</p>")
    try:
        snapshot = load_orders("all", order_token) if section == "/orders" else load_snapshot()
        history = load_history(fill_token=fill_token, order_token=order_token) if section == "/history" else None
    except AlpacaError as exc:
        heading = "<h1>Historical trades</h1>" if section == "/history" else ""
        return heading + intro + ("<section role='status'><h2>Alpaca connection unavailable</h2>"
            f"<p>{text(exc)}</p><p>No current broker snapshot is displayed.</p></section>"
            "<article><h2>Connect Alpaca paper trading</h2><p>Check your internet connection and paper API credentials. "
            "See docs/alpaca.md for local setup. Keep credentials out of chat and source control.</p>"
            "<p>Alpaca connects directly over the internet. TWS is not required.</p></article>")
    account = snapshot["account"]
    currency = account["currency"]
    body = "" if section == "/history" else intro + identity(snapshot)
    if account.get("trading_blocked") or account.get("account_blocked") or account.get("trade_suspended_by_user"):
        body += "<p role='status'>Alpaca reports a trading or account restriction.</p>"
    if section in ("/alpaca", "/trades"):
        body += balances(account) + positions_table(snapshot["positions"], currency)
    if section == "/orders":
        body += orders_body(snapshot, order_token)
    if section == "/alpaca":
        body += orders_table(snapshot["orders"], currency)
        if snapshot.get("orders_truncated"):
            body += "<p role='status'>The broker order list is incomplete; more orders may exist in Alpaca.</p>"
    if section == "/history":
        body += history_body(history, snapshot, fill_token)
    return body
