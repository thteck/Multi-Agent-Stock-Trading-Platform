"""Render a signal's recorded daily OHLC bars and pre-entry price levels."""
from datetime import datetime, timezone
from decimal import Decimal
from html import escape


def session_date(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%d %b %Y")


def left_precedence(bars):
    """Most recent confirmed pivot low first swept and reclaimed on the signal day.

    The notes describe an unbroken swing. One higher low on each side is our
    explicit daily pivot convention. The right neighbour must precede the signal.
    """
    signal_low, signal_close = bars[-1][1], bars[-1][4]
    for i in range(len(bars)-3, 0, -1):
        low = bars[i][1]
        if (bars[i-1][1] > low < bars[i+1][1] and signal_low < low < signal_close
                and all(b[1] >= low for b in bars[i+1:-1])):
            return i
    return None


def price(value):
    return f"{value:,.4f}" if abs(value) < 1 else f"{value:,.2f}"


def signal_detail(symbol, stamp, evidence):
    symbol = escape(symbol)
    close, stop = (Decimal(evidence[k]) for k in ("close", "stop"))
    target = close + 2 * (close - stop)
    bars = evidence.get("candles", [])
    # Legacy records have price levels but no OHLC snapshot.
    pivot = left_precedence(bars) if bars and bars[-1][0] == stamp else None
    lp = Decimal(str(bars[pivot][1])) if pivot is not None else None
    levels = [("Target · 2R", target, "#087451"), ("Stop loss", stop, "#b33746")]
    if lp is not None:
        levels.append(("LP", lp, "#7352aa"))
    if bars and bars[-1][0] == stamp:
        plot = candlesticks(bars, levels, pivot)
    else:
        plot = '<p class="chart-empty">Waiting for this signal’s daily candle snapshot.</p>'
    lp_text = f"${price(lp)}" if lp is not None else "Unconfirmed"
    return f"""<section class="chart-card"><div class="chart-head"><div><h2>{symbol}</h2>
    <p>Daily candles · {session_date(stamp)}</p></div><div class="quote"><b>${price(close)}</b><small>Signal close</small></div></div>
    <div class="plot-scroll">{plot}</div><dl class="level-cards"><div class="lp"><dt>Left Precedence</dt><dd>{lp_text}</dd></div>
    <div class="sl"><dt>Stop loss</dt><dd>${price(stop)}</dd></div>
    <div class="tp"><dt>Projected target · 2R</dt><dd>${price(target)}</dd></div></dl>
    <details><summary>How these levels were identified</summary>
    <p>LP is the latest previously unbroken swing low swept and reclaimed on the signal day.
    The daily chart requires a higher low on either side of that pivot before the signal.
    An unconfirmed LP means this chart did not establish one.</p>
    <p>The stop uses the signal-day low. The projected target uses the signal close plus twice its distance to the stop.
    A paper fill uses the next session’s open and recalculates the target.</p>
    <p>Course reference: Level 1, <cite>Big Players Demand Supply Manipulation</cite>, pages 3–4.</p></details></section>"""


def candlesticks(bars, levels, pivot):
    left, right, top, bottom = 54, 543, 22, 250
    low = min(min(b[1] for b in bars), *(float(v) for _,v,_ in levels))
    high = max(max(b[2] for b in bars), *(float(v) for _,v,_ in levels))
    pad = max((high-low)*0.09, high*0.0001)
    low, high = low-pad, high+pad

    def y(value):
        return bottom - (float(value)-low)/(high-low)*(bottom-top)

    dx = (right-left)/len(bars)
    chart = ['<svg class="candles" viewBox="0 0 684 286" role="img" aria-label="Daily candlesticks with signal and trade levels">']
    for i in range(5):
        val = low+(high-low)*i/4
        h = y(val)
        chart.append(f'<path d="M{left} {h:.2f}H{right}" stroke="#e4eae9"/><text x="47" y="{h+4:.2f}" text-anchor="end">{price(val)}</text>')
    for i, (stamp, candle_low, candle_high, opening, close) in enumerate(bars):
        x = left+(i+0.5)*dx
        color = "#087d72" if close >= opening else "#b55b53"
        if i == len(bars)-1:
            chart.append(f'<rect x="{x-dx/2:.2f}" y="{top}" width="{dx:.2f}" height="{bottom-top}" fill="#153b5c" opacity=".065"/>')
        chart.append(f'<g><title>{session_date(stamp)} · O {price(opening)} · H {price(candle_high)} · L {price(candle_low)} · C {price(close)}</title>'
                     f'<path d="M{x:.2f} {y(candle_high):.2f}V{y(candle_low):.2f}" stroke="{color}"/>'
                     f'<rect x="{x-dx*0.28:.2f}" y="{min(y(opening),y(close)):.2f}" width="{dx*0.56:.2f}" height="{max(1.3,abs(y(opening)-y(close))):.2f}" fill="{color}"/></g>')
    last_label = 0
    for name, val, color in sorted(levels, key=lambda item: -item[1]):
        h = y(val)
        label = max(h,last_label+19)
        last_label = label
        start = left+(pivot+0.5)*dx if name == "LP" else left+(len(bars)-0.5)*dx
        if name != "LP":
            chart.append(f'<path d="M{left} {h:.2f}H{start:.2f}" stroke="{color}" opacity=".45" stroke-dasharray="4 4"/>')
        chart.append(f'<circle cx="{start:.2f}" cy="{h:.2f}" r="3" fill="{color}"/>'
                     f'<path d="M{start:.2f} {h:.2f}H{right+3}L{right+12} {label:.2f}h5" fill="none" stroke="{color}" stroke-dasharray="3 2"/>'
                     f'<text x="{right+20}" y="{label+4:.2f}" style="fill:{color};font-weight:650">{name} {price(val)}</text>')
    for i, anchor in ((0,"start"),(len(bars)-1,"end")):
        chart.append(f'<text x="{left if i==0 else right}" y="280" text-anchor="{anchor}">{session_date(bars[i][0])}</text>')
    return "".join(chart) + "</svg>"
