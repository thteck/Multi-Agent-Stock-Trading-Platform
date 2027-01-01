"""Read training snapshots and send local controls to the simulation worker."""
import json
import secrets
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from html import escape
from math import isfinite
from pathlib import Path
from statistics import median

from journal_view import number
from strategy_review import BACKTEST_RISK, ENTRY_RULES


_TOKEN = secrets.token_urlsafe(32)
_BUTTONS = {"start": "Start training", "pause": "Pause", "resume": "Resume", "stop": "Stop"}
_ACTIONS = {"ready": "start", "running": "pause stop", "paused": "resume stop",
            "stopped": "resume", "error": "resume"}
_METHODS = ("RL", "PPO", "Bayesian", "Ensemble")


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


def _plot(title, series, first, last, *, dollars=False, history=(), by_method=False):
    """Leave gaps at undefined scores, but skip another method's turn in a rotation."""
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
        legend.append(f'<label class="line-{index}"><input type="checkbox" checked data-line="{index}" '
                      f'data-preserve="{_text(title)}-{index}">{_text(name)}</label>')
        path, points = [], []
        command = "M"
        for i, value in enumerate(data):
            if by_method and history[i]["method"] != name:
                continue
            if value is None or not isfinite(value):
                command = "M"
                continue
            x = 76 + 434 * i / (length - 1) if length > 1 else 293
            y = 14 + 144 * (high - value) / (high - low)
            path.append(f"{command}{x:.1f},{y:.1f}")
            if history or length <= 60 or command == "M" or i == len(data) - 1:
                detail = ""
                if history:
                    item = history[i]
                    detail = f'Cycle {_text(item["cycle"])} · '
                    if item.get("seed") is not None:
                        detail += f'Seed {_text(item["seed"])} · '
                formatted = f"${value:,.2f}" if dollars else number(value)
                points.append(f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3">'
                              f'<title>{detail}{_text(name)} · {formatted}</title></circle>')
            command = "L"
        drawing.append(f'<g class="line-{index}"><path d="{" ".join(path)}"/>{"".join(points)}</g>')
    if length == 1:
        drawing.append(f'<text x="293" y="181" text-anchor="middle">{_text(first)}</text>')
    else:
        drawing.append(f'<text x="76" y="181">{_text(first)}</text>'
                       f'<text x="510" y="181" text-anchor="end">{_text(last)}</text>')
    note = ('<p>Each point represents one trial, including ineligible trials. '
            'Use the legend to isolate a method.</p>' if by_method else '')
    return f'''<section class="learning-plot"><h2>{title}</h2>{note}
        <div class="learning-legend">{"".join(legend)}</div>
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
    explanation = ""
    if result.get("rejections"):
        explanation = '<div class="learning-rejection">' + " · ".join(map(_text, result["rejections"])) + '</div>'
    return f'<span class="learning-caution">{reason}</span>{explanation}'


def _table(title, columns, cells, note=""):
    title = _text(title)
    headings = "".join(f'<th scope="col">{column}</th>' for column in columns)
    return f'''<section class="account-table"><h2>{title}</h2>{note}
        <div class="account-scroll" role="region" aria-label="{title}" tabindex="0">
        <table aria-label="{title}"><thead><tr>{headings}</tr></thead>
        <tbody>{"".join(cells)}</tbody></table></div></section>'''


def _comparisons(results, minimum, enhanced=False):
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
    if enhanced:
        note += ("<p>Every validation window must stay within the drawdown limit. "
                 "At least half of the windows must be profitable, including the latest.</p>")
    return _table("Entry rules and risk-to-reward ratios",
                  ("Rank", "Entry rule", "Risk to reward", "Risk per trade", "Validation Sharpe",
                   "Selection", "Closed trades", "Net return", "Max drawdown", "Training Sharpe"), cells, note)


def _results(title, rows, *, final=False, minimum=None):
    cells = []
    show_seed = not final and any(result and result.get("seed") is not None for _, result in rows)
    for label, result in rows:
        if result is None:
            continue
        seed = f'<td>{_text(result.get("seed"))}</td>' if show_seed else ""
        training = "" if final else (
            f'<td class="learning-rule">{_text(result.get("arrangement"))}</td>'
            f'<td>{_eligibility(result, minimum)}</td><td>{number(result.get("train_sharpe"))}</td>')
        cells.append(f'''<tr><td>{_text(label)}</td><td>{_text(result.get("method"))}</td>
            {seed}{training}<td>{number(result.get("sharpe"))}</td>
            <td>{_percent(result.get("roi"))}</td><td>{_percent(result.get("drawdown"))}</td>
            <td>{_text(result.get("fills"))}</td><td>{_text(result.get("closed"))}</td></tr>''')
    if not cells:
        return ""
    columns = ("Test Sharpe",) if final else ("Arrangement", "Selection", "Training Sharpe", "Validation Sharpe")
    if show_seed:
        columns = ("Seed", *columns)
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


def _bar(value, maximum=1):
    """A compact proportion next to its readable value, including over-limit cases."""
    if value is None or not maximum:
        return ""
    style = " over-limit" if value > maximum else ""
    width = max(0, min(100, 100 * value / maximum))
    return (f'<span class="learning-bar{style}" aria-hidden="true">'
            f'<i style="width:{width:.2f}%"></i></span>')


def _method_summary(history, stats):
    """Show whole-run counts alongside recent scores without extrapolating from the sample."""
    cells = []
    for method in _METHODS:
        item = stats.get(method)
        if not item:
            continue
        trials, eligible = item["trials"], item["eligible"]
        reasons = sorted(item.get("rejections", {}).items(), key=lambda pair: -pair[1])
        causes = " · ".join(f'{_text(reason)} ({n:,})' for reason, n in reasons) or "—"
        seeds = " · ".join(f'Seed {_text(seed)} {data["eligible"]:,}/{data["trials"]:,}'
                            for seed, data in item.get("seeds", {}).items())
        breakdown = f'<small class="learning-seeds">{seeds}</small>' if seeds else ""
        cells.append(f'''<tr><td>{method}</td><td>{eligible:,} / {trials:,}
            {_bar(eligible, trials)}{breakdown}</td><td class="learning-rule">{causes}</td></tr>''')
    if not cells:
        return ""
    note = "<p>Totals cover the whole run. One trial can fail several checks.</p>"
    summary = _table("Eligibility by method", ("Method", "Eligible / trials", "Rejection reasons"), cells, note)
    if not history:
        return summary
    series = [(name, [item.get("sharpe") if item["method"] == name else None for item in history]
               if any(item["method"] == name for item in history) else []) for name in _METHODS]
    chart = _plot("Validation Sharpe by method", series, f'Cycle {history[0]["cycle"]}',
                  f'Cycle {history[-1]["cycle"]}', history=history, by_method=True)
    return f'<div class="learning-charts">{chart}{summary}</div>'


def _training_health(history):
    groups = defaultdict(list)
    for result in history:
        if result.get("seed") is not None:
            groups[result["method"], result.get("entry_rule"), result["seed"]].append(result)
    if not groups:
        return ""
    cells = []
    stalled = 0
    for (method, rule, seed), items in groups.items():
        last = items[-1]
        diagnostics = last.get("diagnostics") or {}
        scores = [item["sharpe"] for item in items if item.get("sharpe") is not None]
        typical = number(median(scores)) if scores else "—"
        rate = diagnostics.get("learning_rate")
        entropy = diagnostics.get("entropy")
        stale = _text(diagnostics.get("stale_steps"))
        if diagnostics.get("stagnant"):
            stalled += 1
            stale = f'<strong class="learning-caution">Stagnant · {stale}</strong>'
        if diagnostics.get("restarted"):
            stale += " · Exploration restarted"
        cells.append(f'''<tr><td>{_text(method)}</td><td>{_text(ENTRY_RULES.get(rule, rule))}</td>
            <td>{_text(seed)}</td><td>{len(items)}</td><td>{typical}</td>
            <td>{_text(last["cycle"])}</td><td>{_percent(entropy)}{_bar(entropy)}</td>
            <td>{format(rate, ".5g") if rate is not None else "—"}</td>
            <td>{_text(diagnostics.get("decisions"))}</td><td>{stale}</td></tr>''')
    alert = ""
    if stalled:
        alert = f'<p class="learning-caution" role="status">Stagnation detected in {stalled} of {len(groups)} groups.</p>'
    note = f'''{alert}<p>Grouped by method, entry rule and seed over the latest {len(history)} cycles.
        Median validation Sharpe includes every defined score. Other diagnostics show the latest update
        on the last training window. Higher entropy means a wider spread of action probabilities.
        Stale updates count consecutive trials without a better training reward.</p>'''
    return _table("Training by seed",
                  ("Method", "Entry rule", "Seed", "Trials", "Median Sharpe", "Latest cycle",
                   "Action entropy", "Learning rate", "Decisions", "Stale updates"), cells, note)


def _walk_forward(current, best, maximum):
    candidates = [("Latest", current)]
    if best.get("cycle") != current.get("cycle"):
        candidates.append(("Selected", best))
    cells = []
    has_risk = any(f.get("max_held") is not None for _, r in candidates for f in r.get("folds", []))
    has_drawdown = any(f.get("train_drawdown") is not None for _, r in candidates for f in r.get("folds", []))
    for label, result in candidates:
        for index, fold in enumerate(result.get("folds", []), 1):
            train, valid = fold.get("train_drawdown"), fold.get("validation_drawdown")
            failures = " · ".join(map(_text, fold.get("rejections", []))) or "—"
            risk = ""
            if has_risk:
                risk = f'<td>{_text(fold.get("max_held"))}</td><td>{_text(fold.get("train_risk_skips"))}</td>'
            cells.append(f'''<tr><td>{label} · {_text(result.get("cycle"))}</td><td>{index}</td>
                <td>{number(fold.get("training"))}</td><td>{number(fold.get("validation"))}</td>
                <td>{_percent(train)}{_bar(train, maximum)}</td><td>{_percent(valid)}{_bar(valid, maximum)}</td>
                <td>{_percent(fold.get("train_roi"))}</td><td>{_percent(fold.get("validation_roi"))}</td>
                <td>{_text(fold.get("train_closed"))}</td><td>{_text(fold.get("closed"))}</td>
                <td>{number(fold.get("reward"))}</td>{risk}<td class="learning-rule">{failures}</td></tr>''')
    if not cells:
        return ""
    limit = (f"Drawdown bars fill at {_percent(maximum)}. Amber marks a breach. "
             if has_drawdown else "This archive predates per-window drawdown records. ")
    note = f'<p>{limit}The final test uses only the selected candidate’s last policy.</p>'
    columns = ("Peak positions in training", "Training risk blocks") if has_risk else ()
    return _table("Walk-forward stability",
                  ("Cycle", "Window", "Train Sharpe", "Validation Sharpe", "Train drawdown",
                   "Validation drawdown", "Train return", "Validation return", "Train closed",
                   "Validation closed", "Train reward", *columns, "Failed checks"), cells, note)


def _decisions(result, label):
    actions, regimes = result.get("actions") or {}, result.get("regimes") or {}
    examples = result.get("examples") or []
    if not actions and not regimes and not examples:
        return ""
    cycle = result["cycle"]
    title = f'{label} · {_text(result["method"])} · Cycle {_text(cycle)}'
    panels, decisions = [], ""
    if actions:
        total = sum(actions.values())
        skips = result.get("risk_skips")
        blocked = f" Portfolio limits blocked {skips:,} orders." if skips is not None else ""
        lines = "".join(f'''<li><span>{_text(action)}</span>{_bar(count, total)}<strong>{count:,}</strong></li>'''
                        for action, count in sorted(actions.items(), key=lambda pair: -pair[1]))
        panels.append(f'''<section><h2>Validation actions</h2>
            <p>{total:,} decisions, including skips and orders that did not fill.{blocked}</p>
            <ul class="learning-actions">{lines}</ul></section>''')
    if regimes:
        cells = [f'''<tr><td>{_text(regime.capitalize())}</td><td>{_text(values.get("days"))}</td>
                  <td>{_percent(values.get("roi"))}</td><td>{number(values.get("sharpe"))}</td></tr>'''
                 for regime, values in regimes.items()]
        panels.append(_table(f"Market regimes · Cycle {cycle}",
                             ("Regime", "Days", "Net return", "Sharpe"), cells,
                             "<p>Validation returns grouped by market conditions at the previous close.</p>"))
    if examples:
        cells = [f'''<tr><td>{_text(item.get("date"))}</td><td>{_text(item.get("symbol"))}</td>
            <td>{_text(item.get("regime"))}</td><td>{_text(item.get("action"))}</td>
            <td class="learning-rule">{_text(item.get("reason"))}</td></tr>''' for item in examples]
        decisions = _table(f"Decision examples · Cycle {cycle}", ("Date", "Symbol", "Regime", "Action", "Reason"), cells)
    return f'''<details class="learning-decisions" data-preserve="{label}"{" open" if label == "Latest" else ""}>
        <summary>{title}</summary><div class="learning-charts">{"".join(panels)}</div>{decisions}</details>'''


def _report(run):
    baseline, current, best = (run.get(key) or {} for key in ("baseline", "current", "best"))
    minimum = run.get("min_trades")
    start, end = run.get("validation_start"), run.get("validation_end")
    history = (run.get("history") or [])[-100:]
    windows = run.get("folds_count") or len(current.get("folds", [])) or 2
    limits = ""
    if run.get("enhanced"):
        limits = (f'<p>Up to {_text(run.get("max_positions"))} positions · '
                  f'Open risk limit {_percent(run.get("max_open_risk"))} · '
                  f'Slippage {_text(run.get("slippage_bps"))} bps per side. '
                  'Gap stops use the opening price. Targets fill at the limit.</p>')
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
                          f'Cycle {history[-1]["cycle"]}', history=history)
                  + _plot("Validation equity · USD", equity, start, end, dollars=True) + '</div>')
    leaders = sorted(run.get("leaders", {}).values(), key=lambda r: -r["sharpe"])
    selection = _results("Model comparison", [
        ("Original DR1", baseline or None), (f'Latest · {current.get("cycle")}', current or None),
        (f'Best · {best.get("cycle")}', best or None),
        *((f'Method leader · {row["cycle"]}', row) for row in leaders if row["method"] != best.get("method"))
    ], minimum=minimum)
    recent = _results("Recent cycles", [(item["cycle"], item) for item in reversed(history)], minimum=minimum)
    rules = _comparisons(run.get("comparisons"), minimum, run.get("enhanced"))
    methods = _method_summary(history, run.get("method_stats") or {})
    windows_table = _walk_forward(current, best, run.get("max_drawdown"))
    health = _training_health(history)
    decisions = _decisions(current, "Latest")
    if best.get("cycle") != current.get("cycle"):
        decisions += _decisions(best, "Selected")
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
        · Cost {_text(run.get("cost_bps"))} bps per side</p>{limits}
        <dl>{cards}</dl>
        {_selection(best, run.get("target"), minimum, frozen=bool(run.get("test")) or not run.get("compatible", True))}
        <p>{change}Validation pools {_text(windows)} consecutive walk-forward windows. Each starts in cash.
        Training Sharpe uses the latest expanding training window.</p>
        {diagnostic}
        <p>A dash means no result or insufficient variation in daily returns.</p></section>
        {charts}{methods}{selection}{test}{windows_table}{health}{decisions}{rules}{recent}'''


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
    state = run["state"] if run.get("compatible", True) else "archived"
    actions = "" if run.get("test") else _ACTIONS.get(state, "")
    if state == "archived":
        message = '''<p class="learning-note learning-archived"><strong>Training code changed.</strong>
            This saved run is read-only. Prepare a new experiment under Terminal commands.
            Cached market prices require the original date range. The archive stays intact.</p>'''
    else:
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
        seeds = ""
        if run.get("seeds"):
            seeds = f' · Seeds {", ".join(map(_text, run["seeds"]))}'
        body = f'''<section class="learning-run"><div>
            <strong>{_text(run.get("source"))} · {symbols}{excluded} · {_text(mode)}</strong>
            <p>{_text(run.get("start"))} to {_text(run.get("end"))}{seeds}</p></div>
            <div><strong>{count}</strong><p>{elapsed} compute time</p></div>{progress}{note}</section>'''
        if run.get("baseline"):
            body += _report(run)
    return f'<div id="learning-status" data-actions="{actions}" data-state="{_text(state)}">{message}{body}</div>'


