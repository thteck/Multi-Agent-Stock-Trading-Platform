"""Paired uncertainty estimates for frozen validation portfolios.

These diagnostics describe the observed windows. Repeated model selection and
future regime shifts are outside the scope of the bootstrap.
"""
from math import fsum, isfinite, prod, sqrt
from random import Random
from statistics import quantiles

from paper import STARTING_CASH


BLOCK_DAYS = 10
DRAWS = 500
MIN_ACTIVE_DAYS = 10


def _paths(runs):
    """Start each validation fold in cash without adding an extra trading day."""
    paths = [[float(STARTING_CASH), *map(float, run["curve"])] for run in runs]
    if not paths or any(len(path) < 2 for path in paths):
        raise ValueError("Validation requires a nonempty equity curve in every fold.")
    if any(not isfinite(x) or x <= 0 for path in paths for x in path):
        raise ValueError("Expected finite positive validation equity.")
    return paths


def _daily(path):
    return [end / start - 1 for start, end in zip(path, path[1:])]


def _sharpe(n, total, squares):
    """Annualize with sample variance, ignoring round-off on constant paths."""
    ss = squares - total * total / n
    if n < 2 or ss <= 1e-12 * squares:
        return None
    return total / n * sqrt(252 * (n - 1) / ss)


def _stress(paths, runs):
    """Chain the independently replayed higher-friction windows from flat starts."""
    peak = wealth = 1.
    drawdown = 0.
    daily = []
    for path in paths:
        daily.extend(_daily(path))
        scale = wealth / path[0]
        for mark in path[1:]:
            wealth = scale * mark
            peak = max(peak, wealth)
            drawdown = max(drawdown, 1 - wealth / peak)
    return dict(sharpe=_sharpe(len(daily), fsum(daily), fsum(r*r for r in daily)),
                roi=wealth - 1, drawdown=drawdown, closed=sum(run["closed"] for run in runs))


def _blocks(paths, baseline, daily):
    """Cache sufficient statistics for each possible paired block in each fold."""
    slots = []
    for path, reference, returns in zip(paths, baseline, daily, strict=True):
        count, tail = divmod(len(returns), BLOCK_DAYS)
        # The final shorter block also has its own start within the same fold.
        for width, repeats in ((BLOCK_DAYS, count), (tail, int(bool(tail)))):
            if not repeats:
                continue
            choices = []
            for i in range(len(returns) - width + 1):
                block = returns[i:i+width]
                choices.append((fsum(block), fsum(r*r for r in block),
                                path[i+width] / path[i], reference[i+width] / reference[i]))
            slots.extend([choices] * repeats)
    return slots


def _interval(values):
    """Return the empirical 2.5th and 97.5th percentiles."""
    cutoffs = quantiles(values, n=40, method="inclusive")
    return [cutoffs[0], cutoffs[-1]]


def robustness(runs, baseline_runs, stressed_runs):
    """Resample paired returns only within aligned, flat-start validation folds.

    The same block choices are used for both policies and for every candidate
    on a given calendar. Stress results come from a separate full replay.
    """
    paths, baseline = _paths(runs), _paths(baseline_runs)
    stress = _paths(stressed_runs) if stressed_runs is not None else None
    lengths = list(map(len, paths))
    if lengths != list(map(len, baseline)) or (stress and lengths != list(map(len, stress))):
        raise ValueError("Validation curves must have matching fold lengths.")
    daily = [_daily(path) for path in paths]
    sample = [r for fold in daily for r in fold]
    n = len(sample)
    delta = prod(p[-1] / p[0] for p in paths) - prod(p[-1] / p[0] for p in baseline)
    report = dict(sharpe_ci=None, return_delta=delta, return_delta_ci=None, outperform_fraction=None,
                  draws=0, valid_sharpe_draws=0, block_days=BLOCK_DAYS, reason=None,
                  stress=_stress(stress, stressed_runs) if stress else None)
    if any(len(fold) < 2 * BLOCK_DAYS for fold in daily):
        report["reason"] = f"Each validation window needs at least {2 * BLOCK_DAYS} sessions for resampling."
    elif sum(r != 0 for r in sample) < MIN_ACTIVE_DAYS:
        report["reason"] = f"Intervals need at least {MIN_ACTIVE_DAYS} sessions with nonzero returns."
    elif _sharpe(n, fsum(sample), fsum(r*r for r in sample)) is None:
        report["reason"] = "The candidate's daily returns have no measurable variation."
    if report["reason"]:
        return report

    slots = _blocks(paths, baseline, daily)
    choose = Random(42).choice
    sharpes, deltas = [], []
    for _ in range(DRAWS):
        total = squares = 0.
        wealth = reference = 1.
        for choices in slots:
            x, x2, a, b = choose(choices)
            total += x
            squares += x2
            wealth *= a
            reference *= b
        score = _sharpe(n, total, squares)
        if score is not None:
            sharpes.append(score)
        deltas.append(wealth - reference)
    report.update(draws=DRAWS, valid_sharpe_draws=len(sharpes), return_delta_ci=_interval(deltas),
                  outperform_fraction=sum(d > 0 for d in deltas) / DRAWS)
    if len(sharpes) >= .95 * DRAWS:
        report["sharpe_ci"] = _interval(sharpes)
    else:
        report["reason"] = "Too many resampled portfolios have undefined Sharpe to report its interval."
    return report
