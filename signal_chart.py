"""Render a confirmed plan and the observed daily paper fills associated with it."""
from datetime import datetime, timezone
from decimal import Decimal
from html import escape
from dr1 import REWARD_R, STRATEGY, profit_target
from market_scan import primary_event
from weekly import STRATEGY as WEEKLY_STRATEGY


def session_date(stamp):
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%d %b %Y")


def price(value):
    return f"{value:,.4f}" if abs(value) < 1 else f"{value:,.2f}"


def event_label(event):
    if event["kind"] == "setup":
        return "Setup confirmed"
    if event["kind"] == "buy":
        return "Buy filled"
    return f"Sell · {escape(event['reason'])}"


def entry_label(entry_type):
    return "Pullback buy limit" if entry_type == "pullback" else "Buy trigger"


def signal_detail(symbol, stamp, evidence, *, plan=False):
    symbol = escape(symbol)
    if evidence.get("strategy") not in (STRATEGY, WEEKLY_STRATEGY):
        return f"<section><h2>{symbol}</h2><p>Awaiting evaluation under the current DR1 rules.</p></section>"
    close, lp, entry, stop, target = (Decimal(evidence[k]) for k in ("close", "support", "entry", "stop", "target"))
    bars = evidence.get("candles", [])
    pivot = next((i for i, b in enumerate(bars) if b[0] == evidence["lp_time"]), None)
    retest_time = evidence.get("lp_retest_time")
    retest_note = ""
    if retest_time is not None:
        retest_note = (
            f'<p><span aria-hidden="true" style="color:#7352aa">◯</span> '
            f"Price rebounded from LP on {session_date(evidence['lp_departure_time'])}. "
            f"The LP retest reached ${price(Decimal(evidence['lp_retest_low']))} on {session_date(retest_time)}.</p>"
        )
    buy_label = entry_label(evidence["entry_type"])
    levels = [("Planned target", target, "#087451"), (buy_label, entry, "#175d85"),
              ("Sell stop", stop, "#b33746"), ("LP", lp, "#7352aa")]
    event = primary_event(evidence["events"])
    fills = []
    if event["kind"] == "sell":
        fills = [("Buy", event["entry_time"], Decimal(event["entry"])),
                 ("Sell", stamp, Decimal(event["price"]))]
    elif event["kind"] == "buy":
        fills = [("Buy", stamp, Decimal(event["price"]))]
    if pivot is not None and bars[-1][0] == evidence["time"]:
        interval = "Weekly" if evidence["strategy"] == WEEKLY_STRATEGY else "Daily"
        plot = candlesticks(bars + evidence["following_candles"], levels, pivot, len(bars)-1, fills, interval,
                            retest_time=retest_time)
    else:
        plot = '<p class="chart-empty">Waiting for this signal’s candle snapshot.</p>'
    activity = []
    for event in evidence["events"]:
        amount = price(Decimal(event["price"]))
        if event["kind"] == "setup":
            detail = (f"{entry_label(event['entry_type'])} ${amount}, stop ${price(Decimal(event['stop']))}, "
                      f"target ${price(Decimal(event['target']))}")
            if event.get("blocked"):
                detail += f" · paper order blocked ({escape(event['blocked'])})"
        elif event["kind"] == "sell":
            detail = f"${amount}, following a ${price(Decimal(event['entry']))} buy on {session_date(event['entry_time'])}"
        else:
            detail = f"${amount}"
        if event["kind"] in ("buy", "sell") and evidence.get("reward_r") == REWARD_R and event["signal_time"] == evidence["time"]:
            fill = Decimal(event["price"] if event["kind"] == "buy" else event["entry"])
            if fill != entry:
                detail += f" · target at fill ${price(profit_target(fill, stop))}"
        activity.append(f"<li><strong>{event_label(event)}</strong> · {detail}"
                        f" · setup {session_date(event['signal_time'])}</li>")
    floor, ceiling = (price(Decimal(evidence[k])) for k in ("entry_floor", "entry_ceiling"))
    if evidence["entry_type"] == "pullback":
        terms = (f"The breakout leaves less than {REWARD_R}R to the prior high. The pullback limit is the highest "
                 f"cent in the entry range that leaves at least {REWARD_R}R to that high. A qualifying lower "
                 f"open can improve the fill. An open below ${floor} cancels the order.")
        if evidence.get("reward_r") == REWARD_R:
            terms += " The target is set at 2R above the actual fill using the original stop."
    else:
        terms = (f"The buy triggers one cent above the formation high. An open above the trigger cancels "
                 f"the order. The sell target is {REWARD_R} times the initial risk above entry.")
    replay_terms = ("" if plan else
                    f"<p>In this replay, entry is eligible from the next session. {terms} Both exits activate on the buy fill.</p>")
    return f"""<section class="chart-card"><div class="chart-head"><div><h2>{symbol}</h2>
    <p>{'1 year · Weekly candles' if evidence['strategy'] == WEEKLY_STRATEGY else 'Daily candles'} · Through {session_date(stamp)}</p></div>
    <div class="quote"><b>${price(close)}</b><small>Confirmation close</small></div></div>
    <p>{escape(evidence['confirmation'])} confirmed {session_date(evidence['time'])} · chart through {session_date(stamp)}</p>
    <div class="plot-scroll">{plot}</div>{retest_note}<dl class="level-cards">
    <div class="buy"><dt>{buy_label}</dt><dd>${price(entry)}</dd></div>
    <div class="sl"><dt>Sell stop</dt><dd>${price(stop)}</dd></div>
    <div class="tp"><dt>Planned target</dt><dd>${price(target)}</dd></div></dl>
    <ul class="signal-events">{''.join(activity)}</ul>
    {replay_terms}
    <details><summary>Why this setup qualified</summary>
    <p>The swing low of ${price(lp)} on {session_date(evidence['lp_time'])} held until the sweep on
    {session_date(evidence['sweep_time'])}. The final decline began at
    ${price(Decimal(evidence['flush_start']))}, above the ${price(Decimal(evidence['midpoint']))} midpoint
    between the swing low and the ${price(Decimal(evidence['peak']))} high.
    The setup-low candle on {session_date(evidence['swing_low_time'])} closed at
    ${price(Decimal(evidence['swing_low_close']))}, below the ${price(lp)} LP.
    The bullish formation reclaimed the LP on bar {int(evidence['confirmation_bar'])}, counting the sweep as bar one.</p>
    <p>The execution formation spans ${price(Decimal(evidence['formation_low']))} to
    ${price(Decimal(evidence['formation_high']))}. Its entry range is ${floor} to ${ceiling}.
    The sell stop is one cent below the setup low of ${price(Decimal(evidence['swing_low']))}.</p></details></section>"""


