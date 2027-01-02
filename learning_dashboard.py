"""Read training snapshots and send local controls to the simulation worker."""
import json
import secrets
import sqlite3
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from html import escape
from math import isfinite
from pathlib import Path
from statistics import median

from journal_view import number
from strategy_review import BACKTEST_RISK, ENTRY_RULES


_TOKEN = secrets.token_urlsafe(32)
_BUTTONS = {"start", "pause", "resume", "test"}
_LOCK = threading.Lock()
_busy = _failure = _progress = None
_METHODS = ("RL", "PPO", "Bayesian", "Ensemble", "Hierarchical")


def _state(run):
    if run.get("busy"):
        return run["busy"]
    if run.get("settling"):
        return "pausing"
    return run["state"] if run.get("compatible", True) else "archived"


def _actions(run):
    state = _state(run)
    actions = {"empty": "start", "archived": "start", "ready": "start", "running": "pause",
               "paused": "resume", "stopped": "resume", "error": "resume", "completed": "start"}.get(state, "")
    if run.get("test"):
        return "start" if state in ("completed", "archived") else ""
    best = run.get("best") or {}
    if (state in ("paused", "stopped", "completed") and run.get("cycles")
            and best.get("eligible") and best.get("method") != "DR1"):
        actions += " test"
    return actions


def _cached_dates(run):
    from learning import ROOT
    if (run.get("source") == "US listings" and not run.get("test") and
            run.get("start") and run.get("end")):
        start, end = (date.fromisoformat(run[k]).isoformat() for k in ("start", "end"))
        if (ROOT / f"prices-{start}-{end}.sqlite3").is_file():
            return start, end
    return None


def _snapshot():
    from learning import status
    run = status()
    with _LOCK:
        if _busy:
            return dict(run, busy=_busy, progress=_progress)
        if _failure and _failure[0] == run.get("id", 0):
            return dict(run, failure=_failure[1])
    return run


def _report_progress(message):
    global _progress
    with _LOCK:
        _progress = message


def _background(run_id, job, kwargs):
    global _busy, _failure, _progress
    error = None
    try:
        job(**kwargs)
    except (ValueError, OSError, sqlite3.Error) as exc:
        error = (run_id, str(exc))
    except Exception:
        error = (run_id, "The local worker failed. Check the dashboard log before retrying.")
        import traceback
        traceback.print_exc()
    finally:
        with _LOCK:
            _busy, _failure, _progress = None, error, None


