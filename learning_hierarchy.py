"""Training-only hierarchical PPO and its deterministic replay policy.

The entry decision is binary. Size and target are sampled only on acceptance,
and exit decisions only on open positions. The simulator owns all fills, costs,
risk limits and next-session order timing. No trajectory enters a checkpoint.
"""
from collections import Counter
from copy import deepcopy
from math import isfinite, log, sqrt, tanh
from random import Random
from statistics import fmean, pstdev

import learning_ppo as ppo
from learning_replay import FEATURES


HEADS = {"entry": ("take", "skip"), "size": (.25, .5, 1.),
         "target": (2., 1., 1.5, 2.5, 3.), "exit": ("hold", "close", "breakeven", "trail")}
EXIT_FEATURES = ("unrealised_r", "max_favourable_r", "age", "remaining_stop_r", "close_location_now")
REGIMES = ("bull", "bear", "sideways")
REGIME_INDEX = {regime: FEATURES.index(regime + "_market") for regime in REGIMES}
LOCAL = ("bias", "atr", "ma_slope", "relative_strength", "relative_volume", "close_location")
MIN_DAYS = 12
EPISODES = 4
# (actor learning rate, session discount, entropy bonus). The UCB selector
# compares improvements of the deterministic TRAINING policy after each update.
ARMS = ((.004, .995, .01), (.002, .99, .005), (.006, .97, .02), (.003, .999, .003))


def _names(exit_head):
    base = FEATURES + (EXIT_FEATURES if exit_head else ())
    local = LOCAL + (EXIT_FEATURES[:3] if exit_head else ())
    return base + tuple(f"{regime} {name}" for regime in REGIMES for name in local)


_NAMES = {exiting: _names(exiting) for exiting in (False, True)}
_LOCAL_INDEX = {exiting: tuple(_NAMES[exiting].index(name) for name in
                             LOCAL + (EXIT_FEATURES[:3] if exiting else ())) for exiting in (False, True)}


def _regime(features):
    for regime, index in REGIME_INDEX.items():
        if features[index] > .5:
            return regime
    return "unknown"


def _inputs(features, regimes, exiting=False):
    """Add regime-specific slopes to pooled actor and critic functions.

    A sparse or unknown regime uses only the pooled coefficients. Calendar
    coverage is measured from training decisions, never from validation dates.
    """
    if len(features) != len(FEATURES) + (len(EXIT_FEATURES) if exiting else 0):
        raise ValueError("Unexpected hierarchical policy feature count.")
    regime = _regime(features)
    vector = list(features)
    if regime not in regimes:
        for index in REGIME_INDEX.values():
            vector[index] = 0.
    indexes = _LOCAL_INDEX[exiting]
    for name in REGIMES:
        if name == regime and regime in regimes:
            vector.extend(features[i] for i in indexes)
        else:
            vector.extend([0.] * len(indexes))
    return tuple(vector)


def _head(name):
    width = len(_NAMES[name == "exit"])
    rows = len(HEADS[name])
    return dict(weights=ppo._zeros(rows, width), m=ppo._zeros(rows, width), v=ppo._zeros(rows, width),
                updates=0, critic=ppo._zeros(1, width), critic_m=ppo._zeros(1, width),
                critic_v=ppo._zeros(1, width), critic_updates=0)


def initialize(seed):
    """Create one independent stream for an entry rule, seed and training fold."""
    return dict(seed=seed, steps=0, diagnostics={}, regimes=[], arms=[[0, 0.] for _ in ARMS])


def _size_choices(take):
    # Propensity is a policy preference, not a calibrated probability of profit.
    return 1 if take < .52 else 2 if take < .65 else 3


class _Policy:
    """Immutable inference parameters. No per-symbol state on shared replays."""

    def __init__(self, weights, regimes):
        self.weights = weights
        self.regimes = regimes

    def confidence(self, features):
        """Return the learned probability of taking a setup in the stochastic policy."""
        vector = _inputs(features, self.regimes)
        return ppo._distribution(self.weights["entry"], vector)[0]

    rank = confidence

    def _choose(self, head, vector, probabilities, symbol):
        return probabilities.index(max(probabilities))

    def enter(self, symbol, features):
        vector = _inputs(features, self.regimes)
        gate = ppo._distribution(self.weights["entry"], vector)
        if self._choose("entry", vector, gate, symbol) == 1:
            return 0., 2.
        # Mask higher-risk actions before sampling. PPO uses the exact same
        # support when calculating the likelihood ratio in later epochs.
        choices = _size_choices(gate[0])
        size = ppo._distribution(self.weights["size"][:choices], vector)
        risk = HEADS["size"][self._choose("size", vector, size, symbol)]
        targets = ppo._distribution(self.weights["target"], vector)
        return risk, HEADS["target"][self._choose("target", vector, targets, symbol)]

    def __call__(self, features):
        return self.enter(None, features)

    def exit(self, symbol, features):
        vector = _inputs(features, self.regimes, exiting=True)
        probabilities = ppo._distribution(self.weights["exit"], vector)
        return HEADS["exit"][self._choose("exit", vector, probabilities, symbol)]


