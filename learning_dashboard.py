"""Read training snapshots and send local controls to the simulation worker."""
import json
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from html import escape
from math import isfinite
from pathlib import Path

from journal_view import number
from strategy_review import BACKTEST_RISK, ENTRY_RULES


_TOKEN = secrets.token_urlsafe(32)
_BUTTONS = {"start": "Start training", "pause": "Pause", "resume": "Resume", "stop": "Stop"}
_ACTIONS = {"ready": "start", "running": "pause stop", "paused": "resume stop",
            "stopped": "resume", "error": "resume"}


def request_control(token, action):
    # The host and Origin have already been checked by the dashboard handler.
    if not token or not token.isascii() or not secrets.compare_digest(token, _TOKEN) or action not in _BUTTONS:
        return None
    from learning import control
    try:
        control(action)
    except ValueError as exc:
        return {"error": str(exc)}
    except (OSError, sqlite3.Error):
        return {"error": "The worker could not update the run. Check the local training files."}
    return {"ok": True}


def _text(value):
    return escape(str(value)) if value is not None else "—"


def _percent(value):
    return f"{value:.2%}" if value is not None else "—"


def _plot(title, series, first, last, *, dollars=False):
    """Two aligned series. Leave gaps where a Sharpe ratio is undefined."""
    values = [v for _, data in series for v in data if v is not None and isfinite(v)]
    if not values:
        return f'<section><h2>{title}</h2><p>Waiting for measurable results.</p></section>'
    low, high = min(values), max(values)
    if high == low:
        low, high = low - 1, high + 1
    length = max(len(data) for _, data in series)
    legend, drawing = [], []
    for i in range(5):
        tick = high - i * (high - low) / 4
        label = f"${tick:,.0f}" if dollars else number(tick)
        y = 14 + 36 * i
        drawing.append(f'<line x1="76" x2="510" y1="{y}" y2="{y}"/>'
                       f'<text x="68" y="{y+4}" text-anchor="end">{label}</text>')
    for index, (name, data) in enumerate(series):
        if not data:
            continue
        legend.append(f'<span class="line-{index}">{name}</span>')
        path, points = [], []
        command = "M"
        for i, value in enumerate(data):
            if value is None or not isfinite(value):
                command = "M"
                continue
            x = 76 + 434 * i / (length - 1) if length > 1 else 293
            y = 14 + 144 * (high - value) / (high - low)
            path.append(f"{command}{x:.1f},{y:.1f}")
            if length <= 60 or command == "M" or i == len(data) - 1:
                points.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3">'
                              f'<title>{name} · {number(value)}</title></circle>')
            command = "L"
        drawing.append(f'<g class="line-{index}"><path d="{" ".join(path)}"/>{"".join(points)}</g>')
    if length == 1:
        drawing.append(f'<text x="293" y="181" text-anchor="middle">{_text(first)}</text>')
    else:
        drawing.append(f'<text x="76" y="181">{_text(first)}</text>'
                       f'<text x="510" y="181" text-anchor="end">{_text(last)}</text>')
    return f'''<section><h2>{title}</h2><div class="learning-legend">{"".join(legend)}</div>
        <svg class="learning-chart" viewBox="0 0 524 190" role="img" aria-label="{title}">
        {"".join(drawing)}</svg></section>'''


def _eligibility(result, minimum):
    if result.get("eligible") is None:
        return "—"
    if result["eligible"]:
        return '<span class="positive">Eligible</span>'
    reason = "Ineligible"
    if minimum and result.get("closed", minimum) < minimum:
        reason = "Too few trades"
    return f'<span class="learning-caution">{reason}</span>'


def _table(title, columns, cells, note=""):
    headings = "".join(f'<th scope="col">{column}</th>' for column in columns)
    return f'''<section class="account-table"><h2>{title}</h2>{note}
        <div class="account-scroll" role="region" aria-label="{title}" tabindex="0">
        <table aria-label="{title}"><thead><tr>{headings}</tr></thead>
        <tbody>{"".join(cells)}</tbody></table></div></section>'''


