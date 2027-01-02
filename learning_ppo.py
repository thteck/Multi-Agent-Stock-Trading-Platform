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


def _distribution(weights, features, skip=None):
    """Softmax with an optional balanced prior over skip versus all brackets."""
    logits = [_dot(row, features) for row in weights]
    peak = max(logits)
    mass = [exp(x - peak) for x in logits]
    if skip is not None:
        # Equivalent to adding log(number of brackets) to the skip logit.
        # Zero weights therefore give exactly 50% skip for any bracket count.
        mass[skip] *= len(weights) - 1
    total = sum(mass)
    return [x / total for x in mass]


def _entropy(probabilities):
    return -sum(p * log(p) for p in probabilities if p)


class _Rollout:
    skip = None

    def __init__(self, weights, actions, rng):
        self.weights, self.actions, self.rng = weights, actions, rng
        self.samples = []
        self.credit = {}
        self.day = -1

    def on_day(self, index):
        if index != self.day + 1:
            raise ValueError("Replay must visit consecutive days starting at zero.")
        self.day = index

    def __call__(self, features):
        probabilities = _distribution(self.weights, features, self.skip)
        action = self.rng.choices(range(len(self.actions)), weights=probabilities)[0]
        self.samples.append((self.day, tuple(features), action, probabilities))
        return self.actions[action]


class _ResearchRollout(_Rollout):
    """Attach a closed trade's net R only to the decision that opened its order."""

    def __init__(self, weights, actions, rng):
        super().__init__(weights, actions, rng)
        self.skip, = (i for i, (risk, _) in enumerate(actions) if not risk)
        self.pending = {}

    def rank(self, features):
        # Ranking cannot draw an action, consume randomness or earn credit.
        return 1. - _distribution(self.weights, features, self.skip)[self.skip]

    def enter(self, symbol, features):
        action = self(features)
        if action[0]:
            self.pending[symbol] = len(self.samples) - 1
        return action

    def resolve(self, symbol, net_r):
        index = self.pending.pop(symbol, None)
        if index is None or net_r is None:
            return  # Cancelled or rejected orders receive portfolio feedback only.
        net_r = float(net_r)
        if not isfinite(net_r):
            raise ValueError("Expected a finite realised trade outcome.")
        # An order placed on day t can first earn a return on day t+1.
        delay = self.day - self.samples[index][0] - 1
        if delay < 0:
            raise ValueError("A trade cannot close before the next session.")
        self.credit[index] = GAMMA ** delay * max(-4., min(4., net_r))


def _zeros(rows, width):
    return [[0.] * width for _ in range(rows)]


def _actor_gradient(gradient, features, probabilities, action, advantage, bonus, skip=None):
    """Accumulate policy gradients and exploration relative to the sampling prior."""
    entropy = _entropy(probabilities)
    # Maximising -KL(policy || prior) keeps the research gate neutral at
    # initialisation. Plain entropy would push it back toward 15/16 entries.
    offset = log(len(probabilities) - 1) if skip is not None else 0.
    if skip is not None:
        entropy += probabilities[skip] * offset
    for i, (row, p) in enumerate(zip(gradient, probabilities)):
        delta = advantage * ((action == i) - p)
        if p:
            delta -= bonus * p * (log(p) + entropy - (offset if i == skip else 0.))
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
        for i, (day, features, action, probabilities) in enumerate(rollout.samples):
            if day >= 0 and day == rollout.day:
                continue  # An order placed on the last close cannot fill.
            _actor_gradient(gradient, features, probabilities, action,
                            advantage + rollout.credit.get(i, 0.), bonus, rollout.skip)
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
        for i, (day, features, action, probabilities) in enumerate(rollout.samples):
            if day + 1 >= len(targets):
                continue
            target = targets[day + 1] + rollout.credit.get(i, 0.)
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
    skip = episodes[0][0].skip
    samples = _advantages(critic, episodes)
    loss, clipped = 0., 0
    for _ in range(EPOCHS):
        rng.shuffle(samples)
        for start in range(0, len(samples), BATCH_SIZE):
            batch = samples[start:start+BATCH_SIZE]
            gradient = _zeros(len(weights), len(critic))
            value_gradient = [0.] * len(critic)
            for features, action, old, advantage, target in batch:
                probabilities = _distribution(weights, features, skip)
                ratio = probabilities[action] / old
                suppress = _clipped(ratio, advantage)
                clipped += suppress
                _actor_gradient(gradient, features, probabilities, action,
                                0. if suppress else ratio * advantage, bonus, skip)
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
        # Soften a positive actor gently. Reserve random perturbations for
        # policies that have never earned a positive training score.
        perturb = state.get("best_reward", 0.) <= 0
        for row in state["weights"]:
            for j, value in enumerate(row):
                row[j] = .5 * value + rng.gauss(0., .02) if perturb else .9 * value
    if restart or not state["steps"]:
        state.update(m=_zeros(len(actions), width), v=_zeros(len(actions), width), updates=0)

    base = .004 if method == "PPO" else .025
    rate = base / min(5., sqrt(1 + state["steps"] / 100))
    if stale >= PATIENCE:
        rate *= 1.5
    bonus = .05 if stale >= PATIENCE else .01
    episodes = []
    rollout_type = _ResearchRollout if state.get("research") else _Rollout
    for _ in range(episode_count):
        rollout = rollout_type(state["weights"], actions, rng)
        score, daily = outcome(evaluate(rollout))
        episodes.append((rollout, score, daily))
    count = sum(len(r.samples) for r, _, _ in episodes)
    entropy = sum(_entropy(p) for r, _, _ in episodes for _, _, _, p in r.samples)
    normalized = min(1., entropy / (count * log(len(actions)))) if count else None
    state["diagnostics"] = dict(learning_rate=rate, entropy=normalized, decisions=count,
                                entropy_bonus=bonus, restarted=restart)
    if state.get("research"):
        skips = sum(a == r.skip for r, _, _ in episodes for _, _, a, _ in r.samples)
        take = sum(1. - p[r.skip] for r, _, _ in episodes for _, _, _, p in r.samples)
        state["diagnostics"].update(resolved_trades=sum(len(r.credit) for r, _, _ in episodes),
                                    sampled_skips=skips, mean_entry_probability=take / count if count else None)
    if method == "PPO":
        _ppo(state, episodes, rng, rate, bonus)
    else:
        _reinforce(state, episodes, rate, bonus)
