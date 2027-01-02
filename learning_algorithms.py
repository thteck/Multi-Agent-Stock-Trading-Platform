"""Training-only optimizers for the same net portfolio reward.

The caller supplies a fresh replay for every evaluation. All optimizers
return a frozen deterministic policy, never the best sampled trajectory.
"""
from copy import deepcopy
from math import dist, exp, sqrt
from operator import mul
from random import Random
from statistics import fmean, median_low, pstdev

import learning_ppo
from learning_replay import FEATURES


# Tie-breaking starts with the original DR1 bracket. A skip has no target.
ACTIONS = ((1., 2.), (0., 2.), (.5, 2.), (.5, 1.5), (.5, 2.5), (1., 1.5), (1., 2.5),
           (.5, 1.), (.5, 3.), (1., 1.), (1., 3.))
# Keep legacy row indices stable when adding the quarter-risk brackets.
EXPANDED_ACTIONS = ACTIONS + tuple((.25, target) for target in (1., 1.5, 2., 2.5, 3.))
STOP = FEATURES.index("stop_distance")
CLOSE = FEATURES.index("close_location")
EPISODES = 4
GP_WINDOW = 32


def _matrix():
    return [[0.] * len(FEATURES) for _ in ACTIONS]


def initialize(seed, enhanced=False):
    """All mutable optimizer state fits in a bounded JSON checkpoint."""
    if enhanced:
        # Method-specific parameters are initialized lazily, once per seed and fold.
        return dict(seed=seed, steps=0, enhanced=True, diagnostics={})
    return dict(seed=seed, steps=0, weights=_matrix(), m=_matrix(), v=_matrix(), observations=[])


def _dot(left, right):
    return sum(map(mul, left, right))


def ensemble(models):
    """Freeze a group of policies trained on the same rule and window."""
    if len(models) < 2:
        raise ValueError("An ensemble needs at least two members.")
    return dict(method="Ensemble", members=deepcopy(list(models)))


def _vote(actions):
    positive = [(size, target) for size, target in actions if size > 0]
    if 2 * len(positive) <= len(actions):
        return 0., 2.
    # Pick the lower median on even splits so both values stay on the action grid.
    sizes, targets = zip(*positive)
    return median_low(sizes), median_low(targets)


def policy(model):
    """Compile a deterministic snapshot for selection or held-out replay."""
    if model["method"] == "Hierarchical":
        from learning_hierarchy import policy as hierarchical_policy
        return hierarchical_policy(model)
    if model["method"] == "Fixed":
        return lambda _: (model["risk"], model["target_r"])
    if model["method"] == "Ensemble":
        members = [policy(member) for member in model["members"]]
        def voted(features):
            return _vote([member(features) for member in members])

        # The hierarchy is the only member trained to rank signals and manage exits.
        for member in members:
            if hasattr(member, "exit"):
                voted.rank, voted.exit = member.rank, member.exit
        return voted
    if model["method"] == "Bayesian":
        def bracket(features):
            if (model["min_stop"] <= features[STOP] <= model["max_stop"]
                    and features[CLOSE] >= model["min_close"]):
                return model["size"], model["target"]
            return 0., 2.
        return bracket
    if model["method"] not in ("RL", "PPO"):
        raise ValueError("Unknown learning method")

    def greedy(features):
        scores = [_dot(row, features) for row in model["weights"]]
        return EXPANDED_ACTIONS[scores.index(max(scores))]
    return greedy


def _describe(action):
    size, target = action
    return f"{size:.0%} of risk budget at {target:g}R" if size else "skip"


