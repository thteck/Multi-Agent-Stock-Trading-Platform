"""Walk-forward selection. Optimizers see only returns inside their own training fold."""
from collections import Counter
from math import e, sqrt
from statistics import NormalDist, fmean

import learning_algorithms as algorithms
import learning_hierarchy
from learning_diagnostics import diagnose
from learning_objective import eligibility, regime_performance, shaped_reward, research_metrics
from learning_replay import Replay, STARTING_CASH, execution_settings
from learning_selection import screening
from strategy_review import BACKTEST_RISK, ENTRY_RULES

CASH = float(STARTING_CASH)
METHODS = ("RL", "PPO", "Bayesian", "Ensemble")
RESEARCH_METHODS = (*METHODS[:-1], "Hierarchical", "Ensemble")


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
    scores = dict(method=method, cycle=cycle, train_sharpe=train_sharpe,
                sharpe=sharpe, roi=curve[-1] / CASH - 1, drawdown=drawdown,
                fills=sum(r["fills"] for r in runs), closed=sum(r["closed"] for r in runs), curve=curve)
    if "net_r" in runs[0]:
        scores.update(research_metrics(runs, daily))
    return scores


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


def split(days, folds=2):
    dates = sorted(days)
    if len(dates) < 100:
        raise ValueError("Use at least 100 completed sessions. Five years is preferable.")
    if not 2 <= folds <= 6:
        raise ValueError("Use between two and six walk-forward windows.")
    first = max(4, 8 - folds)
    cuts = [len(dates) * (first * folds + i * (8 - first)) // (10 * folds)
            for i in range(folds + 1)]
    c = cuts[-1]
    development = {d: days[d] for d in dates[:c]}
    test = {d: days[d] for d in dates[c:]}
    return development, test, cuts


def window(days, mode):
    return Replay({date: rules.get(mode, []) for date, rules in days.items()},
                  {date: rules.get("_regime", "unknown") for date, rules in days.items()},
                  {date: rules.get("_benchmark_return") for date, rules in days.items()})


def action_for(model):
    action = algorithms.policy(model)
    action.execution = model.get("execution", {})
    action.reference = model.get("reference", {})
    return action


def action_label(action):
    risk, target = action
    return f"${float(BACKTEST_RISK) * risk:,.0f} · {target:g}R" if risk else "Skip"