def request_control(token, action, run_id=None, cycle=None):
    global _busy, _failure
    # The host and Origin have already been checked by the dashboard handler.
    if not token or not token.isascii() or not secrets.compare_digest(token, _TOKEN) or action not in _BUTTONS:
        return None
    from learning import control, final_test, prepare_and_start, status
    try:
        with _LOCK:
            if _busy:
                raise ValueError("A learning operation is already in progress.")
            run = status()
            expected = run.get("id", 0)
            if run_id != str(expected) or action not in _actions(run).split():
                raise ValueError("The run changed or this action is unavailable. Review the latest status.")
            if action == "start" and cycle != str(run.get("cycles", 0)):
                raise ValueError("Review the latest experiment before starting.")
            _failure = None
            if action == "test":
                if cycle != str(run["cycles"]):
                    raise ValueError("Review the new checkpoint before testing.")
                job, kwargs = final_test, dict(expected_run=expected, expected_cycle=run["cycles"])
                _busy = "testing"
            elif action == "start" and _state(run) != "ready":
                job, kwargs = prepare_and_start, dict(expected_run=expected, cached_dates=_cached_dates(run),
                                                       progress=_report_progress)
                _busy = "preparing"
            else:
                control(action, expected_run=expected)
                return {"ok": True}
            try:
                threading.Thread(target=_background, args=(expected, job, kwargs),
                                 name=f"DR1 {_busy}", daemon=True).start()
            except RuntimeError as exc:
                _busy = None
                raise ValueError("Could not start the local worker.") from exc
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
    research = any("updates" in item for item in history)
    entry_stats = False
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
        progress = ""
        decisions = _text(diagnostics.get("decisions"))
        if research:
            trace = [(item.get("analysis") or {}).get("signature") for item in items]
            signatures = [key for key in trace if key]
            repeats = f'{len(signatures) - len(set(signatures))} / {len(signatures)}' if signatures else "—"
            delta = f'{scores[-1] - scores[0]:+.2f}' if len(scores) > 1 else "—"
            parameters = " · ".join(f'{_text(k)} {_text(v)}' for k, v in
                                     (diagnostics.get("hyperparameters") or {}).items())
            progress = (f'<td>{_text(last.get("updates"))}</td><td>{delta}</td><td>{repeats}</td>'
                        f'<td class="learning-rule">{parameters or "—"}</td>')
            entry = []
            if diagnostics.get("mean_entry_probability") is not None:
                entry.append(f'{_percent(diagnostics["mean_entry_probability"])} mean entry probability')
                entry_stats = True
            for key, label in (("sampled_skips", "skips"), ("resolved_trades", "closed trades")):
                if diagnostics.get(key) is not None:
                    entry.append(f'{_text(diagnostics[key])} {label}')
            if entry:
                decisions += f'<small class="learning-seeds">{" · ".join(entry)}</small>'
        cells.append(f'''<tr><td>{_text(method)}</td><td>{_text(ENTRY_RULES.get(rule, rule))}</td>
            <td>{_text(seed)}</td><td>{len(items)}</td><td>{typical}</td>
            {progress}<td>{_text(last["cycle"])}</td><td>{_percent(entropy)}{_bar(entropy)}</td>
            <td>{format(rate, ".5g") if rate is not None else "—"}</td>
            <td>{decisions}</td><td>{stale}</td></tr>''')
    alert = ""
    if stalled:
        alert = f'<p class="learning-caution" role="status">Stagnation detected in {stalled} of {len(groups)} groups.</p>'
    note = f'''{alert}<p>Grouped by method, entry rule and seed over the latest {len(history)} cycles.
        Median validation Sharpe includes every defined score. Other diagnostics show the latest update
        on the last training window. Higher entropy means a wider spread of action probabilities.
        Stale updates count consecutive updates without a better training reward.</p>'''
    columns = ()
    if research:
        columns = ("Updates", "Sharpe change", "Repeats / scored", "Hyperparameters")
        note += ("<p>Sharpe change compares the first and last defined validation scores in this sample. "
                 "Repeats count validations with the same entry decisions and closed trade outcomes "
                 "as an earlier cycle in this group. Validations without decisions are excluded.</p>")
    if entry_stats:
        note += ("<p>Mean entry probability measures how often the training policy expects to take a setup. "
                 "It does not estimate the chance of making a profit.</p>")
    return _table("Training by seed",
                  ("Method", "Entry rule", "Seed", "Trials", "Median Sharpe", *columns, "Latest cycle",
                   "Action entropy", "Learning rate", "Decisions", "Stale updates"), cells, note)


