import json
from random import Random
import unittest

import learning_algorithms as alg
import learning_ppo as ppo


FIRST = (1., 0., 0., 1., 0., 0., .2, .8, .9, .2)
SECOND = (1., 1., 1., 0., 1., 0., .5, .4, .9, .2)


def toy_reward(action):
    # The first setup rewards a large position and distant target.
    # A trade on the second setup always loses.
    size, target = action(FIRST)
    return size * (target - 1.) - 2 * action(SECOND)[0]


class LearningAlgorithmsTests(unittest.TestCase):
    def test_alternates_methods_and_scores_frozen_actions(self):
        state = alg.initialize(7)
        for method, expected in (("RL", 5), ("Bayesian", 1)) * 4:
            replays = []

            def evaluate(action):
                replays.append(action)
                return toy_reward(action)

            model, reward = alg.step(state, evaluate)
            self.assertEqual(method, model["method"])
            self.assertEqual(expected, len(replays))
            self.assertEqual(reward, toy_reward(alg.policy(model)))
            self.assertEqual(reward, toy_reward(replays[-1]))
            for action in replays:
                for features in (FIRST, SECOND):
                    self.assertIn(action(features), alg.ACTIONS)

    def test_checkpoint_reproduces_optimizer_and_random_stream(self):
        state = alg.initialize(88)
        first, _ = alg.step(state, toy_reward)
        snapshot = json.loads(json.dumps(first))
        for _ in range(6):
            alg.step(state, toy_reward)
        restored = json.loads(json.dumps(state, allow_nan=False))
        for _ in range(7):
            self.assertEqual(alg.step(state, toy_reward), alg.step(restored, toy_reward))
        self.assertEqual(state, restored)
        self.assertEqual(first, snapshot)

    def test_rl_learns_context_and_bayesian_history_is_bounded(self):
        state = alg.initialize(2)
        for _ in range(101):
            model, reward = alg.step(state, toy_reward)
        self.assertEqual("RL", model["method"])
        action = alg.policy(model)
        self.assertEqual((1., 3.), action(FIRST))
        self.assertEqual(0., action(SECOND)[0])
        self.assertEqual(2., reward)
        self.assertEqual(alg.GP_WINDOW, len(state["observations"]))

    def test_gaussian_process_favors_the_better_observed_point(self):
        low, high = [0.] * 5, [1.] * 5
        ucb = alg._acquisition([(low, -1.), (high, 1.)])
        self.assertGreater(ucb(high), ucb(low))
        reversed_ucb = alg._acquisition([(low, 1.), (high, -1.)])
        self.assertGreater(reversed_ucb(low), reversed_ucb(high))

    def test_bayesian_filters_respect_feature_units_and_bounds(self):
        model = alg._bayesian([.5, .5, .5, 0., 1.])
        action = alg.policy(model)
        self.assertEqual((.5, 3.), action(FIRST))
        for distance, close in ((.14, .8), (.71, .8), (.2, .44)):
            self.assertEqual(0., action((*FIRST[:6], distance, close, *FIRST[8:]))[0])

    def test_both_optimizers_offer_the_same_five_targets_at_each_size(self):
        expected = {(0., 2.)}
        for size in (0., 1.):
            for index, target in enumerate((1., 1.5, 2., 2.5, 3.)):
                model = alg._bayesian([0., 1., 0., size, index / 4])
                action = alg.policy(model)(FIRST)
                self.assertEqual((.5 + .5 * size, target), action)
                expected.add(action)
        self.assertCountEqual(alg.ACTIONS, expected)

    def test_flat_and_invalid_rewards(self):
        state = alg.initialize(5)
        for _ in range(8):
            model, score = alg.step(state, lambda action: -5)
            self.assertEqual(-5, score)
            if model["method"] == "RL":
                self.assertEqual((1., 2.), alg.policy(model)(FIRST))
        with self.assertRaisesRegex(ValueError, "finite"):
            alg.step(state, lambda action: float("nan"))
        with self.assertRaisesRegex(ValueError, "Unknown"):
            alg.policy({"method": "unknown"})

    def test_interrupted_greedy_replay_does_not_commit_updates(self):
        state = alg.initialize(2)
        calls = 0

        def interrupt(action):
            nonlocal calls
            calls += 1
            if calls == 5:
                raise InterruptedError()
            return toy_reward(action)

        with self.assertRaises(InterruptedError):
            alg.step(state, interrupt)
        self.assertEqual(state, alg.initialize(2))