def _commands(run):
    """Keep the guide outside the status fragment so polling preserves focus and selection."""
    archived = not run.get("compatible", True)
    expanded = run["state"] == "empty" or archived
    end = datetime.now(timezone.utc).date() - timedelta(days=1)
    start = end - timedelta(days=5 * 365)
    options = ("--mode search --limit 240 --folds 4 --seeds 42 43 44 "
               "--max-positions 5 --max-open-risk 0.03 --slippage-bps 2")
    prepare = f"prepare --market --start {start} --end {end} {options}"
    offline = ""
    if (run.get("source") or "").startswith("US listings") and run.get("start") and run.get("end"):
        cached_start, cached_end = date.fromisoformat(run["start"]), date.fromisoformat(run["end"])
        cached = f"prepare --market --start {cached_start} --end {cached_end} {options} --offline"
        offline = f'''<label hidden><input type="checkbox" id="learning-offline" value="{cached}"
            {"checked" if archived else ""}> Use cached prices · {cached_start} to {cached_end}</label>'''
    windows = Path(__file__).parent / ".venv" / "Scripts" / "python.exe"
    use_venv = windows.is_file()
    # A dashboard launched via pyenv's pythonw can work even when its shell shim has no version.
    version = ".".join(map(str, sys.version_info[:3]))
    pyenv = ""
    if (sys.platform == "win32" and Path(sys.executable).parent ==
            Path.home() / ".pyenv" / "pyenv-win" / "versions" / version):
        invocation = _text(fr'& "$HOME\.pyenv\pyenv-win\versions\{version}\python.exe"')
        pyenv = f'''<label hidden><input type="checkbox" id="learning-pyenv" value="{invocation}"
            {"" if use_venv else "checked"}> Use pyenv {version} in PowerShell</label>'''

    def command(label, args):
        return f'''<div class="learning-command"><strong>{label}</strong>
            <code>python learning.py {args}</code>
            <button type="button" hidden title="Copy {label.lower()} command" aria-live="polite">Copy</button></div>'''

    return f'''<details class="learning-commands"{' open' if expanded else ''}>
        <summary>Terminal commands <span>Prepare, train and test</span></summary>
        <div class="learning-command-intro">
            <p>Run commands from the project folder. Adjust the dates before preparing a new experiment.</p>
            <label hidden><input type="checkbox" id="learning-venv"
                value=".\\.venv\\Scripts\\python.exe"{' checked' if use_venv else ''}>
            Use Windows .venv</label>{pyenv}{offline}
        </div>
        {command("Prepare full market", prepare)}
        <p>This starts a new archive entry with four validation windows and three seeds.
        The default search stops after 240 cycles. For continuous training, use
        <code>--mode search --limit 0</code> instead of <code>--mode search --limit 240</code>.
        Keep previously tested dates out of a fresh final test.</p>
        <div id="learning-workflow"{' hidden' if archived else ''}>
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
        </div>
    </details>'''


def learning_page():
    from learning import status

    run = status()
    state = "No data" if run["state"] == "empty" else run["state"].capitalize()
    if not run.get("compatible", True):
        state = "Archived"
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
        {_commands(run)}
        {learning_status(run)}</div><script>{script}</script>'''