def explain(model, features):
    """Describe a decision from the same frozen inputs used to choose its bracket."""
    method = model["method"]
    if method == "Hierarchical":
        from learning_hierarchy import explain as hierarchical_explanation
        return hierarchical_explanation(model, features)
    choice = _describe(policy(model)(features))
    if method == "Fixed":
        return f"Fixed rule chooses {choice}."
    if method == "Ensemble":
        votes = [member["method"] + " " + _describe(policy(member)(features))
                 for member in model["members"]]
        return f"Ensemble chooses {choice}. Votes were " + ", ".join(votes) + "."
    if method == "Bayesian":
        distance, close = features[STOP], features[CLOSE]
        upper = f"{model['max_stop']/10:.2%}" if model["max_stop"] < 1 else "unlimited"
        return (f"Bayesian rule chooses {choice}. Stop distance {distance/10:.2%} "
                f"(range {model['min_stop']/10:.2%} to {upper}), "
                f"close location {close:.1%} (minimum {model['min_close']:.1%}).")

    # Linear logit differences decompose exactly into per-feature contributions.
    weights = model["weights"]
    scores = [_dot(row, features) for row in weights]
    first, second = sorted(range(len(scores)), key=scores.__getitem__, reverse=True)[:2]
    parts = [(name.replace("_", " "), (a - b) * x)
             for name, a, b, x in zip(FEATURES, weights[first], weights[second], features)]
    top = sorted(parts, key=lambda pair: abs(pair[1]), reverse=True)[:3]
    drivers = ", ".join(f"{name} {value:+.3f}" for name, value in top if value)
    margin = scores[first] - scores[second]
    other = _describe(EXPANDED_ACTIONS[second])
    detail = f"Main score differences were {drivers}." if drivers else "Action order broke the tie."
    return f"{method} chooses {choice} over {other} by {margin:.3f}. {detail}"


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


def _propose(observations, rng, expanded=False):
    # The first trial halves risk while retaining the original 2R target.
    if not observations:
        return [0., 1., 0., .5 if expanded else 0., .5]
    best, _ = max(observations, key=lambda pair: pair[1])
    candidates = []
    for _ in range(32):
        # Explore the whole space and refine the strongest observed policy.
        candidates.append([rng.random(), rng.random(), rng.random(),
                           rng.choice((0., .5, 1.) if expanded else (0., 1.)),
                           rng.choice((0., .25, .5, .75, 1.))])
        local = [min(1., max(0., rng.gauss(v, .12))) for v in best[:3]]
        candidates.append([*local, *best[3:]])
    seen = {tuple(x) for x, _ in observations}
    return max((x for x in candidates if tuple(x) not in seen), key=_acquisition(observations))


def _bayesian(point, expanded=False):
    # Stop distance uses the replay's scale (10% or wider maps to 1).
    low, high, close, size, target = point
    risk = {0.: .25, .5: .5, 1.: 1.}[size] if expanded else .5 + .5 * size
    return dict(method="Bayesian", min_stop=.3 * low, max_stop=.4 + .6 * high,
                min_close=.9 * close, size=risk, target=1. + 2 * target)


def step(state, evaluate, method=None):
    """Run one isolated enhanced optimizer or alternate legacy RL and Bayesian steps."""
    expanded = state.get("enhanced", False)
    stream = f'{state["seed"]}:{state["steps"]}'
    if expanded:
        if method not in ("RL", "PPO", "Bayesian") or method != state.get("method", method):
            raise ValueError("Use one optimizer state per training method.")
        stream += ":" + method
    elif method is not None:
        raise ValueError("Explicit methods require an enhanced optimizer.")
    rng = Random(stream)

    def score(action):
        return learning_ppo.outcome(evaluate(action))[0]

    if expanded and method in ("PPO", "RL"):
        # Mutate only the working copy until the deterministic replay succeeds.
        pending = deepcopy(state)
        learning_ppo.update(pending, rng, evaluate, method, EXPANDED_ACTIONS, len(FEATURES), EPISODES)
        model = dict(method=method, weights=[row.copy() for row in pending["weights"]])
        reward = score(policy(model))
        learning_ppo.progress(pending, reward)
        state.update(pending)
    elif not expanded and state["steps"] % 2 == 0:
        # A pause or failed greedy replay must not commit a partial update.
        pending = {key: [row.copy() for row in state[key]] for key in ("weights", "m", "v")}
        model = _reinforce(dict(steps=state["steps"], **pending), rng, score)
        reward = score(policy(model))
        state.update(pending)
    else:
        observations = state.get("observations", [])
        point = _propose(observations, rng, expanded)
        model = _bayesian(point, expanded)
        reward = score(policy(model))
        observations.append([point, reward])
        state["observations"] = observations
        if len(observations) > GP_WINDOW:
            # Retain the eight best older trials plus the 24 most recent.
            recent = GP_WINDOW - 8
            older = sorted(observations[:-recent], key=lambda pair: -pair[1])
            observations[:] = older[:8] + observations[-recent:]
        if expanded:
            learning_ppo.progress(state, reward)
    if expanded:
        state["method"] = method
    state["steps"] += 1
    return model, reward
