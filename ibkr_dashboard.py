"""Read-only IBKR paper-account snapshots for the local dashboard."""
import html

from ibkr import IBKRError, load_snapshot


def text(value):
    return html.escape(str(value), quote=True) if value is not None else "—"


def table(title, records, columns, empty, caption):
    if not records:
        return f"<article><h2>{title}</h2><p>{empty}</p></article>"
    headings = "".join(f"<th scope='col'>{label}</th>" for _, label in columns)
    rows = "".join("<tr>" + "".join(f"<td>{text(row.get(key))}</td>" for key, _ in columns) + "</tr>"
                   for row in records)
    return (f"<article><h2>{title}</h2><table><caption>{caption}</caption>"
            f"<thead><tr>{headings}</tr></thead><tbody>{rows}</tbody></table></article>")


def setup_help():
    return """<article><h2>Connect your IBKR paper account</h2>
    <ol><li>Sign in to Trader Workstation (TWS) or IB Gateway using <strong>Paper Trading</strong>.</li>
    <li>In API settings, enable socket clients and keep <strong>Read-Only API</strong> enabled.
    Allow connections from this computer.</li>
    <li>The project defaults to <code>127.0.0.1:7497</code> for TWS paper trading.
    For IB Gateway paper trading, use port <code>4002</code>.
    Set your connection and paper-account selection in <code>ibkr.local.json</code>.</li>
    <li>Run <code>python ibkr.py --once</code> from the project directory to check the connection,
    then refresh this page.</li></ol>
    <p>Keep your IBKR password in TWS or IB Gateway. The project connects to the signed-in application.</p>
    </article>"""


def ibkr_overview():
    """Render a fresh broker snapshot without mixing it with local replay results."""
    provenance = ("<p>Read-only balances, positions and open orders from your IBKR paper account. "
                  "The <a href='/trades'>local strategy replay</a> uses a separate simulated ledger. "
                  "This connection does not submit orders.</p>")
    try:
        snapshot = load_snapshot()
    except IBKRError as exc:
        return (provenance + "<section role='status'><h2>IBKR snapshot unavailable</h2>"
                f"<p>{text(exc)}</p><p>No current broker snapshot is displayed.</p></section>" + setup_help())

    body = (provenance + "<section><h2>IBKR paper-account snapshot</h2>"
            f"<dl><div><dt>Account</dt><dd>{text(snapshot['account'])}</dd></div>"
            f"<div><dt>Fetched at (UTC)</dt><dd>{text(snapshot['fetched_at'])}</dd></div></dl>"
            f"<p>Broker account update time: {text(snapshot.get('account_time'))}. "
            "This is a point-in-time snapshot; refresh to request another.</p></section>")
    warnings = snapshot.get("warnings", [])
    if warnings:
        body += ("<article role='status'><h2>Broker notices</h2><ul>"
                 + "".join(f"<li>{text(warning)}</li>" for warning in warnings) + "</ul></article>")
    body += table("Account balances", snapshot["values"],
                  (("tag", "Metric"), ("value", "Value"), ("currency", "Currency")),
                  "No balance values were returned by IBKR.",
                  "Values retain the currency reported by IBKR. Amounts in different currencies are not added together.")
    body += table("Broker positions", snapshot["positions"],
                  (("symbol", "Symbol"), ("security_type", "Type"), ("currency", "Currency"),
                   ("quantity", "Quantity"), ("average_cost", "Average cost"),
                   ("market_price", "Market price"), ("market_value", "Market value"),
                   ("unrealised_pnl", "Unrealised P&amp;L"), ("realised_pnl", "Realised P&amp;L")),
                  "No open positions were returned by IBKR.",
                  "Broker-reported quantities, costs and valuations. A dash means a value is unavailable.")
    body += table("Broker open orders", snapshot["orders"],
                  (("order_id", "Order ID"), ("symbol", "Symbol"), ("security_type", "Type"),
                   ("currency", "Currency"), ("side", "Side"), ("order_type", "Order type"),
                   ("quantity", "Quantity"), ("limit_price", "Limit price"),
                   ("stop_price", "Stop price"), ("status", "Status")),
                  "No open orders were returned by IBKR.",
                  "Orders reported by IBKR for the selected paper account; these are separate from replay plans.")
    return body