def delayed_reward(policy):
    on_day = getattr(policy, "on_day", lambda _: None)
    on_day(0)
    size, target = policy(FIRST)
    on_day(1)
    score = 2. if (size, target) == (.25, 3.) else -1.
    return score, [0., score]


class EnhancedLearningTests(unittest.TestCase):
    def test_training_learns_the_quarter_risk_action_and_freezes_the_actor(self):
        for method in ("RL", "PPO"):
            with self.subTest(method=method):
                state = alg.initialize(7, enhanced=True)
                first, _ = alg.step(state, delayed_reward, method=method)
                frozen = json.loads(json.dumps(first))
                for _ in range(9):
                    model, score = alg.step(state, delayed_reward, method=method)
                self.assertEqual(first, frozen)
                self.assertEqual(score, 2.)
                self.assertEqual(delayed_reward(alg.policy(model))[0], score)
                self.assertEqual(alg.policy(model)(FIRST), (.25, 3.))
                self.assertIn("25% of risk budget", alg.explain(model, FIRST))
                diagnostics = state["diagnostics"]
                self.assertEqual(diagnostics["decisions"], alg.EPISODES)
                self.assertTrue(0 < diagnostics["entropy"] < 1)
                if method == "PPO":
                    self.assertTrue(any(state["critic"][0]))
                    self.assertNotIn("critic", model)
                    self.assertEqual(state["critic_updates"], 10 * ppo.EPOCHS)
                    self.assertGreater(diagnostics["critic_loss"], 0)
                    self.assertTrue(0 <= diagnostics["clip_fraction"] <= 1)

    def test_ppo_discounting_uses_the_next_session_and_excludes_unfillable_orders(self):
        rollout = ppo._Rollout([[0.] * len(FIRST)], ((.5, 2.),), Random(4))
        for day in range(4):
            rollout.on_day(day)
            rollout(FIRST)
            if day == 1:
                rollout(SECOND)
        # The objective has one extra terminal reward beyond the daily increments.
        samples = ppo._advantages([0.] * len(FIRST), [(rollout, 18., [10., 2., 2., 3.])])
        self.assertEqual(len(samples), 4)
        self.assertAlmostEqual(samples[0][-1], 2. + ppo.GAMMA * (2. + ppo.GAMMA * 4.))
        self.assertAlmostEqual(samples[1][-1], 2. + ppo.GAMMA * 4.)
        self.assertEqual(samples[1][-1], samples[2][-1])
        self.assertEqual(samples[3][-1], 4.)
        with self.assertRaisesRegex(ValueError, "one daily reward"):
            ppo._advantages([0.] * len(FIRST), [(rollout, 18., [18.])])

    def test_ppo_clips_only_improvements_past_the_boundary(self):
        self.assertTrue(ppo._clipped(1.3, 1))
        self.assertTrue(ppo._clipped(.7, -1))
        self.assertFalse(ppo._clipped(.7, 1))
        self.assertFalse(ppo._clipped(1.3, -1))
        self.assertFalse(ppo._clipped(.9, -1))
        self.assertFalse(ppo._clipped(1.1, 1))

    def test_entropy_bonus_pushes_a_peaked_distribution_toward_exploration(self):
        gradient = [[0.], [0.]]
        ppo._actor_gradient(gradient, [1.], [.95, .05], 0, 0., .05)
        self.assertLess(gradient[0][0], 0)
        self.assertAlmostEqual(gradient[0][0], -gradient[1][0])

    def test_adaptation_uses_only_greedy_training_rewards_and_resumes_exactly(self):
        def flat(policy):
            policy(FIRST)
            return -5.

        for method in ("RL", "PPO", "Bayesian"):
            with self.subTest(method=method):
                state = alg.initialize(3, enhanced=True)
                for _ in range(ppo.PATIENCE + 1):
                    alg.step(state, flat, method)
                prior = state["diagnostics"].copy()
                self.assertEqual(prior["stale_steps"], ppo.PATIENCE)
                self.assertTrue(prior["stagnant"])
                restored = json.loads(json.dumps(state, allow_nan=False))
                self.assertEqual(alg.step(state, flat, method), alg.step(restored, flat, method))
                self.assertEqual(state, restored)
                if method != "Bayesian":
                    diagnostics = state["diagnostics"]
                    self.assertTrue(diagnostics["restarted"])
                    self.assertGreater(diagnostics["learning_rate"], prior["learning_rate"])
                    self.assertGreater(diagnostics["entropy_bonus"], prior["entropy_bonus"])
                with self.assertRaisesRegex(ValueError, "one optimizer"):
                    alg.step(state, flat, "PPO" if method != "PPO" else "RL")

    def test_invalid_paths_and_interruption_leave_checkpoint_intact(self):
        state = alg.initialize(8, enhanced=True)
        alg.step(state, delayed_reward, "PPO")
        original = json.loads(json.dumps(state))

        def interrupt(policy):
            if hasattr(policy, "on_day"):
                return delayed_reward(policy)
            raise InterruptedError()

        with self.assertRaises(InterruptedError):
            alg.step(state, interrupt, "PPO")
        with self.assertRaisesRegex(ValueError, "finite"):
            alg.step(state, lambda _: (1., [float("nan")]), "PPO")
        self.assertEqual(state, original)

    def test_ensemble_skips_ties_and_uses_the_lower_positive_median(self):
        high = dict(method="Fixed", risk=1., target_r=3.)
        low = dict(method="Fixed", risk=.25, target_r=1.5)
        selective = alg._bayesian([0., .5, .8, .5, .5], expanded=True)
        self.assertEqual(alg.policy(selective)(FIRST), (.5, 2.))
        self.assertEqual(alg.policy(selective)(SECOND), (0., 2.))
        pair = alg.ensemble([high, selective])
        self.assertEqual(alg.policy(pair)(SECOND), (0., 2.))
        group = alg.ensemble([low, high, selective])
        low["risk"] = 1.
        self.assertEqual(alg.policy(group)(FIRST), (.5, 2.))
        self.assertEqual(alg.policy(group)(SECOND), (.25, 1.5))
        self.assertIn("Bayesian skip", alg.explain(group, SECOND))
        self.assertIn("minimum 72.0%", alg.explain(selective, SECOND))
        self.assertIn("3R", alg.explain(high, FIRST))
        with self.assertRaisesRegex(ValueError, "two members"):
            alg.ensemble([high])

    def test_enhanced_grid_and_explanation_match_policy(self):
        actions = {(0., 2.)}
        for risk in (0., .5, 1.):
            for target in (0., .25, .5, .75, 1.):
                model = alg._bayesian([0., 1., 0., risk, target], expanded=True)
                actions.add(alg.policy(model)(FIRST))
        self.assertCountEqual(actions, alg.EXPANDED_ACTIONS)
        weights = alg.initialize(7)["weights"]
        weights[1][alg.CLOSE] = 1.
        model = dict(method="RL", weights=weights)
        self.assertEqual(alg.policy(model)(FIRST), (0., 2.))
        self.assertIn("close location +0.800", alg.explain(model, FIRST))