def _walk_forward(current, best, maximum):
    candidates = [("Latest", current)]
    if best.get("cycle") != current.get("cycle"):
        candidates.append(("Selected", best))
    cells = []
    has_batches = any(f.get("selected_update") is not None for _, r in candidates for f in r.get("folds", []))
    has_risk = any(f.get("max_held") is not None for _, r in candidates for f in r.get("folds", []))
    has_drawdown = any(f.get("train_drawdown") is not None for _, r in candidates for f in r.get("folds", []))
    for label, result in candidates:
        for index, fold in enumerate(result.get("folds", []), 1):
            train, valid = fold.get("train_drawdown"), fold.get("validation_drawdown")
            failures = " · ".join(map(_text, fold.get("rejections", []))) or "—"
            checkpoint = ""
            if has_batches:
                selected, last = fold.get("selected_update"), fold.get("last_update")
                count, size = fold.get("eligible_updates"), fold.get("batch_size")
                choice = "—"
                if selected is not None:
                    choice = f'Update {_text(selected)} of {_text(last)}'
                    if count is not None and size:
                        detail = f'{_text(count)} / {_text(size)} passed in batch'
                        if count == 0:
                            detail += ' · Training ineligible'
                        style = " learning-caution" if count == 0 else ""
                        choice += f'<small class="learning-seeds{style}">{detail}</small>'
                checkpoint = f'<td>{choice}</td>'
            risk = ""
            if has_risk:
                risk = f'<td>{_text(fold.get("max_held"))}</td><td>{_text(fold.get("train_risk_skips"))}</td>'
            cells.append(f'''<tr><td>{label} · {_text(result.get("cycle"))}</td><td>{index}</td>{checkpoint}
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
    batches = ("Training checkpoint",) if has_batches else ()
    if has_batches:
        note += ("<p>Each window validates the update with the highest reward among those that passed "
                 "the batch’s training checks. If none passed, the highest reward is shown for diagnosis "
                 "and the candidate remains ineligible. Update numbers count from the start of training.</p>")
    columns = ("Peak positions in training", "Training risk blocks") if has_risk else ()
    return _table("Walk-forward stability",
                  ("Cycle", "Window", *batches, "Train Sharpe", "Validation Sharpe", "Train drawdown",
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
        if result.get("screen_skips") is not None:
            blocked += f' Quality screens blocked {result["screen_skips"]:,} setups.'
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


def _breakdown(report, label):
    dimensions = dict(pattern="Pattern", frame="Timeframe", entry="Entry", sector="Sector",
                      regime="Market regime", exit="Exit reason")
    groups = report["groups"]
    if not groups:
        return "<p>No closed trades in these windows.</p>"
    options, cells = [], []
    for key, name in dimensions.items():
        if key not in groups:
            continue
        options.append(f'<option value="{key}">{name}</option>')
        for category, item in sorted(groups[key].items(), key=lambda pair: pair[1]["net"]):
            rate = item["wins"] / item["closed"]
            cells.append(f'''<tr data-group="{key}"><td>{name}</td><td>{_text(category)}</td>
                <td>{item["closed"]:,}</td><td>{_percent(rate)}{_bar(rate)}</td>
                <td>{number(item["gross"])}</td><td>{number(item["costs"])}</td>
                <td>{number(item["net"])}</td><td>{number(item["avg_r"])}</td></tr>''')
    note = f'''<label class="learning-filter" hidden>Group by
        <select data-breakdown data-preserve="group-{label}">{"".join(options)}</select></label>
        <p>Closed trades by category, lowest net profit first. Market regime is measured at the signal close.
        R is the amount initially risked on each trade.</p>'''
    return _table(f"Performance by setup · {label}",
                  ("Group", "Category", "Trades", "Win rate", "Gross USD", "Costs USD", "Net USD", "Mean net R"),
                  cells, note)


def _analysis(report, label, *, expanded=False):
    """Summarize independent ledger replays. Only entry decisions get sensitivity probes."""
    if not report:
        return ""
    total = report["totals"]
    periods = report["periods"]
    overview = f'''<p>{_text(periods[0][0])} to {_text(periods[-1][-1])} · {report["setups"]:,} setups ·
        {report["decisions"]:,} entry decisions · {total["closed"]:,} closed trades ·
        {report["open_count"]:,} positions open at window ends</p>
        <p><strong>Closed net USD {number(total["net"])}</strong> · Gross {number(total["gross"])} less
        {number(total["costs"])} in costs · Open net USD {number(report["open_net"])}</p>
        <p>Costs across all fills, including open trades, split proportionally between
        fees of USD {number(report["fees"])} and slippage of USD {number(report["slippage"])}.</p>'''
    for title, field in (("Screen exclusions", "screen_reasons"), ("Exit decisions", "exit_actions")):
        if counts := report.get(field):
            values = " · ".join(f'{_text(k)} {v:,}' for k, v in counts.items())
            overview += f'<p><strong>{title}</strong> · {values}</p>'
    sections = [_breakdown(report, label)]
    if cohorts := report["cohorts"]:
        cells = [f'''<tr><td>{_text(k)}</td><td>{item["closed"]:,}</td><td>{number(item["hold"])}</td>
                     <td>{_percent(item["stop"])}</td><td>{number(item["risk"])}</td>
                     <td>{number(item["cost_r"])}</td><td>{number(item["avg_r"])}</td></tr>'''
                 for k, item in cohorts.items()]
        sections.append(_table(f"Winners and losers · {label}",
                               ("After costs", "Trades", "Sessions held", "Stop distance", "Risk USD",
                                "Costs in R", "Net R"), cells,
                               "<p>Average per trade. Same-day exits count as zero sessions held.</p>"))
    if missed := report["missed"]:
        cells = [f'''<tr><td>{_text(k)}</td><td>{item["blocked"]:,}</td><td>{item["resolved"]:,}</td>
                     <td>{item["wins"]:,}</td><td>{number(item["avg_r"])}</td></tr>'''
                 for k, item in missed.items()]
        note = ("<p>Each omitted setup is replayed independently from the next bar with $250 risk, a 2R target "
                "and the same costs. Only trades closed within the window count toward wins and mean net R. "
                "These opportunities can overlap and share capital.</p>")
        sections.append(_table(f"Missed opportunities · {label}",
                               ("Reason", "Omitted", "Closed", "Winners", "Mean net R"), cells, note))
    if sampled := report["sampled"]:
        values = sorted(report["changes"].items(), key=lambda pair: -pair[1])
        rows = [f'''<tr><td>{_text(name.replace("_", " "))}</td><td>{count:,} / {sampled:,}</td>
                     <td>{_percent(count / sampled)}{_bar(count, sampled)}</td></tr>'''
                for name, count in values if count]
        note = (f"<p>Across {sampled:,} sampled decisions, replace one input at a time with a value "
                "from the same window. A change means a different entry, size or target. "
                "These comparisons show how the policy responds to individual inputs.</p>")
        if rows:
            sections.append(_table(f"Feature sensitivity · {label}",
                                   ("Feature", "Changed decisions", "Share"), rows, note))
        else:
            sections.append(f'<section><h2>Feature sensitivity · {label}</h2>{note}'
                            '<p>No sampled entry decisions changed.</p></section>')
    return f'''<details class="learning-decisions" data-preserve="diagnostics-{label}"{" open" if expanded else ""}>
        <summary>Strategy diagnostics · {label}</summary>{overview}{"".join(sections)}</details>'''


def _research(run, baseline, current, best):
    preflight = _analysis(run.get("preflight"), "DR1 before training", expanded=not current.get("analysis"))
    latest = _analysis(current.get("analysis"), "Latest validation", expanded=True)
    selected = ""
    if best.get("cycle") != current.get("cycle"):
        selected = _analysis(best.get("analysis"), "Selected validation")
    if not run.get("research"):
        return preflight + latest + selected
    cells = []
    for label, result in (("Original DR1", baseline), ("Latest", current), ("Selected", best)):
        if result:
            cells.append(f'''<tr><td>{label}</td><td>{number(result.get("sortino"))}</td>
                <td>{_percent(result.get("excess_return"))}</td><td>{_text(result.get("benchmark_days"))}</td>
                <td>{number(result.get("net_r_per_trade"))}</td><td>{_percent(result.get("utilization"))}</td>
                <td>{_text(result.get("max_loss_streak"))}</td><td>{_text(result.get("recovery_days"))}</td></tr>''')
    note = ("<p>Excess return uses days with benchmark data. Capital use is the average share of equity invested. "
            "Time below peak counts the longest stretch of sessions within a single window.</p>")
    metrics = _table("Validation risk and efficiency", ("Run", "Sortino", "Excess return", "Paired days",
                     "Mean net R", "Capital use", "Longest losing streak", "Time below peak"), cells, note)
    return metrics + latest + selected + preflight


def _research_settings(run):
    spread = f'{_text(run.get("max_spread_bps"))} bps' if run.get("max_spread_bps") else "off"
    buffer = run.get("event_buffer", -1)
    events = f"{buffer} day" + ("s" if buffer != 1 else "") if buffer >= 0 else "off"
    items = []
    for name, row in (run.get("coverage") or {}).items():
        known, total = row["known"], row["total"]
        items.append(f'''<li>{_text(name.replace("_", " "))} <strong>{known:,} / {total:,}</strong>
                      {_bar(known, total)}</li>''')
    coverage = ""
    if items:
        coverage = f'''<details class="learning-coverage" data-preserve="coverage"><summary>Input coverage</summary>
            <p>Setups with data, counted once per symbol and date. Missing inputs cannot trigger exclusions.</p>
            <ul>{"".join(items)}</ul></details>'''
    return f'''<p>{_text(run.get("updates"))} planned updates per optimizer, entry rule and seed ·
        Validate every {_text(run.get("validate_every"))} updates.
        Ensemble combines the latest policies at each validation.</p>
        <p>Minimum price USD {number(run.get("min_price"))} ·
        Minimum daily volume USD {number(run.get("min_dollar_volume"))} ·
        Maximum spread {spread} · Event buffer {events}</p>{coverage}'''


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
    if run.get("research"):
        limits += _research_settings(run)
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
        {charts}{methods}{selection}{_research(run, baseline, current, best)}
        {test}{windows_table}{health}{decisions}{rules}{recent}'''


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
        run = _snapshot()
    state = _state(run)
    actions = _actions(run)
    if state in ("preparing", "testing", "pausing"):
        note = {"preparing": "Preparing market history and checking DR1 setups. Training will start automatically.",
                "testing": "Evaluating the selected model on the reserved sessions. This run will be frozen.",
                "pausing": "Saving the current cycle before pausing."}
        message = f'<p class="learning-note" role="status">{_text(run.get("progress") or note[state])}</p>'
    elif state == "archived":
        message = '''<p class="learning-note learning-archived"><strong>Training code changed.</strong>
            This saved run is read-only. Start creates a new experiment and keeps this archive intact.</p>'''
    else:
        message = f'<p class="learning-note">{_text(run["message"])}</p>' if run.get("message") else ""
    if "start" in actions and state != "ready":
        dates = _cached_dates(run)
        source = (f"cached US market prices from {dates[0]} to {dates[1]}" if dates else
                  "a download of up to ten years of US market prices")
        message += (f'<p class="learning-note">Start prepares a new experiment using {source}. '
                    'Training begins automatically. The last 20% of sessions stay reserved for Test.</p>')
        if run.get("test"):
            message += '<p>Overlapping previously tested dates cannot provide an independent final test.</p>'
    if "test" in actions:
        message += ('<p class="learning-note">Test opens the reserved period once and freezes this run. '
                    'A qualifying winner becomes the Backtesting default.</p>')
    elif state in ("paused", "stopped", "completed") and not run.get("test"):
        message += '<p>Test requires a completed cycle and an eligible candidate that beats DR1 on validation.</p>'
    elif state == "running":
        message += '<p>Pause saves the current cycle. Test becomes available once an eligible candidate beats DR1.</p>'
    if run.get("failure"):
        message += f'<p class="learning-failure" role="alert">{_text(run["failure"])}</p>'
    message += _sync_summary(run)
    if run["state"] == "empty":
        body = ""
    else:
        cycles, limit = int(run.get("cycles", 0)), int(run.get("limit", 0))
        count = f"{cycles:,} of {limit:,} cycles" if limit else f"{cycles:,} cycles · Continuous"
        if "training_steps" in run:
            count += f' · {run["training_steps"]:,} optimizer updates'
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
        elif run.get("preflight"):
            body += _analysis(run["preflight"], "DR1 before training", expanded=True)
    return (f'<div id="learning-status" data-actions="{actions}" data-state="{_text(state)}" '
            f'data-run="{_text(run.get("id", 0))}" data-cycle="{_text(run.get("cycles", 0))}">{message}{body}</div>')


def learning_page():
    run = _snapshot()
    state = "No data" if _state(run) == "empty" else _state(run).capitalize()
    toggle = "resume" if "resume" in _actions(run) else "pause"
    controls = "".join(f'<button type="button" value="{action}" disabled>{action.capitalize()}</button>'
                       for action in ("start", toggle, "test"))
    script = Path(__file__).with_name("learning.js").read_text(encoding="utf-8")
    return f'''<div class="learning">
        <div class="learning-toolbar" data-token="{_TOKEN}">
        <strong id="learning-state" role="status">{_text(state)}</strong>
        <span>Local training · No broker orders</span>
        <div role="group" aria-label="Learning controls">{controls}</div></div>
        <noscript>Enable JavaScript for training controls and automatic updates.</noscript>
        <p id="learning-error" role="alert"></p>
        {learning_status(run)}</div><script>{script}</script>'''
