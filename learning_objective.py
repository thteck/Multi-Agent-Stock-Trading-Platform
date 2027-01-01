"""Training objective and independent eligibility checks for walk-forward search."""
from collections import defaultdict
from math import prod, sqrt
from statistics import fmean, stdev


def shaped_reward(result, run, settings, daily):
    """Scale net returns so their sum is Sharpe. Only training data enters here.

    Drawdown incurs a progressive high-water penalty before the hard limit.
    A separate daily charge stops on recovery. The eligibility gate stays fixed.
    """
    n = len(daily)
    if result["sharpe"] is None or result["closed"] < settings["min_trades"]:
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
    # PPO applies the residual (consistency, floor or disqualification) at the end.
    return max(-5., sum(increments) - consistency), increments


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