def arrangement(rule, model, counts):
    label = ENTRY_RULES[rule]
    budget = float(BACKTEST_RISK)
    if model["method"] in ("RL", "PPO", "Hierarchical", "Ensemble"):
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
        self.enhanced = settings.get("enhanced", False)
        self.research = settings.get("research", False)
        self.methods = RESEARCH_METHODS if self.research else METHODS
        self.execution = execution_settings(settings)
        self.cost = settings["cost_bps"]
        dates = sorted(development)
        cuts = settings["cuts"]
        a, c = cuts[0], cuts[-1]
        if c != len(dates) or dates[-1] != settings["validation_end"]:
            raise ValueError("Unexpected development window.")
        self.base = "combined" if settings["mode"] == "search" else settings["mode"]
        self.rules = list(ENTRY_RULES) if settings["mode"] == "search" else [self.base]

        self.folds = {}
        for rule in self.rules:
            replay = window(development, rule)
            self.folds[rule] = [(replay.period(0, i), replay.period(i, j))
                                for i, j in zip(cuts, cuts[1:])]
            if self.research:
                for train, _ in self.folds[rule]:
                    train.fit_reference(self.execution, self.cost)
        # The first training window must have enough setups even if every order fills.
        # Never use validation or test outcomes to schedule optimizer updates.
        self.trainable = [rule for rule in self.rules if sum(
            bool(row.get("confirmed_entry")) and (not self.research or not screening(row, self.execution))
            for d in dates[:a]
            for _, row in development[d].get(rule, [])
        ) >= settings["min_trades"]]

    def optimizers(self):
        if not self.enhanced:
            return {rule: [algorithms.initialize(self.settings["seed"] + i)
                           for i in range(len(self.folds[rule]))] for rule in self.trainable}
        # Named streams keep each rule, fold, method and seed independent.
        def initialize(stream, method):
            if method == "Hierarchical":
                return learning_hierarchy.initialize(stream)
            return algorithms.initialize(stream, enhanced=True)

        return {rule: {str(seed): [
                    {method: initialize(f"{seed}/{rule}/{i}/{method}", method)
                     for method in self.methods[:-1]} for i in range(len(self.folds[rule]))]
                    for seed in self.settings["seeds"]} for rule in self.trainable}

    def cycle_limit(self):
        if not self.research:
            return 240
        interval = self.settings["validate_every"]
        blocks = (self.settings["updates"] + interval - 1) // interval
        return blocks * len(self.methods) * len(self.trainable) * len(self.settings["seeds"])

    def grid(self):
        for rule in self.rules:
            for risk in ((1., .5, .25) if self.enhanced else (1., .5)):
                for target in (2., 1., 1.5, 2.5, 3.):
                    model = dict(method="Fixed", risk=risk, target_r=target)
                    result, models = self.evaluate(rule, fixed=model)
                    result.update(risk=risk, target_r=target)
                    if rule == self.base and risk == 1 and target == 2:
                        result["method"] = "DR1"
                    yield result, models

    def cycle(self, optimizers, cycle):
        if self.enhanced:
            group, index = divmod(cycle - 1, len(self.methods))
            rotation, slot = divmod(group, len(self.trainable))
            rule = self.trainable[slot]
            seeds = self.settings["seeds"]
            seed = seeds[rotation % len(seeds)]
            states = optimizers[rule][str(seed)]
            method = self.methods[index]
            steps = 1
            if self.research and method != "Ensemble":
                # A partial last batch never overshoots the requested update count.
                budget = self.settings["updates"]
                remaining = budget - states[0][method]["steps"] % budget
                steps = min(self.settings["validate_every"], remaining)
            return self.evaluate(rule, cycle, states, method=method, seed=seed, steps=steps)
        # A pair of cycles updates both methods for one rule. Each rule and
        # expanding window has independent optimizer state and random streams.
        rule = self.trainable[((cycle - 1) // 2) % len(self.trainable)]
        return self.evaluate(rule, cycle, optimizers[rule])

    def evaluate(self, rule, cycle=0, optimizers=None, fixed=None, method=None, seed=None, steps=1):
        train_results, runs, models, examples, diagnostics = [], [], [], [], []
        counts = Counter()
        for i, (train, valid) in enumerate(self.folds[rule]):
            def evaluate_train(action):
                # step always evaluates the deterministic candidate last.
                nonlocal result
                run = train.run(action, self.cost, execution=self.execution)
                result = metrics([run], "training")
                if self.enhanced:
                    result.update(risk_skips=run["risk_skips"], max_held=run["max_held"])
                    return shaped_reward(result, run, self.settings, list(returns(run["curve"])))
                return reward(result, self.settings)

            result = None
            if fixed or method == "Ensemble":
                model = (dict(fixed) if fixed else
                         algorithms.ensemble([optimizers[i][m]["latest"] for m in self.methods[:-1]]))
                score = evaluate_train(action_for(model))
                if self.enhanced:
                    score = score[0]
            elif self.enhanced:
                state = optimizers[i][method]
                for _ in range(steps):
                    if method == "Hierarchical":
                        model, score = learning_hierarchy.step(state, evaluate_train)
                    else:
                        model, score = algorithms.step(state, evaluate_train, method=method)
                state["latest"] = model
                diagnostics.append(state["diagnostics"])
            else:
                model, score = algorithms.step(optimizers[i], evaluate_train)
            if self.enhanced:
                model = dict(model, execution=self.execution)
            if self.research:
                model["reference"] = train._reference
            train_results.append(dict(result, reward=score))
            models.append(model)
            policy = action_for(model)

            def counted(stamp, symbol, features, action, blocked, regime):
                counts[action] += 1
                if self.enhanced and len(examples) < (i + 1) * 2:
                    why = algorithms.explain(model, features)
                    if blocked:
                        why += f" Blocked by {blocked.lower()}."
                    examples.append(dict(date=stamp, symbol=symbol, action=action_label(action),
                                         reason=why, regime=regime))

            runs.append(valid.run(policy, self.cost, execution=self.execution, observe=counted))

        current = metrics(runs, models[-1]["method"], cycle, train_results[-1]["sharpe"])
        current.update(entry_rule=rule, arrangement=arrangement(rule, models[-1], counts))
        validation = [metrics([run], "validation") for run in runs]
        current["folds"] = [
            dict(training=t["sharpe"], reward=t["reward"], train_roi=t["roi"],
                 train_drawdown=t["drawdown"], train_closed=t["closed"],
                 validation=v["sharpe"], closed=v["closed"], validation_roi=v["roi"],
                 validation_drawdown=v["drawdown"], max_held=t.get("max_held"),
                 train_risk_skips=t.get("risk_skips"), diagnostics=diagnostics[i] if diagnostics else {})
            for i, (t, v) in enumerate(zip(train_results, validation))]
        eligibility(train_results, validation, current, self.settings)
        if self.enhanced:
            current.update(seed=seed, examples=examples, regimes=regime_performance(runs, returns),
                           actions={action_label(k): n for k, n in counts.most_common()},
                           risk_skips=sum(r["risk_skips"] for r in runs),
                           diagnostics=diagnostics[-1] if diagnostics else {})
        if self.research:
            current["screen_skips"] = sum(r["screen_skips"] for r in runs)
            if not fixed:
                source = "RL" if method == "Ensemble" else method
                current.update(updates=optimizers[-1][source]["steps"],
                               training_steps=0 if method == "Ensemble" else steps,
                               analysis=diagnose([v for _, v in self.folds[rule]],
                                                 [action_for(m) for m in models], self.cost, self.execution))
        return current, models
