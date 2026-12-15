"""Walk-forward selection. Optimizers see only returns inside their own training fold."""
from collections import Counter
from math import e, sqrt
from statistics import NormalDist, fmean

import learning_algorithms as algorithms
from learning_replay import Replay, STARTING_CASH
from strategy_review import BACKTEST_RISK, ENTRY_RULES

CASH = float(STARTING_CASH)


def returns(curve):
    previous = CASH
    for equity in curve:
        yield equity / previous - 1
        previous = equity


def metrics(runs, method, cycle=0, train_sharpe=None):
    """Chain independent flat-start windows without adding a fictitious reset return."""
    curve = []
    peak = CASH
    drawdown = 0.
    for run in runs:
        scale = curve[-1] / CASH if curve else 1.
        for mark in run["curve"]:
            equity = mark * scale
            curve.append(equity)
            peak = max(peak, equity)
            drawdown = max(drawdown, 1 - equity / peak)
    daily = list(returns(curve))
    mean = fmean(daily)
    ss = sum((x - mean) ** 2 for x in daily)
    sharpe = mean * sqrt(252 * (len(daily) - 1) / ss) if ss and len(daily) > 1 else None
    return dict(method=method, cycle=cycle, train_sharpe=train_sharpe,
                sharpe=sharpe, roi=curve[-1] / CASH - 1, drawdown=drawdown,
                fills=sum(r["fills"] for r in runs), closed=sum(r["closed"] for r in runs), curve=curve)


def reward(result, settings):
    if result["sharpe"] is None or result["closed"] < settings["min_trades"]:
        return -5.
    excess = max(0., result["drawdown"] - settings["max_drawdown"])
    return max(-5., result["sharpe"] - 10 * excess)


def deflated_sharpe(summary, best, trial):
    """Sensitivity diagnostic only. Count all scored cycles as independent trials.

    Bailey & López de Prado (2014), https://doi.org/10.3905/jpm.2014.40.5.094
    Use unannualized inputs and online sample variance across validation trials.
    """
    if trial["sharpe"] is not None:
        n = summary["n"] = summary.get("n", 0) + 1
        sr = trial["sharpe"] / sqrt(252)
        delta = sr - summary.get("mean", 0.)
        summary["mean"] = summary.get("mean", 0.) + delta / n
        summary["ss"] = summary.get("ss", 0.) + delta * (sr - summary["mean"])
    n = summary.get("n", 0)
    if n < 2 or summary["ss"] <= 0 or best["sharpe"] is None or best["method"] == "DR1":
        return None
    normal, gamma = NormalDist(), .5772156649
    threshold = sqrt(summary["ss"] / (n - 1)) * (
        (1 - gamma) * normal.inv_cdf(1 - 1/n) + gamma * normal.inv_cdf(1 - 1/(n*e)))
    values = list(returns(best["curve"]))
    mean = fmean(values)
    sigma = sqrt(fmean((r - mean)**2 for r in values))
    if not sigma:
        return None
    z = [(r - mean) / sigma for r in values]
    skew, kurt = fmean(r**3 for r in z), fmean(r**4 for r in z)
    sr = best["sharpe"] / sqrt(252)
    variance = 1 - skew * sr + (kurt - 1) * sr**2 / 4
    return normal.cdf((sr - threshold) * sqrt((len(values) - 1) / variance)) if variance > 0 else None


