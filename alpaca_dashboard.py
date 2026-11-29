"""Render Alpaca paper-account pages using broker values and execution records."""
import html
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.parse import urlencode

from alpaca import AlpacaError, load_history, load_snapshot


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


def table(title, records, columns, empty, caption, anchor=None):
    """Columns are (field, label, HTML-safe formatter)."""
    ident = f' id="{text(anchor)}"' if anchor else ""
    heading = f"<article{ident}><h2>{text(title)}</h2>"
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
    ("symbol", "Symbol", text), ("submitted_at", "Submitted (UTC)", timestamp),
    ("side", "Side", text), ("qty", "Quantity", amount), ("notional", "Notional", money),
    ("filled_qty", "Filled quantity", amount), ("filled_avg_price", "Average fill", money),
    ("type", "Order type", text), ("order_class", "Order class", text),
    ("time_in_force", "Duration", text), ("limit_price", "Limit price", money),
    ("stop_price", "Stop price", money), ("status", "Status", text),
    ("id", "Order ID", text), ("client_order_id", "Client order ID", text))


def orders_table(orders, currency):
    return table("Current orders", orders, ORDER_COLUMNS,
                 "No open orders in this Alpaca paper account.",
                 f"All open Alpaca orders, including bracket legs. Prices and notional amounts in {currency}.")


def history_link(label, fill_token=None, order_token=None, anchor=None):
    params = {key: value for key, value in (("fill_token", fill_token), ("order_token", order_token)) if value}
    url = "/history" + ("?" + urlencode(params) if params else "")
    if anchor:
        url += "#" + anchor
    return f'<a href="{text(url)}">{text(label)}</a>'


def history_body(history, currency, fill_token, order_token):
    body = (f"<p>Activity fetched at {timestamp(history['fetched_at'])}. "
            "Trade executions show actual broker fills, including partial fills. "
            "They are not paired entry-and-exit trades.</p>")
    if fill_token or order_token:
        body += "<p>" + history_link("Newest activity") + "</p>"
    body += table("Historical trade executions", history["fills"],
        (("transaction_time", "Executed (UTC)", timestamp), ("symbol", "Symbol", text),
         ("side", "Side", text), ("qty", "Filled quantity", amount), ("price", "Fill price", money),
         ("cum_qty", "Cumulative quantity", amount), ("leaves_qty", "Remaining quantity", amount),
         ("order_status", "Order status", text), ("order_id", "Order ID", text), ("id", "Execution ID", text)),
        "No trade executions on this page." if fill_token else "No trade executions returned by Alpaca.",
        f"Newest fills first. Prices in {currency}; each row is a broker execution.", "executions")
    if history.get("next_fill_token"):
        body += "<p>" + history_link("Older executions", history["next_fill_token"], order_token, "executions") + "</p>"
    body += table("Closed orders", history["closed_orders"],
        ORDER_COLUMNS + (("updated_at", "Last update (UTC)", timestamp),),
        "No closed orders on this page." if order_token else "No closed orders returned by Alpaca.",
        "Includes filled, cancelled, expired and rejected orders. A closed order is not necessarily an executed trade.",
        "closed-orders")
    if history.get("next_order_token"):
        body += "<p>" + history_link("Older closed orders", fill_token, history["next_order_token"], "closed-orders") + "</p>"
    return body


def alpaca_overview(section="/alpaca", fill_token=None, order_token=None):
    """Render one account page, with no fallback to a simulated account ledger."""
    if section not in ("/alpaca", "/orders", "/trades", "/history"):
        raise ValueError("Unknown Alpaca account page")
    intro = ("<p>Source: Alpaca paper trading. Account values and activity are retrieved from your broker. "
             "This page refreshes every minute. Automatic order submission is not enabled.</p>")
    try:
        snapshot = load_snapshot()
        history = load_history(fill_token=fill_token, order_token=order_token) if section == "/history" else None
    except AlpacaError as exc:
        return intro + ("<section role='status'><h2>Alpaca connection unavailable</h2>"
            f"<p>{text(exc)}</p><p>No current broker snapshot is displayed.</p></section>"
            "<article><h2>Connect Alpaca paper trading</h2><p>Check your internet connection and paper API credentials. "
            "See docs/alpaca.md for local setup. Keep credentials out of chat and source control.</p>"
            "<p>Alpaca connects directly over the internet. TWS is not required.</p></article>")
    account = snapshot["account"]
    currency = account["currency"]
    body = intro + identity(snapshot)
    if account.get("trading_blocked") or account.get("account_blocked") or account.get("trade_suspended_by_user"):
        body += "<p role='status'>Alpaca reports a trading or account restriction.</p>"
    if section in ("/alpaca", "/trades"):
        body += balances(account) + positions_table(snapshot["positions"], currency)
    if section in ("/alpaca", "/orders"):
        body += orders_table(snapshot["orders"], currency)
        if snapshot.get("orders_truncated"):
            body += "<p role='status'>The broker order list is incomplete; more orders may exist in Alpaca.</p>"
    if section == "/history":
        body += history_body(history, currency, fill_token, order_token)
    return body
