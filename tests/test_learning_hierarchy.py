"""Deterministic tests for the hierarchical policy and its training signals."""
import json
import math
import unittest
from random import Random

import learning_hierarchy as hierarchy
from learning_replay import FEATURES, Replay
from tests.test_learning_replay import bar


def setup(**changes):
    values = dict(bias=1., risk_available=1., cash_fraction=1.)
    values.update(changes)
    return tuple(values.get(name, 0.) for name in FEATURES)


def freeze():
    return dict(method="Hierarchical", regimes=[],
                heads={name: hierarchy._head(name)["weights"] for name in hierarchy.HEADS})


def synthetic_market(policy):
    """Two simultaneous setups, one consistently loses and one consistently wins."""
    daily = [0.] * 26
    queue = []
    for day in range(len(daily)):
        if hasattr(policy, "on_day"):
            policy.on_day(day)
        for symbol, net, size in queue:
            daily[day] += size * net / 25
            if hasattr(policy, "resolve"):
                policy.resolve(symbol, net)
        queue = []
        if day == len(daily) - 1:
            break
        for symbol, direction in (("AAA", 1.), ("BBB", -1.)):
            x = setup(ma_slope=direction, relative_strength=direction, bull_market=1.)
            size, _ = policy.enter(symbol, x)
            if size:
                policy.exit(symbol, x + (0., .1, .1, .25, .6))
                queue.append((symbol, direction, size))
    return sum(daily), daily


