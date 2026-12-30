import json
import unittest

import learning_algorithms as alg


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
