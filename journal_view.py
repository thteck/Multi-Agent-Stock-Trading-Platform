"""Render a stock trading journal from completed trades in exit order."""
from datetime import date, datetime, timezone
from decimal import Decimal
from html import escape
from itertools import accumulate, groupby
from math import ceil, floor


EXIT_REASONS = {"target": "Take profit (TP)", "stop": "Stop loss (SL)",
                "gap target": "Take profit (gap)", "gap stop": "Stop loss (gap)"}


def trade_date(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).date().isoformat() if isinstance(stamp, int) else stamp[:10]


def number(value, suffix=""):
    return "—" if value is None else f"{value:,.2f}{suffix}"


def share_count(qty):
    return f"{qty:,.6f}".rstrip("0").rstrip(".")


def performance(value, suffix=""):
    if value is None or value == 0:
        return number(value, suffix)
    sign = "positive" if value > 0 else "negative"
    return f'<span class="{sign}">{number(value, suffix)}</span>'


def fill_price(value):
    if value is None:
        return "—"
    # Retain sub-cent stock prices while keeping weighted fills readable.
    whole, fraction = f"{value:,.6f}".split(".")
    return whole + "." + fraction.rstrip("0").ljust(2, "0")


def month_label(month):
    return date.fromisoformat(month + "-01").strftime("%b %y")


def total_r(rows):
    values = [row["r"] for row in rows]
    return None if None in values else sum(values)


def month_totals(trades):
    months = []
    previous = None
    for key, group in groupby(trades, key=lambda trade: trade["exit_date"][:7]):
        year, month = map(int, key.split("-"))
        current = year * 12 + month - 1
        if previous is not None:
            for missing in range(previous + 1, current):
                y, m = divmod(missing, 12)
                months.append((f"{y:04d}-{m + 1:02d}", 0, 0, 0))
        rows = list(group)
        months.append((key, len(rows), sum(t["pnl"] for t in rows), total_r(rows)))
        previous = current
    return months


def panel_head(title, detail=""):
    return (f'<div class="journal-panel-head"><h2>{title}</h2>'
            + (f"<small>{detail}</small>" if detail else "") + "</div>")


def disclosure(panel_class, anchor, heading, content):
    return (f'<details class="journal-disclosure {panel_class}" id="{anchor}" open>'
            f'<summary>{heading}</summary><div class="journal-disclosure-body">{content}</div></details>')


def ledger(trades, cumulative, currency, empty, replay, page_links):
    # Keep the sheet's column order. Simulation rows also carry the original plan and exit reason.
    columns = [
        ("entry_date", "Entry date"), ("direction", "Direction"), ("symbol", "Symbol"),
        ("qty", "Qty"), ("entry", "Entry price"), ("stop", "Stop loss"), ("risk", "1R"),
        ("target", "Target"), ("exit_date", "Exit date"), ("exit", "Exit price"),
        ("open_comm", "Open comm."), ("close_comm", "Close comm."), ("duration", "Days"),
        ("pnl", "Realised P&amp;L"), ("cumulative", "Cumulative P&amp;L"), ("r", "R multiple"),
    ]
    if replay:
        columns += [("placed", "Placed"), ("sessions", "Sessions held"), ("reason", "Exit reason")]
    headers = "".join(f'<th scope="col">{label}</th>' for _, label in columns)
    rows = []
    for trade, running in zip(trades, cumulative):
        cells = {key: fill_price(trade[key]) for key in ("entry", "exit", "stop", "target")}
        cells.update({key: number(trade[key]) for key in ("risk", "open_comm", "close_comm")})
        quantity = format(Decimal(trade["qty"]).normalize(), ",f")
        cells.update(qty=quantity, pnl=performance(trade["pnl"]), cumulative=performance(running),
                     r=performance(trade["r"], "R"))
        rows.append("<tr>" + "".join("<td>" + (cells[key] if key in cells else escape(str(trade[key])))
                                     + "</td>" for key, _ in columns) + "</tr>")
    if rows:
        content = ('<div class="journal-scroll" role="region" aria-label="Trade journal" tabindex="0">'
                   + '<table aria-label="Closed trades by exit date"><thead><tr>' + headers
                   + '</tr></thead><tbody>' + "".join(rows) + '</tbody></table></div>')
    else:
        content = f'<p>{escape(empty)}</p>'
    if page_links:
        content += '<nav aria-label="Journal pages">' + " · ".join(page_links) + '</nav>'
    return disclosure("journal-ledger", "trade-journal", f"Trade journal · {len(trades)} closed · {currency}", content)