class HierarchyTests(unittest.TestCase):
    def test_independent_gate_conditional_size_target_and_exit(self):
        frozen = freeze()
        # Even if the size head always prefers full risk, the gate masks it.
        weights = frozen["heads"]
        weights["size"][2][0] = 4.
        weights["size"][1][0] = 2.
        weights["target"][4][0] = 4.
        weights["exit"][3][0] = 3.
        weights["entry"][0][FEATURES.index("ma_slope")] = 1.
        policy = hierarchy.policy(frozen)
        policy.execution = {}
        policy.context_root = None
        self.assertEqual(policy(setup(ma_slope=-1)), (0., 2.))
        self.assertEqual(policy(setup(ma_slope=.01)), (.25, 3.))
        self.assertEqual(policy(setup(ma_slope=.2)), (.5, 3.))
        self.assertEqual(policy(setup(ma_slope=1)), (1., 3.))
        self.assertGreater(policy.rank(setup(ma_slope=1)), policy.rank(setup(ma_slope=-1)))
        self.assertEqual(policy.confidence(setup()), .5)
        self.assertEqual(policy.exit("BBB", setup() + (.3, .6, .2, .3, .7)), "trail")
        explanation = hierarchy.explain(frozen, setup(ma_slope=.2))
        self.assertIn("size cap 50%", explanation)
        self.assertIn("ma slope +0.200", explanation)
        self.assertIn("skip", hierarchy.explain(frozen, setup(ma_slope=-1)))

    def test_regime_specific_slopes_are_inactive_without_training_coverage(self):
        frozen = freeze()
        weights = frozen["heads"]["entry"]
        weights[1][hierarchy._NAMES[False].index("bear ma_slope")] = 1.
        bear = setup(bear_market=1., ma_slope=1.)
        self.assertEqual(hierarchy.policy(frozen)(bear), (.25, 2.))
        frozen["regimes"] = ["bear"]
        policy = hierarchy.policy(frozen)
        self.assertEqual(policy(bear), (0., 2.))
        self.assertEqual(policy(setup(bull_market=1., ma_slope=1.)), (.25, 2.))
        self.assertEqual(policy(setup(ma_slope=1.)), (.25, 2.))
        self.assertIn("bear policy", hierarchy.explain(frozen, bear))

    def test_resolve_assigns_only_its_symbols_outcome_and_remaining_exit_r(self):
        class First:
            def choices(self, *args, **kwargs):
                return [0]

        frozen = freeze()
        frozen["heads"]["entry"][0][0] = 1.
        rollout = hierarchy._Rollout(frozen["heads"], [], First())
        rollout.on_day(0)
        for symbol in ("A", "B", "C"):
            rollout.enter(symbol, setup())
        rollout.on_day(1)
        rollout.exit("B", setup() + (.2, .3, .1, .5, .7))
        rollout.on_day(2)
        rollout.resolve("B", 1.2)
        rollout.resolve("A", -1.5)
        rollout.resolve("C", None)
        self.assertEqual((rollout.resolved, rollout.exit_feedback), (2, 1))
        self.assertFalse(rollout.open)
        self.assertEqual([s[-1] for s in rollout.samples["entry"]], [(2, -1.5), (2, 1.2), None])
        self.assertAlmostEqual(rollout.samples["size"][1][-1][1], .3)
        self.assertAlmostEqual(rollout.samples["target"][1][-1][1], 1.2)
        self.assertAlmostEqual(rollout.samples["exit"][0][-1][1], .6)
        rows = hierarchy._targets("entry", [(rollout, [0., 0., 0.])], .5, [0.] * len(hierarchy._NAMES[False]))
        self.assertEqual([row[-2] for row in rows], [-.75, .6, 0.])

    def test_ranking_is_pure_and_uses_no_rollout_rng(self):
        rng = Random(101)
        rollout = hierarchy._Rollout(freeze()["heads"], [], rng)
        state = rng.getstate()
        for _ in range(40):
            self.assertEqual(rollout.rank(setup()), .5)
        self.assertEqual(rng.getstate(), state)
        self.assertFalse(any(rollout.samples.values()))

    def test_replay_attributes_next_open_exit_net_of_both_fees(self):
        class Greedy:
            def choices(self, actions, weights):
                return [weights.index(max(weights))]

        bars = [bar(1, stop=90), bar(2, high=105, low=99, close=104),
                bar(3, opening=108, high=111, low=105, close=110)]
        replay = Replay({row["time"]: [("AAA", row)] for row in bars})
        config = dict(research=True, min_price=1, min_dollar_volume=0,
                      max_spread_bps=0, event_buffer=0)
        frozen = freeze()
        frozen["heads"]["entry"][0][0] = 1.
        frozen["heads"]["exit"][1][0] = 1.
        rollout = hierarchy._Rollout(frozen["heads"], [], Greedy())
        ledger = replay.run(rollout, 10., execution=config, ledger=True)
        trade, = ledger["history"]
        self.assertEqual(trade["reason"], "policy exit")
        self.assertEqual(trade["exit"], 108)
        net = float(trade["pnl"] / trade["fixed_risk"])
        self.assertAlmostEqual(net, .8 - (.001 * (100 + 108) / 10))
        self.assertEqual(rollout.samples["entry"][0][-1], (2, net))
        self.assertAlmostEqual(rollout.samples["exit"][0][-1][1], net - .4)
        self.assertFalse(rollout.open)

    def test_training_separates_setups_and_checks_exact_seed_recovery(self):
        state = hierarchy.initialize("daily/3/seed")
        first, first_score = hierarchy.step(state, synthetic_market)
        self.assertEqual(first_score, synthetic_market(hierarchy.policy(first))[0])
        self.assertEqual(set(first), {"method", "heads", "regimes"})
        snapshot = json.dumps(first, allow_nan=False)
        self.assertEqual(first["regimes"], ["bull"])
        self.assertGreater(state["diagnostics"]["resolved_trades"], 0)
        self.assertGreater(state["diagnostics"]["exit_feedback"], 0)
        self.assertGreater(state["heads"]["entry"]["critic_updates"], 0)
        self.assertGreater(state["heads"]["exit"]["updates"], 0)
        restored = json.loads(json.dumps(state, allow_nan=False))
        for _ in range(len(hierarchy.ARMS)):
            model, score = hierarchy.step(state, synthetic_market)
            self.assertEqual((model, score), hierarchy.step(restored, synthetic_market))
            self.assertEqual(state, restored)
        self.assertEqual(snapshot, json.dumps(first))
        self.assertTrue(all(state["diagnostics"]["arm_trials"]))
        self.assertEqual(state["steps"], 1 + len(hierarchy.ARMS))
        self.assertTrue(0 < state["diagnostics"]["entropy"] <= 1)
        self.assertIn("gamma", state["diagnostics"]["hyperparameters"])
        policy = hierarchy.policy(model)
        self.assertGreater(policy(setup(ma_slope=1., relative_strength=1., bull_market=1.))[0], 0)
        self.assertEqual(policy(setup(ma_slope=-1., relative_strength=-1., bull_market=1.))[0], 0)

    def test_rank_coverage_requires_distinct_days_and_last_close_cannot_learn(self):
        def last_day(policy):
            if hasattr(policy, "on_day"):
                policy.on_day(0)
            for i in range(30):
                policy.enter(str(i), setup(bull_market=1.))
            return -5., [0.]

        state = hierarchy.initialize("seed")
        model, _ = hierarchy.step(state, last_day)
        self.assertEqual(model, freeze())
        self.assertEqual(state["heads"]["entry"]["updates"], 0)
        self.assertEqual(hierarchy._future(10., [1., 2., 3.], .5), [3.75, 5.5, 7.])

    def test_tuning_rewards_training_gains_and_recovers_after_plateaus(self):
        state = hierarchy.initialize("plateau")
        for reward in (1., 2., 1., 1., 1.):
            hierarchy.step(state, lambda _: reward)
        # Equal trials for each preset. The second arm had the only gain.
        self.assertEqual(state["diagnostics"]["arm_trials"], [1, 2, 1, 1])
        self.assertFalse(state["diagnostics"]["restarted"])
        hierarchy.step(state, lambda _: 1.)
        self.assertTrue(state["diagnostics"]["stagnant"])
        hierarchy.step(state, lambda _: 1.)
        diagnostics = state["diagnostics"]
        self.assertTrue(diagnostics["restarted"])
        self.assertEqual(diagnostics["entropy_bonus"], 2 * hierarchy.ARMS[diagnostics["tuning_arm"]][2])

    def test_invalid_data_and_interruption_do_not_commit_steps(self):
        state = hierarchy.initialize(11)
        hierarchy.step(state, synthetic_market)
        before = json.loads(json.dumps(state))

        def interrupted(policy):
            if not hasattr(policy, "on_day"):
                raise InterruptedError()
            policy.on_day(0)
            return -5., [0.]

        def invalid_series(policy):
            policy.on_day(0)
            return 0., [1., 1.]

        for callback, error in ((interrupted, InterruptedError), (invalid_series, ValueError),
                                (lambda _: (math.nan, []), ValueError)):
            with self.assertRaises(error):
                hierarchy.step(state, callback)
            self.assertEqual(state, before)
