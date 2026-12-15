"""Two training-only optimizers for the same net portfolio reward.

The caller supplies a fresh replay for every evaluation. Both optimizers
return a frozen deterministic policy, never the best sampled trajectory.
"""
from math import dist, exp, isfinite, sqrt
from operator import mul
from random import Random
from statistics import fmean, pstdev

from learning_replay import FEATURES


# Tie-breaking starts with the original DR1 bracket. A skip has no target.
ACTIONS = ((1., 2.), (0., 2.), (.5, 2.), (.5, 1.5), (.5, 2.5), (1., 1.5), (1., 2.5),
           (.5, 1.), (.5, 3.), (1., 1.), (1., 3.))
STOP = FEATURES.index("stop_distance")
CLOSE = FEATURES.index("close_location")
EPISODES = 4
GP_WINDOW = 32


def _matrix():
    return [[0.] * len(FEATURES) for _ in ACTIONS]


def initialize(seed):
    """All mutable optimizer state fits in a bounded JSON checkpoint."""
    return dict(seed=seed, steps=0, weights=_matrix(), m=_matrix(), v=_matrix(), observations=[])


def _dot(left, right):
    return sum(map(mul, left, right))


def policy(model):
    """Compile a deterministic snapshot for selection or held-out replay."""
    if model["method"] == "Bayesian":
        def bracket(features):
            if (model["min_stop"] <= features[STOP] <= model["max_stop"]
                    and features[CLOSE] >= model["min_close"]):
                return model["size"], model["target"]
            return 0., 2.
        return bracket
    if model["method"] != "RL":
        raise ValueError("Unknown learning method")

    def greedy(features):
        scores = [_dot(row, features) for row in model["weights"]]
        return ACTIONS[scores.index(max(scores))]
    return greedy


def _episode(weights, rng, evaluate):
    """Sum the log-policy gradients online, without retaining a trajectory."""
    gradient = _matrix()

    def sample(features):
        scores = [_dot(row, features) for row in weights]
        peak = max(scores)
        masses = [exp(x - peak) for x in scores]
        action = rng.choices(range(len(ACTIONS)), weights=masses)[0]
        total = sum(masses)
        for i, row in enumerate(gradient):
            error = (i == action) - masses[i] / total
            for j, value in enumerate(features):
                row[j] += error * value
        return ACTIONS[action]

    return evaluate(sample), gradient


def _reinforce(state, rng, evaluate):
    """One REINFORCE update with a leave-one-episode-out baseline and Adam."""
    episodes = [_episode(state["weights"], rng, evaluate) for _ in range(EPISODES)]
    average = fmean(reward for reward, _ in episodes)
    update = _matrix()
    for reward, gradient in episodes:
        # (reward - mean of other returns) / batch size.
        advantage = (reward - average) / (EPISODES - 1)
        for row, sample in zip(update, gradient):
            for j, score in enumerate(sample):
                row[j] += advantage * score

    norm = max(1., sqrt(sum(_dot(row, row) for row in update)))
    t = state["steps"] // 2 + 1
    for row, gradient, m, v in zip(state["weights"], update, state["m"], state["v"]):
        for j, value in enumerate(gradient):
            g = value / norm
            m[j] = .9 * m[j] + .1 * g
            v[j] = .999 * v[j] + .001 * g * g
            mean = m[j] / (1 - .9 ** t)
            variance = v[j] / (1 - .999 ** t)
            row[j] += .05 * mean / (sqrt(variance) + 1e-8)
    return dict(method="RL", weights=[row.copy() for row in state["weights"]])


def _kernel(x, y):
    # Squared exponential on normalized parameters, length scale 0.5.
    return exp(-2 * dist(x, y) ** 2)


def _solve(lower, values):
    """Forward substitution for a lower triangular Cholesky factor."""
    result = []
    for row, value in zip(lower, values):
        result.append((value - _dot(row, result)) / row[-1])
    return result


def _acquisition(observations):
    """Gaussian process upper confidence bound in standardized reward units."""
    points, rewards = zip(*observations)
    center, spread = fmean(rewards), pstdev(rewards) or 1.
    lower = []
    for i, x in enumerate(points):
        row = _solve(lower, [_kernel(x, y) for y in points[:i]])
        # A small observation noise term keeps near-duplicate trials stable.
        row.append(sqrt(1.0001 - _dot(row, row)))
        lower.append(row)
    whitened = _solve(lower, [(y - center) / spread for y in rewards])

    def ucb(x):
        row = _solve(lower, [_kernel(x, y) for y in points])
        mean = _dot(row, whitened)
        sigma = sqrt(max(0., 1. - _dot(row, row)))
        return mean + 1.5 * sigma
    return ucb


def _propose(observations, rng):
    # The first trial halves risk while retaining the original 2R target.
    if not observations:
        return [0., 1., 0., 0., .5]
    best, _ = max(observations, key=lambda pair: pair[1])
    candidates = []
    for _ in range(32):
        # Explore the whole space and refine the strongest observed policy.
        candidates.append([rng.random(), rng.random(), rng.random(),
                           rng.choice((0., 1.)), rng.choice((0., .25, .5, .75, 1.))])
        local = [min(1., max(0., rng.gauss(v, .12))) for v in best[:3]]
        candidates.append([*local, *best[3:]])
    seen = {tuple(x) for x, _ in observations}
    return max((x for x in candidates if tuple(x) not in seen), key=_acquisition(observations))


def _bayesian(point):
    # Stop distance uses the replay's scale (10% or wider maps to 1).
    low, high, close, size, target = point
    return dict(method="Bayesian", min_stop=.3 * low, max_stop=.4 + .6 * high,
                min_close=.9 * close, size=.5 + .5 * size, target=1. + 2 * target)


def step(state, evaluate):
    """Alternate methods, using a reproducible independent random stream per step."""
    rng = Random(f'{state["seed"]}:{state["steps"]}')

    def score(action):
        reward = float(evaluate(action))
        if not isfinite(reward):
            raise ValueError("Expected a finite training reward")
        return reward

    if state["steps"] % 2 == 0:
        # A pause or failed greedy replay must not commit a partial update.
        pending = {key: [row.copy() for row in state[key]] for key in ("weights", "m", "v")}
        model = _reinforce(dict(steps=state["steps"], **pending), rng, score)
        reward = score(policy(model))
        state.update(pending)
    else:
        observations = state["observations"]
        point = _propose(observations, rng)
        model = _bayesian(point)
        reward = score(policy(model))
        observations.append([point, reward])
        if len(observations) > GP_WINDOW:
            # Retain the eight best older trials plus the 24 most recent.
            recent = GP_WINDOW - 8
            older = sorted(observations[:-recent], key=lambda pair: -pair[1])
            observations[:] = older[:8] + observations[-recent:]
    state["steps"] += 1
    return model, reward
