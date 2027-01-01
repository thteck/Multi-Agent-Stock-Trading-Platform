"""Small, CPU-only linear actor and critic for the enhanced training experiments.

Stochastic rollouts and per-decision targets live for one update only. All adaptation
uses the training replay, never a validation or reserved score.
"""
from math import exp, isfinite, log, sqrt
from operator import mul
from statistics import fmean, pstdev


GAMMA = .995
CLIP = .2
EPOCHS = 3
BATCH_SIZE = 256
PATIENCE = 4


def outcome(result):
    """Accept a scalar terminal objective or an objective with daily increments."""
    score, daily = result if isinstance(result, tuple) else (result, None)
    score = float(score)
    if daily is not None:
        daily = list(map(float, daily))
    if not isfinite(score) or (daily is not None and not all(map(isfinite, daily))):
        raise ValueError("Expected a finite training reward")
    return score, daily


def progress(state, score):
    """Track material improvements to the *greedy* training score."""
    if "best_reward" not in state or score > state["best_reward"] + 1e-6:
        state.update(best_reward=score, stale_steps=0)
    else:
        state["stale_steps"] += 1
    stale = state["stale_steps"]
    state["diagnostics"].update(stale_steps=stale, stagnant=stale >= PATIENCE)


def _returns(score, daily):
    """Discount per session, once per date regardless of the number of setups.

    The final residual reconciles shaped rewards with the portfolio objective
    before discounting. A setup seen at close t first earns a reward on day t+1.
    """
    values = [0.] * len(daily)
    future = 0.
    residual = score - sum(daily)
    for day in reversed(range(len(daily))):
        future = daily[day] + residual + GAMMA * future
        values[day] = future
        residual = 0.
    return values


def _dot(left, right):
    return sum(map(mul, left, right))


def _distribution(weights, features):
    logits = [_dot(row, features) for row in weights]
    peak = max(logits)
    mass = [exp(x - peak) for x in logits]
    total = sum(mass)
    return [x / total for x in mass]


def _entropy(probabilities):
    return -sum(p * log(p) for p in probabilities if p)


class _Rollout:
    def __init__(self, weights, actions, rng):
        self.weights, self.actions, self.rng = weights, actions, rng
        self.samples = []
        self.day = -1

    def on_day(self, index):
        if index != self.day + 1:
            raise ValueError("Replay must visit consecutive days starting at zero.")
        self.day = index

    def __call__(self, features):
        probabilities = _distribution(self.weights, features)
        action = self.rng.choices(range(len(self.actions)), weights=probabilities)[0]
        self.samples.append((self.day, tuple(features), action, probabilities))
        return self.actions[action]


def _zeros(rows, width):
    return [[0.] * width for _ in range(rows)]


def _actor_gradient(gradient, features, probabilities, action, advantage, bonus):
    """Accumulate advantage * grad(log pi) + bonus * grad(entropy)."""
    entropy = _entropy(probabilities)
    for i, (row, p) in enumerate(zip(gradient, probabilities)):
        delta = advantage * ((action == i) - p)
        if p:
            delta -= bonus * p * (log(p) + entropy)
        for j, x in enumerate(features):
            row[j] += delta * x


def _adam(state, gradient, count, rate, *, critic=False):
    """One ascent step with mean gradient, unit norm cap and bias correction."""
    key = "critic" if critic else "weights"
    prefix = "critic_" if critic else ""
    moment, variance = state[prefix + "m"], state[prefix + "v"]
    t = state[prefix + "updates"] = state[prefix + "updates"] + 1
    norm = max(count, sqrt(sum(_dot(row, row) for row in gradient)))
    scale = rate * sqrt(1 - .999 ** t) / (1 - .9 ** t)
    for row, delta, m, v in zip(state[key], gradient, moment, variance):
        for j, value in enumerate(delta):
            g = value / norm
            m[j] = .9 * m[j] + .1 * g
            v[j] = .999 * v[j] + .001 * g * g
            row[j] += scale * m[j] / (sqrt(v[j]) + 1e-8)


def _reinforce(state, episodes, rate, bonus):
    """Full-portfolio policy gradient with leave-one-out baseline."""
    average = fmean(score for _, score, _ in episodes)
    weights = state["weights"]
    gradient = _zeros(len(weights), len(weights[0]))
    count = 0
    for rollout, score, _ in episodes:
        advantage = (score - average) * len(episodes) / (len(episodes) - 1)
        for day, features, action, probabilities in rollout.samples:
            if day >= 0 and day == rollout.day:
                continue  # An order placed on the last close cannot fill.
            _actor_gradient(gradient, features, probabilities, action, advantage, bonus)
            count += 1
    if count:
        _adam(state, gradient, count, rate)