def policy(model):
    """Compile a frozen model suitable for concurrent independent backtests."""
    return _Policy(model["heads"], model["regimes"])


def explain(model, features):
    """Show actual contributions to the take-versus-skip logit and sizing cap."""
    actor = policy(model)
    take = actor.confidence(features)
    risk, target = actor(features)
    regime = _regime(features)
    source = regime if regime in actor.regimes else "pooled"
    vector = _inputs(features, actor.regimes)
    yes, no = actor.weights["entry"]
    components = [((a - b) * x, name.replace("_", " "))
                  for name, a, b, x in zip(_NAMES[False], yes, no, vector, strict=True)]
    components.sort(key=lambda item: -abs(item[0]))
    drivers = ", ".join(f"{name} {amount:+.3f}" for amount, name in components[:3] if amount)
    cap = HEADS["size"][_size_choices(take)-1]
    choice = f"use {risk:.0%} of the per-trade risk budget at {target:g}R" if risk else "skip"
    return (f"Hierarchical {source} policy chooses to {choice}. Take propensity {take:.1%}, "
            f"size cap {cap:.0%}. " + (f"Gate contributions include {drivers}." if drivers else "Gate logits tied."))


class _Rollout(_Policy):
    """Collect sampled decisions by order until their net outcome is known."""

    def __init__(self, weights, regimes, rng):
        super().__init__(weights, regimes)
        self.rng = rng
        self.day = -1
        self.dates = {name: set() for name in REGIMES}
        self.samples = {name: [] for name in HEADS}
        self.open = {}
        self.resolved = self.exit_feedback = 0
        self.entropy = 0.

    def on_day(self, index):
        if index != self.day + 1:
            raise ValueError("Expected consecutive training sessions.")
        self.day = index

    def _choose(self, head, vector, probabilities, symbol):
        count = len(probabilities)
        if count == 1:
            return 0  # The confidence cap makes this a forced decision.
        action = self.rng.choices(range(count), weights=probabilities)[0]
        self.entropy += ppo._entropy(probabilities) / log(count)
        # The last slot is populated only by a later resolution of this order.
        sample = [self.day, vector, action, probabilities[action], count, None]
        self.samples[head].append(sample)
        if head == "entry":
            if action == 1:
                return action
            self.open[symbol] = []
        if symbol in self.open:
            self.open[symbol].append((head, sample))
        return action

    def enter(self, symbol, features):
        regime = _regime(features)
        if regime in self.dates:
            self.dates[regime].add(self.day)
        return super().enter(symbol, features)

    def resolve(self, symbol, net_r):
        """Credit net R to the original choice and subsequent changes to exit decisions."""
        trajectory = self.open.pop(symbol, ())
        if net_r is None or not trajectory:
            return
        net = float(net_r)
        if not isfinite(net):
            raise ValueError("Expected a finite realised trade outcome.")
        self.resolved += 1
        for head, sample in trajectory:
            credit = net
            if head == "exit":
                # Reward only the remaining price move from that close. The
                # portfolio signal still includes marked P&L and all costs.
                credit -= 3 * sample[1][len(FEATURES)]
                self.exit_feedback += 1
            elif head == "size":
                credit *= HEADS["size"][sample[2]]
            sample[-1] = (self.day, max(-4., min(4., credit)))


def _future(score, daily, gamma):
    """Discount by session and reconcile terminal adjustments with the episode score."""
    if not daily:
        return [score]
    values = [0.] * len(daily)
    remaining = score - sum(daily)
    for i in reversed(range(len(daily))):
        remaining += daily[i]
        values[i] = remaining
        remaining *= gamma
    return values


def _targets(head, episodes, gamma, critic):
    """Pair sampled choices with portfolio returns and symbol-specific trade credit."""
    rows = []
    for trajectory, future in episodes:
        for day, vector, action, old, count, resolved in trajectory.samples[head]:
            if day + 1 >= len(future):
                continue  # Decisions after the last close cannot execute.
            target = future[day + 1]
            if resolved is not None:
                end, credit = resolved
                target += gamma ** max(0, end - day - 1) * credit
            rows.append((vector, action, old, count, target, target - ppo._dot(critic, vector)))
    if not rows:
        return []
    advantages = [row[-1] for row in rows]
    average, deviation = fmean(advantages), pstdev(advantages)
    if deviation < 1e-8:
        # A single observed outcome still has a meaningful critic residual.
        average, deviation = 0., max(1., abs(average))
    return [(x, a, old, n, target, (advantage-average)/deviation)
            for x, a, old, n, target, advantage in rows]