def candlesticks(bars, levels, pivot, confirmation=None, fills=(), interval="Daily", *, retest_time=None):
    if confirmation is None:
        confirmation = len(bars)-1
    left, right, top, bottom = 54, 520, 22, 250
    low = min([min(b[1] for b in bars), *(float(v) for _,v,_ in levels)])
    high = max([max(b[2] for b in bars), *(float(v) for _,v,_ in levels)])
    pad = max((high-low)*0.09, high*0.0001)
    low, high = low-pad, high+pad

    def y(value):
        return bottom - (float(value)-low)/(high-low)*(bottom-top)

    dx = (right-left)/len(bars)
    chart = [f'<svg class="candles" viewBox="0 0 684 286" role="img" aria-label="{interval} candlesticks with signal and trade levels">']
    for i in range(5):
        val = low+(high-low)*i/4
        h = y(val)
        chart.append(f'<path d="M{left} {h:.2f}H{right}" stroke="#e4eae9"/><text x="47" y="{h+4:.2f}" text-anchor="end">{price(val)}</text>')
    for i, (stamp, candle_low, candle_high, opening, close) in enumerate(bars):
        x = left+(i+0.5)*dx
        color = "#087d72" if close >= opening else "#b55b53"
        if i == confirmation:
            chart.append(f'<rect x="{x-dx/2:.2f}" y="{top}" width="{dx:.2f}" height="{bottom-top}" fill="#153b5c" opacity=".065"/>')
        chart.append(f'<g><title>{session_date(stamp)} · O {price(opening)} · H {price(candle_high)} · L {price(candle_low)} · C {price(close)}</title>'
                     f'<path d="M{x:.2f} {y(candle_high):.2f}V{y(candle_low):.2f}" stroke="{color}"/>'
                     f'<rect x="{x-dx*0.28:.2f}" y="{min(y(opening),y(close)):.2f}" width="{dx*0.56:.2f}" height="{max(1.3,abs(y(opening)-y(close))):.2f}" fill="{color}"/></g>')
    last_label = 0
    for name, val, color in sorted(levels, key=lambda item: -item[1]):
        h = y(val)
        label = max(h,last_label+19)
        last_label = label
        start = left+((pivot if name == "LP" else confirmation)+0.5)*dx
        chart.append(f'<circle cx="{start:.2f}" cy="{h:.2f}" r="3" fill="{color}"/>'
                     f'<path d="M{start:.2f} {h:.2f}H{right+3}L{right+12} {label:.2f}h5" fill="none" stroke="{color}" stroke-dasharray="3 2"/>'
                     f'<text x="{right+20}" y="{label+4:.2f}" style="fill:{color};font-weight:650">{name} {price(val)}</text>')
    indices = {b[0]: i for i, b in enumerate(bars)}
    if retest_time in indices:
        i = indices[retest_time]
        x, h = left+(i+0.5)*dx, y(bars[i][1])
        chart.append(f'<circle cx="{x:.2f}" cy="{h:.2f}" r="4" fill="white" stroke="#7352aa" stroke-width="2">'
                     f'<title>LP retest {session_date(retest_time)} at ${price(bars[i][1])}</title></circle>')
    for side, stamp, value in fills:
        x, h = left+(indices[stamp]+0.5)*dx, y(value)
        offset, color = (9, "#175d85") if side == "Buy" else (-9, "#93324a")
        label_y = h+offset+(11 if side == "Buy" else -3)
        chart.append(f'<g><title>{side} fill {session_date(stamp)} at ${price(value)}</title>'
                     f'<path d="M{x:.2f} {h:.2f} l-5 {offset} h10 z" fill="{color}" stroke="white"/>'
                     f'<text x="{x:.2f}" y="{label_y:.2f}" text-anchor="middle" '
                     f'style="fill:{color};font-weight:bold">{side}</text></g>')
    for i, anchor in ((0,"start"),(len(bars)-1,"end")):
        chart.append(f'<text x="{left if i==0 else right}" y="280" text-anchor="{anchor}">{session_date(bars[i][0])}</text>')
    return "".join(chart) + "</svg>"