def split(days):
    dates = sorted(days)
    if len(dates) < 100:
        raise ValueError("Use at least 100 completed sessions. Five years is preferable.")
    a, b, c = (len(dates) * i // 10 for i in (6, 7, 8))
    development = {d: days[d] for d in dates[:c]}
    test = {d: days[d] for d in dates[c:]}
    return development, test, [a, b, c]


def window(days, mode):
    return Replay({date: rules.get(mode, []) for date, rules in days.items()})


def action_for(model):
    if model["method"] == "Fixed":
        return lambda _: (model["risk"], model["target_r"])
    return algorithms.policy(model)


def arrangement(rule, model, counts):
    label = ENTRY_RULES[rule]
    budget = float(BACKTEST_RISK)
    if model["method"] == "RL":
        choices = [f"{n} × ${budget * risk:,.0f} risk at {target:g}R" if risk else f"{n} skipped"
                   for (risk, target), n in counts.most_common()]
        return f"{label} · validation decisions · " + (", ".join(choices) or "no signals")
    if model["method"] == "Fixed":
        return f'{label} · ${budget * model["risk"]:,.0f} risk · {model["target_r"]:g}R target'
    upper = f'{model["max_stop"] / 10:.2%}' if model["max_stop"] < 1 else "unlimited"
    return (f'{label} · latest fold · ${budget * model["size"]:,.0f} risk · {model["target"]:g}R target · '
            f'stop distance {model["min_stop"] / 10:.2%} to {upper} · '
            f'close location ≥ {model["min_close"]:.1%}')


class Experiment:
    def __init__(self, development, settings):
        self.settings = settings
        self.cost = settings["cost_bps"]
        dates = sorted(development)
        a, b, c = settings["cuts"]
        if c != len(dates) or dates[-1] != settings["validation_end"]:
            raise ValueError("Unexpected development window.")
        self.base = "combined" if settings["mode"] == "search" else settings["mode"]
        self.rules = list(ENTRY_RULES) if settings["mode"] == "search" else [self.base]

        def period(i, j):
            return {d: development[d] for d in dates[i:j]}

        self.folds = {rule: [(window(period(0, i), rule), window(period(i, j), rule))
                             for i, j in ((a, b), (b, c))] for rule in self.rules}
        # The first training window must have enough setups even if every order fills.
        # Never use validation or test outcomes to schedule optimizer updates.
        self.trainable = [rule for rule in self.rules if sum(
            bool(row.get("confirmed_entry")) for d in dates[:a]
            for _, row in development[d].get(rule, [])
        ) >= settings["min_trades"]]

    def grid(self):
        for rule in self.rules:
            for risk in (1., .5):
                for target in (2., 1., 1.5, 2.5, 3.):
                    model = dict(method="Fixed", risk=risk, target_r=target)
                    result, models = self.evaluate(rule, fixed=model)
                    result.update(risk=risk, target_r=target)
                    if rule == self.base and risk == 1 and target == 2:
                        result["method"] = "DR1"
                    yield result, models

    def cycle(self, optimizers, cycle):
        # A pair of cycles updates both methods for one rule. Each rule and
        # expanding window has independent optimizer state and random streams.
        rule = self.trainable[((cycle - 1) // 2) % len(self.trainable)]
        return self.evaluate(rule, cycle, optimizers[rule])

    def evaluate(self, rule, cycle=0, optimizers=None, fixed=None):
        train_results, runs, models = [], [], []
        counts = Counter()
        for i, (train, valid) in enumerate(self.folds[rule]):
            def evaluate_train(action):
                # step always evaluates the deterministic candidate last.
                nonlocal result
                result = metrics([train.run(action, self.cost)], "training")
                return reward(result, self.settings)

            result = None
            if fixed:
                model = fixed
                score = evaluate_train(action_for(model))
            else:
                model, score = algorithms.step(optimizers[i], evaluate_train)
            train_results.append(dict(result, reward=score))
            models.append(model)
            policy = action_for(model)

            def counted(features):
                action = policy(features)
                counts[action] += 1
                return action

            runs.append(valid.run(counted, self.cost))

        current = metrics(runs, models[-1]["method"], cycle, train_results[-1]["sharpe"])
        current.update(entry_rule=rule, arrangement=arrangement(rule, models[-1], counts))
        current["folds"] = [dict(training=t["sharpe"], reward=t["reward"],
                                 validation=metrics([v], "validation")["sharpe"], closed=v["closed"])
                            for t, v in zip(train_results, runs)]
        current["eligible"] = (
            all(t["closed"] >= self.settings["min_trades"] and t["roi"] > 0
                and t["drawdown"] <= self.settings["max_drawdown"] for t in train_results)
            and all(v["closed"] > 0 for v in runs)
            and current["closed"] >= self.settings["min_trades"]
            and current["drawdown"] <= self.settings["max_drawdown"]
            and current["sharpe"] is not None and current["roi"] > 0)
        return current, models