def _update_head(state, rows, rng, rate, bonus):
    """Optimize the conditional actor and its own value baseline using clipped PPO."""
    weights, critic = state["weights"], state["critic"][0]
    loss, clipped = 0., 0
    for _ in range(ppo.EPOCHS):
        rng.shuffle(rows)
        for start in range(0, len(rows), ppo.BATCH_SIZE):
            batch = rows[start:start + ppo.BATCH_SIZE]
            gradient = ppo._zeros(len(weights), len(critic))
            value_gradient = [0.] * len(critic)
            for vector, action, old, count, target, advantage in batch:
                probabilities = ppo._distribution(weights[:count], vector)
                ratio = probabilities[action] / old
                suppress = ppo._clipped(ratio, advantage)
                clipped += suppress
                ppo._actor_gradient(gradient, vector, probabilities, action,
                                    0. if suppress else ratio * advantage, bonus)
                error = target - ppo._dot(critic, vector)
                loss += error**2
                for i, value in enumerate(vector):
                    value_gradient[i] += error * value
            ppo._adam(state, gradient, len(batch), rate)
            ppo._adam(state, [value_gradient], len(batch), rate * 2, critic=True)
    return loss, clipped, len(rows) * ppo.EPOCHS


def _arm(arms):
    """Explore each preset once, then favour gains with a UCB exploration allowance."""
    for index, (n, _) in enumerate(arms):
        if not n:
            return index
    total = sum(n for n, _ in arms)
    utilities = [gain / n + sqrt(2 * log(total) / n) for n, gain in arms]
    return utilities.index(max(utilities))


def step(state, evaluate):
    """Make one atomic update. Evaluate the frozen training policy last."""
    pending = deepcopy(state)
    index = _arm(pending["arms"])
    rate, gamma, bonus = ARMS[index]
    rng = Random(f'{pending["seed"]}:{pending["steps"]}:hierarchical')
    if "heads" not in pending:
        pending["heads"] = {name: _head(name) for name in HEADS}
    heads = pending["heads"]
    weights = {name: head["weights"] for name, head in heads.items()}
    stale = pending.get("stale_steps", 0)
    restart = stale > 0 and stale % ppo.PATIENCE == 0
    if restart:
        # Retain action ordering while softening overconfident logits. A new
        # Adam trajectory is independent of the previous plateau's momentum.
        for name, head in heads.items():
            for row in head["weights"]:
                for j in range(len(row)):
                    row[j] *= .75
            width = len(head["weights"][0])
            head.update(updates=0, m=ppo._zeros(len(HEADS[name]), width),
                        v=ppo._zeros(len(HEADS[name]), width))
        bonus *= 2

    episodes = []
    coverage = {name: set() for name in REGIMES}
    decisions = Counter()
    entropy = 0.
    for _ in range(EPISODES):
        trajectory = _Rollout(weights, pending["regimes"], rng)
        score, daily = ppo.outcome(evaluate(trajectory))
        if trajectory.day >= 0 and (daily is None or trajectory.day + 1 != len(daily)):
            raise ValueError("Hierarchical PPO needs one daily reward per session.")
        episodes.append((trajectory, _future(score, daily, gamma)))
        entropy += trajectory.entropy
        decisions.update({name: len(rows) for name, rows in trajectory.samples.items()})
        for name, days in trajectory.dates.items():
            # Exclude final-close proposals just as in the advantage calculation.
            coverage[name].update(days - {trajectory.day})

    loss, clipped, count = 0., 0, 0
    for name, head in heads.items():
        rows = _targets(name, episodes, gamma, head["critic"][0])
        error, suppressed, samples = _update_head(head, rows, rng, rate, bonus)
        loss += error
        clipped += suppressed
        count += samples
    pending["regimes"] = [name for name in REGIMES if len(coverage[name]) >= MIN_DAYS]
    model = dict(method="Hierarchical", heads=deepcopy(weights), regimes=pending["regimes"].copy())
    score, _ = ppo.outcome(evaluate(policy(model)))
    arm = pending["arms"][index]
    arm[0] += 1
    arm[1] += tanh(score - pending.get("previous_score", score))
    pending["previous_score"] = score
    pending["steps"] += 1
    params = dict(learning_rate=rate, gamma=gamma, entropy_bonus=bonus, clip=ppo.CLIP,
                  epochs=ppo.EPOCHS, batch_size=ppo.BATCH_SIZE, episodes=EPISODES)
    total = sum(decisions.values())
    pending["diagnostics"] = dict(
        **params, hyperparameters=params, tuning_arm=index, arm_trials=[n for n, _ in pending["arms"]],
        decisions=total, head_decisions=dict(decisions), regimes=pending["regimes"].copy(),
        resolved_trades=sum(t.resolved for t, _ in episodes),
        exit_feedback=sum(t.exit_feedback for t, _ in episodes),
        entropy=min(1., entropy/total) if total else None,
        clip_fraction=clipped/count if count else None, critic_loss=loss/count if count else None,
        restarted=restart)
    ppo.progress(pending, score)
    state.update(pending)
    return model, score
