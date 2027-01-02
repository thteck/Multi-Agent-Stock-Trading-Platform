"""Training objective and independent eligibility checks for walk-forward search."""
from collections import defaultdict
from math import prod, sqrt, tanh
from statistics import fmean, stdev

from paper import STARTING_CASH


def research_metrics(runs, daily):
    """Use only paired dates for benchmark excess return. Reset recovery clocks by fold."""
    n = len(daily)
    downside = sqrt(sum(min(0., x)**2 for x in daily) / n)
    paired = [(x, b) for x, b in zip(daily, (v for run in runs for v in run["benchmark"]), strict=True)
              if b is not None]
    closed = sum(run["closed"] for run in runs)
    risk_units = sum(sum(run["net_r"]) for run in runs)
    underwater = 0
    exposure = fmean(v for run in runs for v in run["utilization"])
    for run in runs:
        peak, span = float(STARTING_CASH), 0
        for value in run["curve"]:
            peak = max(value, peak)
            span = span + 1 if value < peak else 0
            underwater = max(underwater, span)
    return dict(sortino=fmean(daily) * sqrt(252) / downside if downside else None,
                excess_return=(prod(1+x for x, _ in paired) - prod(1+b for _, b in paired)) if paired else None,
                benchmark_days=len(paired), net_r_per_trade=risk_units / closed if closed else None,
                utilization=exposure, max_loss_streak=max(run["max_loss_streak"] for run in runs),
                recovery_days=underwater)


def _research_adjustment(result, run, daily, increments):
    """Bound each auxiliary objective so a single extreme ratio cannot dominate."""
    n = len(daily)
    if "sortino" not in result:
        result.update(research_metrics([run], daily))
    per_regime = defaultdict(list)
    for i, change in enumerate(daily):
        if i and run["regimes"][i-1] != "unknown":
            per_regime[run["regimes"][i-1]].append(change)
        # Credit realised outcomes at the exit session, not the original signal date.
        increments[i] += .25 * run["net_r"][i] / max(1, result["closed"])
    scores = [tanh(sqrt(252) * fmean(values) / sigma) for values in per_regime.values()
              if len(values) >= 20 and (sigma := stdev(values)) > 0]
    consistency = .15 * stdev(scores) if len(scores) >= 2 else 0.
    excess = result["excess_return"] or 0.
    efficiency = result["roi"] / max(.1, result["utilization"])
    return (.15 * tanh((result["sortino"] or 0.) / 2)
            + .15 * tanh(5 * excess) * result["benchmark_days"] / n
            + .10 * tanh(efficiency)
            - .15 * min(1., result["max_loss_streak"] / 8)
            - .20 * result["recovery_days"] / n - consistency)


def shaped_reward(result, run, settings, daily):
    """Scale net returns so their sum is Sharpe. Only training data enters here.

    Drawdown incurs a progressive high-water penalty before the hard limit.
    A separate daily charge stops on recovery. The eligibility gate stays fixed.
    """
    n = len(daily)
    research = settings.get("research")
    if result["sharpe"] is None or (not research and result["closed"] < settings["min_trades"]):
        if research and "sortino" not in result:
            result.update(research_metrics([run], daily))
        return -5., [0.] * n
    scale = sqrt(252) / (n * stdev(daily))
    limit = settings["max_drawdown"]
    peak = equity = 1.
    previous = 0.
    increments = []
    for i, change in enumerate(daily):
        equity *= 1 + change
        peak = max(peak, equity)
        depth = (1 - equity / peak) / limit
        penalty = max(previous, .35 * min(1., depth)**2 + 2 * max(0., depth - 1.))
        underwater = .5 * depth / n
        exposure = .15 * run["open_risk"][i] ** 2 / n
        turnover = .0005 * run["turnover"][i]
        increments.append(change * scale - (penalty - previous) - underwater - exposure - turnover)
        previous = penalty
    # Dispersion of four contiguous return contributions penalizes one-off gains.
    blocks = min(n, 4)
    parts = [sum(daily[n*i//blocks:n*(i+1)//blocks]) * scale for i in range(blocks)]
    consistency = .15 * stdev(parts) if blocks > 1 else 0.
    adjustment = 0.
    if research:
        adjustment = _research_adjustment(result, run, daily, increments)
        # Keep learning even for sparse portfolios, but never relax the eligibility gate.
        shortfall = max(0., 1 - result["closed"] / settings["min_trades"])
        adjustment -= 2 * shortfall
        if shortfall:
            adjustment -= max(0., result["sharpe"]) * shortfall
    # PPO applies the residual (consistency, floor or disqualification) at the end.
    return max(-5., sum(increments) - consistency + adjustment), increments


def eligibility(trained, validated, pooled, settings):
    """Report all failing gates, even when one already disqualifies a run."""
    reasons = []
    minimum = settings["min_trades"]
    limit = settings["max_drawdown"]
    enhanced = settings.get("enhanced")
    for fold, train, valid in zip(pooled["folds"], trained, validated, strict=True):
        failed = []
        if train["closed"] < minimum:
            failed.append("Training trade count")
        if train["roi"] <= 0:
            failed.append("Training return")
        if train["drawdown"] > limit:
            failed.append("Training drawdown")
        if not valid["closed"]:
            failed.append("No validation exits")
        if enhanced and valid["drawdown"] > limit:
            failed.append("Validation drawdown")
        fold["rejections"] = failed
        reasons.extend(failed)
    if enhanced:
        if sum(v["roi"] > 0 for v in validated) * 2 < len(validated):
            reasons.append("Too few profitable windows")
        if validated[-1]["roi"] <= 0:
            reasons.append("Latest validation return")
    if pooled["closed"] < minimum:
        reasons.append("Validation trade count")
    if pooled["drawdown"] > limit:
        reasons.append("Pooled drawdown")
    if pooled["sharpe"] is None:
        reasons.append("Undefined validation Sharpe")
    if pooled["roi"] <= 0:
        reasons.append("Pooled return")
    pooled["rejections"] = list(dict.fromkeys(reasons))
    pooled["eligible"] = not reasons


def regime_performance(runs, returns):
    """Attribute each realised daily return to the regime at the prior close."""
    grouped = defaultdict(list)
    for run in runs:
        previous = "unknown"
        for regime, change in zip(run["regimes"], returns(run["curve"]), strict=True):
            grouped[previous].append(change)
            previous = regime
    result = {}
    for regime, series in grouped.items():
        sigma = stdev(series) if len(series) > 1 else 0.
        result[regime] = dict(days=len(series), roi=prod(1 + x for x in series) - 1,
                              sharpe=fmean(series) * sqrt(252) / sigma if sigma else None)
    return result