def _advantages(critic, episodes):
    """Monte Carlo advantage from the frozen critic and discounted portfolio path."""
    samples = []
    for rollout, score, daily in episodes:
        if rollout.day >= 0 and (daily is None or len(daily) != rollout.day + 1):
            raise ValueError("PPO needs one daily reward per replay session.")
        targets = _returns(score, daily) if daily else [score]
        for day, features, action, probabilities in rollout.samples:
            if day + 1 >= len(targets):
                continue
            target = targets[day + 1]
            advantage = target - _dot(critic, features)
            samples.append((features, action, probabilities[action], advantage, target))
    if not samples:
        return []
    advantages = [sample[3] for sample in samples]
    mean = fmean(advantages)
    spread = max(1e-8, pstdev(advantages))
    return [(x, action, old, (value - mean) / spread, target)
            for x, action, old, value, target in samples]


def _clipped(ratio, advantage):
    # PPO-Clip removes gradients only when the change already improved the action
    # beyond its trust region. The opposite direction must remain trainable.
    return (ratio > 1 + CLIP and advantage > 0) or (ratio < 1 - CLIP and advantage < 0)


def _ppo(state, episodes, rng, rate, bonus):
    weights, critic = state["weights"], state["critic"][0]
    samples = _advantages(critic, episodes)
    loss, clipped = 0., 0
    for _ in range(EPOCHS):
        rng.shuffle(samples)
        for start in range(0, len(samples), BATCH_SIZE):
            batch = samples[start:start+BATCH_SIZE]
            gradient = _zeros(len(weights), len(critic))
            value_gradient = [0.] * len(critic)
            for features, action, old, advantage, target in batch:
                probabilities = _distribution(weights, features)
                ratio = probabilities[action] / old
                suppress = _clipped(ratio, advantage)
                clipped += suppress
                _actor_gradient(gradient, features, probabilities, action,
                                0. if suppress else ratio * advantage, bonus)
                error = target - _dot(critic, features)
                loss += error * error
                for j, x in enumerate(features):
                    value_gradient[j] += error * x
            _adam(state, gradient, len(batch), rate)
            _adam(state, [value_gradient], len(batch), rate * 2, critic=True)
    count = len(samples) * EPOCHS
    state["diagnostics"].update(clip_fraction=clipped / count if count else None,
                                critic_loss=loss / count if count else None)


def update(state, rng, evaluate, method, actions, width, episode_count):
    """Improve the working copy of an actor with training-only exploration."""
    stale = state.get("stale_steps", 0)
    restart = stale > 0 and stale % PATIENCE == 0
    if "weights" not in state:
        state["weights"] = _zeros(len(actions), width)
        if method == "PPO":
            state.update(critic=_zeros(1, width), critic_m=_zeros(1, width),
                         critic_v=_zeros(1, width), critic_updates=0)
    if restart:
        # Soften a stalled actor and break deterministic ties without changing
        # any previously retained model or resetting the random stream.
        for row in state["weights"]:
            for j, value in enumerate(row):
                row[j] = .5 * value + rng.gauss(0., .02)
    if restart or not state["steps"]:
        state.update(m=_zeros(len(actions), width), v=_zeros(len(actions), width), updates=0)

    base = .004 if method == "PPO" else .025
    rate = base / min(5., sqrt(1 + state["steps"] / 100))
    if stale >= PATIENCE:
        rate *= 1.5
    bonus = .05 if stale >= PATIENCE else .01
    episodes = []
    for _ in range(episode_count):
        rollout = _Rollout(state["weights"], actions, rng)
        score, daily = outcome(evaluate(rollout))
        episodes.append((rollout, score, daily))
    count = sum(len(r.samples) for r, _, _ in episodes)
    entropy = sum(_entropy(p) for r, _, _ in episodes for _, _, _, p in r.samples)
    normalized = min(1., entropy / (count * log(len(actions)))) if count else None
    state["diagnostics"] = dict(learning_rate=rate, entropy=normalized, decisions=count,
                                entropy_bonus=bonus, restarted=restart)
    if method == "PPO":
        _ppo(state, episodes, rng, rate, bonus)
    else:
        _reinforce(state, episodes, rate, bonus)