def _comparisons(results, minimum):
    if not results:
        return ""
    cells = []
    ranked = sorted(results, key=lambda row: (row["sharpe"] is None, -(row["sharpe"] or 0)))
    for rank, item in enumerate(ranked, 1):
        rule = ENTRY_RULES.get(item["entry_rule"], item["entry_rule"])
        risk = float(BACKTEST_RISK) * item["risk"]
        cells.append(f'''<tr><td>{rank}</td><td class="learning-rule">{_text(rule)}</td>
            <td>1:{item["target_r"]:g}</td><td>${risk:,.0f}</td>
            <td>{number(item.get("sharpe"))}</td><td>{_eligibility(item, minimum)}</td>
            <td>{_text(item["closed"])}</td><td>{_percent(item.get("roi"))}</td>
            <td>{_percent(item.get("drawdown"))}</td><td>{number(item.get("train_sharpe"))}</td></tr>''')
    note = f'''<p>Fixed rules ranked by validation Sharpe. Risk and reward are planned amounts before costs.
        A high Sharpe from a few trades can be misleading. Each training window and pooled validation
        must have at least {_text(minimum)} closed trades, a positive return and drawdown within the limit.
        Each validation window needs at least one closed trade.</p>'''
    return _table("Entry rules and risk-to-reward ratios",
                  ("Rank", "Entry rule", "Risk to reward", "Risk per trade", "Validation Sharpe",
                   "Selection", "Closed trades", "Net return", "Max drawdown", "Training Sharpe"), cells, note)


def _results(title, rows, *, final=False, minimum=None):
    cells = []
    for label, result in rows:
        if result is None:
            continue
        training = "" if final else (
            f'<td class="learning-rule">{_text(result.get("arrangement"))}</td>'
            f'<td>{_eligibility(result, minimum)}</td><td>{number(result.get("train_sharpe"))}</td>')
        cells.append(f'''<tr><td>{_text(label)}</td><td>{_text(result.get("method"))}</td>
            {training}<td>{number(result.get("sharpe"))}</td>
            <td>{_percent(result.get("roi"))}</td><td>{_percent(result.get("drawdown"))}</td>
            <td>{_text(result.get("fills"))}</td><td>{_text(result.get("closed"))}</td></tr>''')
    if not cells:
        return ""
    columns = ("Test Sharpe",) if final else ("Arrangement", "Selection", "Training Sharpe", "Validation Sharpe")
    return _table(title, ("Run", "Method", *columns, "Net return", "Max drawdown", "Fills", "Closed trades"), cells)


def _selection(best, target, minimum, *, frozen=False):
    summary = ""
    if best.get("method") == "DR1":
        detail = f' · {_text(best["arrangement"])}' if best.get("arrangement") else ""
        summary = (f'<p class="learning-selected"><strong>Original DR1 retained</strong>{detail}'
                   ' · No eligible improvement yet.</p>')
    elif best.get("arrangement"):
        summary = (f'<p class="learning-selected"><strong>Selected arrangement</strong> · '
                   f'{_text(best["arrangement"])} · {_eligibility(best, minimum)}</p>')
    if target is None:
        return summary
    actual = ""
    if best.get("sharpe") is None or best.get("eligible") is False:
        label, style = "Awaiting an eligible result", "learning-caution"
    elif best["sharpe"] >= target:
        label, style = "Minimum reached", "positive"
    else:
        label, style = "Below minimum", "learning-caution"
        if number(best["sharpe"]) == number(target):
            actual = f' (best {best["sharpe"]:.6g} before rounding)'
    note = "" if frozen else "Training keeps searching for improvements after reaching this threshold."
    return f'''{summary}<p><strong class="{style}">{label}</strong> · Minimum Sharpe {number(target)}{actual}.
        {note}</p>'''