def monthly_summary(months, trades, currency):
    rows = "".join(f'<tr><td>{month_label(month)}</td><td>{count}</td><td>{performance(pnl)}</td>'
                   f'<td>{performance(r, "R")}</td></tr>' for month, count, pnl, r in months)
    if not rows:
        rows = '<tr><td class="journal-empty" colspan="4">No closing month yet.</td></tr>'
    pnl = sum(t["pnl"] for t in trades)
    result_r = total_r(trades) if trades else None
    content = ('<div class="journal-scroll" role="region" aria-label="Monthly summary" tabindex="0">'
               '<table aria-label="Monthly totals by exit date"><thead><tr><th scope="col">Month</th>'
               '<th scope="col">Trades</th><th scope="col">P&amp;L</th><th scope="col">R</th></tr></thead>'
               f'<tbody>{rows}</tbody><tfoot><tr><th scope="row">Total</th><td>{len(trades)}</td>'
               f'<td>{performance(pnl)}</td><td>{performance(result_r, "R")}</td>'
               '</tr></tfoot></table></div>')
    period = "month" if len(months) == 1 else "months"
    heading = f"Monthly summary · {len(months)} {period} · {currency}"
    return disclosure("journal-monthly", "monthly-summary", heading, content)


def statistics(trades):
    title = panel_head("Statistics")
    if not trades:
        return ('<section class="journal-panel journal-stats">' + title
                + '<p class="journal-empty">Statistics appear after a trade closes.</p></section>')
    count = len(trades)
    wins = [t for t in trades if t["pnl"] > 0]
    losses = [t for t in trades if t["pnl"] < 0]
    groups = (wins, losses)
    amounts = [sum(t["pnl"] for t in group) for group in groups]
    multiples = [total_r(group) for group in groups]
    stats = [
        ("Trades", [str(len(group)) for group in groups]),
        ("Rate", [f"{len(group) / count:.1%}" for group in groups]),
        ("Total P&amp;L", [performance(v) for v in amounts]),
        ("Average P&amp;L", [performance(v / len(g) if g else None) for v, g in zip(amounts, groups)]),
        ("Average R", [performance(v / len(g) if g and v is not None else None, "R")
                       for v, g in zip(multiples, groups)]),
    ]
    rows = "".join(f'<tr><th scope="row">{label}</th><td>{win}</td><td>{loss}</td></tr>'
                   for label, (win, loss) in stats)
    edge = sum(amounts) / count
    r = total_r(trades)
    return ('<section class="journal-panel journal-stats">' + title
            + '<div class="journal-scroll"><table aria-label="Win and loss statistics"><thead>'
            + '<tr><th scope="col">Outcome</th><th scope="col">Wins</th><th scope="col">Losses</th></tr>'
            + f'</thead><tbody>{rows}</tbody></table></div>'
            + f'<dl><div><dt>Breakeven trades</dt><dd>{count - len(wins) - len(losses)}</dd></div>'
            + f'<div><dt>Expectancy / trade</dt><dd>{performance(edge)}</dd></div>'
            + f'<div><dt>Expectancy in R</dt><dd>{performance(r / count if r is not None else None, "R")}</dd></div>'
            + '</dl></section>')