def _report(run):
    baseline, current, best = (run.get(key) or {} for key in ("baseline", "current", "best"))
    minimum = run.get("min_trades")
    start, end = run.get("validation_start"), run.get("validation_end")
    history = (run.get("history") or [])[-100:]
    metrics = (("DR1 Sharpe", number(baseline.get("sharpe"))),
               ("Latest Sharpe", number(current.get("sharpe"))),
               ("Best Sharpe", number(best.get("sharpe"))),
               ("Selected net return", _percent(best.get("roi"))),
               ("Selected max drawdown", _percent(best.get("drawdown"))))
    cards = "".join(f'<div><dt>{label}</dt><dd>{value}</dd></div>' for label, value in metrics)
    change = ""
    if baseline.get("sharpe") is not None and best.get("sharpe") is not None:
        delta = best["sharpe"] - baseline["sharpe"]
        change = f'<strong>Best Sharpe vs DR1 {delta:+.2f}</strong> · '
    charts = ""
    if history:
        progress = [("Training", [item.get("train_sharpe") for item in history]),
                    ("Validation", [item.get("sharpe") for item in history]),
                    ("Best retained", [item.get("selected_sharpe") for item in history])]
        equity = [("DR1", baseline.get("curve", [])), ("Best", best.get("curve", []))]
        charts = ('<div class="learning-charts">'
                  + _plot("Annualized Sharpe by cycle", progress, f'Cycle {history[0]["cycle"]}',
                          f'Cycle {history[-1]["cycle"]}')
                  + _plot("Validation equity · USD", equity, start, end, dollars=True) + '</div>')
    leaders = sorted(run.get("leaders", {}).values(), key=lambda r: -r["sharpe"])
    selection = _results("Model comparison", [
        ("Original DR1", baseline or None), (f'Latest · {current.get("cycle")}', current or None),
        (f'Best · {best.get("cycle")}', best or None),
        *((f'Method leader · {row["cycle"]}', row) for row in leaders if row["method"] != best.get("method"))
    ], minimum=minimum)
    recent = _results("Recent cycles", [(item["cycle"], item) for item in reversed(history)], minimum=minimum)
    rules = _comparisons(run.get("comparisons"), minimum)
    if run.get("test"):
        comparisons = [("Original DR1", run.get("test_baseline"))]
        if incumbent := run.get("test_incumbent"):
            comparisons.append((f'Prior default · Run {incumbent["run_id"]}', incumbent))
        comparisons.append(("Selected", run["test"]))
        test = _results("Final test", comparisons, final=True)
    else:
        test = (f'<p>Final test · {_text(run.get("test_start"))} to {_text(run.get("end"))}. '
                'The selected model must beat DR1 and any previous winner on the same dates and costs.</p>')
    active = run.get("backtest_model")
    default = "Original DR1 · Either signal"
    if active:
        default = (f'{_text(active["method"])} · {_text(ENTRY_RULES[active["entry_rule"]])} · '
                   f'Run {_text(active["run_id"])} · Test Sharpe {active["sharpe"]:.3f}')
    gross = ""
    if run.get("full_gross_sharpe") is not None:
        gross = (f'<p>Full-period DR1 Sharpe before costs <strong>{number(run["full_gross_sharpe"])}</strong>. '
                 'Validation uses a shorter period and includes configured costs.</p>')
    diagnostic = ""
    if run.get("dsr") is not None:
        diagnostic = (f'<p><strong>Deflated Sharpe probability {_percent(run["dsr"])}</strong> · '
                      'This exploratory estimate assumes independent trials, although rule comparisons '
                      'and training cycles can be correlated.</p>')
    return f'''<p class="learning-note"><a href="/backtest"><strong>Backtesting default</strong></a>
        · {default}</p>{gross}<section class="learning-summary">
        <h2>Validation · {_text(start)} to {_text(end)}</h2>
        <p>Drawdown limit {_percent(run.get("max_drawdown"))}
        · Cost {_text(run.get("cost_bps"))} bps per side</p>
        <dl>{cards}</dl>
        {_selection(best, run.get("target"), minimum, frozen=bool(run.get("test")))}
        <p>{change}Validation pools two consecutive walk-forward windows. Each starts in cash.
        Training Sharpe uses the latest expanding training window.</p>
        {diagnostic}
        <p>A dash means no result or insufficient variation in daily returns.</p></section>
        {charts}{selection}{test}{rules}{recent}'''


def _sync_summary(run):
    """Show the mirror's local receipt. The dashboard never needs a cloud key."""
    if not run.get("id"):
        return ""
    from learning import ROOT
    path = ROOT / "sync-status.json"
    try:
        report = json.loads(path.read_text(encoding="utf-8"))
        state = {"running": "Automatic sync", "retrying": "Retrying", "stopped": "Stopped",
                 "error": "Sync error"}[report["state"]]
        if report["state"] in ("running", "retrying") and time.time() - report["updated"] > 660:
            state = "No recent update"
        cycles = report["cycles"].get(str(run["id"]))
        detail = "Waiting for verification"
        if cycles is not None and report["checked"]:
            stamp = datetime.fromtimestamp(report["checked"]).astimezone().strftime("%d %b %Y, %H:%M:%S UTC%z")
            scores = report.get("score_cycles", {}).get(str(run["id"]), cycles)
            pending = run["cycles"] - scores
            suffix = f"{pending:,} pending" if pending >= 0 else "Refresh to compare"
            detail = f"Scores through cycle {scores:,} · {suffix} · Recovery checkpoint {cycles:,} · {stamp}"
    except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return ""
    return f'<p class="learning-note"><strong>Supabase · {state}</strong> · {_text(detail)}</p>'