def chart(title, labels, values, currency, *, bars=False):
    heading = panel_head(title, currency)
    if not values:
        return ('<section class="journal-panel journal-chart">' + heading
                + '<p class="journal-empty">No closed trades to plot.</p></section>')
    left, right, top, bottom = 67, 439, 14, 130
    low, high = Decimal(min(0, min(values))), Decimal(max(0, max(values)))
    if high == low:
        low, high = Decimal(-1), Decimal(1)
    rough_step = (high - low) / 3
    unit = Decimal(10) ** rough_step.adjusted()
    step = next(n * unit for n in (1, 2, 5, 10) if n * unit >= rough_step)
    ticks = [i * step for i in range(floor(low / step), ceil(high / step) + 1)]
    low, high = ticks[0], ticks[-1]

    def y(value):
        return bottom - float((value - low) / (high - low)) * (bottom - top)

    drawing = []
    for tick in ticks:
        pos = y(tick)
        axis = "chart-zero" if tick == 0 else "chart-gridline"
        drawing.append(f'<line class="{axis}" x1="{left}" x2="{right}" y1="{pos:.1f}" y2="{pos:.1f}"/>'
                       f'<text class="chart-axis-label" x="{left - 6}" y="{pos + 4:.1f}" '
                       f'text-anchor="end">{tick:,.2f}</text>')
    spacing = (right - left) / len(values)
    label_interval = max(1, ceil(len(values) / 5))
    points = []
    for i, (label, value) in enumerate(zip(labels, values)):
        x = left + (i + 0.5) * spacing
        pos = y(value)
        tooltip = f'<title>{escape(label)} · {number(value)} {currency}</title>'
        if bars:
            width = min(38, spacing * .68)
            cls = "chart-bar is-loss" if value < 0 else "chart-bar"
            drawing.append(f'<rect class="{cls}" x="{x - width / 2:.1f}" y="{min(pos, y(0)):.1f}" '
                           f'width="{width:.1f}" height="{max(1, abs(y(0) - pos)):.1f}">{tooltip}</rect>')
        else:
            points.append(f"{x:.1f},{pos:.1f}")
            drawing.append(f'<circle class="chart-point" cx="{x:.1f}" cy="{pos:.1f}" r="2.7">{tooltip}</circle>')
        show_label = (i % label_interval == 0 if bars
                      else i == 0 or (i == len(values) - 1 and label != labels[0]))
        if show_label:
            anchor = "middle" if bars or len(values) == 1 else ("start" if i == 0 else "end")
            drawing.append(f'<text class="chart-axis-label" x="{x:.1f}" y="150" '
                           f'text-anchor="{anchor}">{escape(label)}</text>')
    if points:
        drawing.append(f'<polyline class="chart-line" points="{left},{y(0):.1f} {" ".join(points)}"/>')
    return ('<section class="journal-panel journal-chart">' + heading
            + f'<svg class="journal-plot" viewBox="0 0 460 160" role="img" aria-label="{title} in {currency}">'
            + "".join(drawing) + '</svg></section>')


def journal(trades, currency, source_html, open_risk, caption, empty, *, replay=False, page_links=()):
    currency = escape(str(currency))
    cumulative = list(accumulate(t["pnl"] for t in trades))
    months = month_totals(trades)
    return ('<div class="trade-journal"><div class="journal-heading"><div>'
            + f'<p class="journal-meta">{source_html}</p></div>'
            + '<div class="journal-risk" title="Risk from entry to protective stops as a percentage of current equity">'
            + f'Open risk <strong>{number(open_risk, "%")}</strong></div></div>'
            + '<div class="journal-layout">' + ledger(trades, cumulative, currency, empty, replay, page_links)
            + '<div class="journal-summaries">' + statistics(trades)
            + monthly_summary(months, trades, currency) + '</div></div>'
            + f'<p class="journal-meta">{escape(caption)}</p><div class="journal-charts">'
            + chart("Cumulative P&amp;L", [t["exit_date"] for t in trades], cumulative, currency)
            + chart("Monthly realised P&amp;L", [month_label(m[0]) for m in months],
                    [m[2] for m in months], currency, bars=True) + '</div></div>')


def replay_journal(ledger):
    trades = []
    for trade in ledger["history"]:
        entry_date, exit_date = trade_date(trade["entry_time"]), trade_date(trade["exit_time"])
        trades.append(dict(trade, entry_date=entry_date, exit_date=exit_date, direction="Long",
                           duration=(date.fromisoformat(exit_date) - date.fromisoformat(entry_date)).days,
                           risk=(trade["entry"] - trade["stop"]) * trade["qty"], r=trade["realised_r"],
                           open_comm=0, close_comm=0, placed=trade_date(trade["signal"]),
                           sessions=trade["sessions_held"], reason=EXIT_REASONS[trade["reason"]]))
    risk = sum((p["entry"] - p["stop"]) * p["qty"] for p in ledger["positions"].values())
    percent = Decimal(100) * risk / ledger["equity"] if ledger["equity"] > 0 else None
    return journal(trades, "USD", "Local simulation · Paper trade history", percent,
                   "Trades are ordered by exit date. The replay models zero commissions. "
                   "1R is the amount risked at entry.", "No trades have closed in this replay.", replay=True)