def learning_status(run=None):
    if run is None:
        from learning import status
        run = status()
    state = run["state"]
    actions = "" if run.get("test") else _ACTIONS.get(state, "")
    message = f'<p class="learning-note">{_text(run["message"])}</p>' if run.get("message") else ""
    message += _sync_summary(run)
    if state == "empty":
        body = '''<p class="learning-note">Preparation checks all supported US listings.
            Training, validation and testing share the stocks with usable history.
            The final test uses the last 20% of trading sessions.
            Review the symbol and exclusion counts here before starting training.</p>'''
    else:
        cycles, limit = int(run.get("cycles", 0)), int(run.get("limit", 0))
        count = f"{cycles:,} of {limit:,} cycles" if limit else f"{cycles:,} cycles · Continuous"
        progress = f'<progress max="{limit}" value="{cycles}" aria-label="Cycles"></progress>' if limit else ""
        elapsed = timedelta(seconds=int(run.get("elapsed", 0)))
        mode = "Entry rule search" if run.get("mode") == "search" else ENTRY_RULES.get(run.get("mode"))
        excluded = f' · {_text(run["excluded"])} excluded' if run.get("excluded") is not None else ""
        skipped = [name for key, name in ENTRY_RULES.items() if key not in run.get("trainable", ENTRY_RULES)]
        note = ""
        if skipped and run.get("mode") == "search":
            note = (f'<p>Fixed comparison only for {_text(", ".join(skipped))}. Too few setups '
                    'in the first training window to meet the closed trade minimum.</p>')
        symbols = "1 symbol" if run.get("symbols") == 1 else f'{_text(run.get("symbols"))} symbols'
        body = f'''<section class="learning-run"><div>
            <strong>{_text(run.get("source"))} · {symbols}{excluded} · {_text(mode)}</strong>
            <p>{_text(run.get("start"))} to {_text(run.get("end"))}</p></div>
            <div><strong>{count}</strong><p>{elapsed} compute time</p></div>{progress}{note}</section>'''
        if run.get("baseline"):
            body += _report(run)
    return f'<div id="learning-status" data-actions="{actions}" data-state="{_text(state)}">{message}{body}</div>'


def _commands(expanded):
    """Keep the guide outside the status fragment so polling preserves focus and selection."""
    end = datetime.now(timezone.utc).date() - timedelta(days=1)
    start = end - timedelta(days=5 * 365)
    prepare = f"prepare --market --start {start} --end {end} --mode search --limit 0"
    windows = Path(__file__).parent / ".venv" / "Scripts" / "python.exe"

    def command(label, args):
        return f'''<div class="learning-command"><strong>{label}</strong>
            <code>python learning.py {args}</code>
            <button type="button" hidden title="Copy {label.lower()} command" aria-live="polite">Copy</button></div>'''

    return f'''<details class="learning-commands"{' open' if expanded else ''}>
        <summary>Terminal commands <span>Prepare, train and test</span></summary>
        <div class="learning-command-intro">
            <p>Run commands from the project folder. Adjust the dates before preparing a new experiment.</p>
            <label hidden><input type="checkbox" value=".\\.venv\\Scripts\\python.exe"{' checked' if windows.is_file() else ''}>
            Use Windows .venv</label>
        </div>
        {command("Prepare full market", prepare)}
        {command("Start training", "train")}
        <p>Keep the training terminal open. Use the dashboard or a second terminal to manage the run.</p>
        <div class="learning-command-grid">
            {command("Check progress", "status")}
            {command("Pause", "pause")}
            {command("Resume", "resume")}
            {command("Stop", "stop")}
        </div>
        <p>After at least one cycle, stop training to test a model that beat DR1 on validation.
        <strong>The final test freezes this run.</strong> A higher test Sharpe than DR1 and any previous
        winner updates <a href="/backtest">Backtesting</a> automatically if the return is positive
        and the trade count and drawdown meet the run settings.</p>
        {command("Final test", "test")}
    </details>'''


def learning_page():
    from learning import status

    run = status()
    state = "No data" if run["state"] == "empty" else run["state"].capitalize()
    controls = "".join(f'<button type="button" value="{action}" hidden>{label}</button>'
                       for action, label in _BUTTONS.items())
    script = Path(__file__).with_name("learning.js").read_text(encoding="utf-8")
    return f'''<div class="learning">
        <div class="learning-toolbar" data-token="{_TOKEN}">
        <strong id="learning-state" role="status">{_text(state)}</strong>
        <span>Local training · No broker orders</span>
        <div>{controls}</div></div>
        <noscript>Enable JavaScript for training controls and automatic updates.</noscript>
        <p id="learning-error" role="alert"></p>
        {_commands(run["state"] == "empty")}
        {learning_status(run)}</div><script>{script}</script>'''
