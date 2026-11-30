import json
import unittest
from decimal import Decimal

from signal_policy import MIN_EPISODES, SignalPolicy


FAST = {"entry_type": "pullback", "confirmation_bar": 2}
SLOW = dict(FAST, confirmation_bar=3)
BREAKOUT = dict(FAST, entry_type="breakout")


class SignalPolicyTests(unittest.TestCase):
    def test_takes_supported_positive_net_returns_only(self):
        episodes = ([(FAST, 2), (FAST, -1)] * MIN_EPISODES
                    + [(SLOW, -1)] * MIN_EPISODES
                    + [(BREAKOUT, 2)] * (MIN_EPISODES - 1))
        policy = SignalPolicy.fit(episodes)
        self.assertEqual(policy.estimate(FAST).take_r, .5)
        self.assertTrue(policy.accepts(FAST))
        self.assertFalse(policy.accepts(SLOW))
        self.assertFalse(policy.accepts(BREAKOUT))
        self.assertFalse(policy.accepts(dict(BREAKOUT, confirmation_bar=3)))
        self.assertEqual(policy, SignalPolicy.from_dict(json.loads(json.dumps(policy.to_dict()))))

    def test_skip_has_zero_value_and_future_fields_are_irrelevant(self):
        signal = dict(FAST, exit_time="future", reason="target", ticker="other", realised_r=999)
        # Even if favorable annotations are present, only order type and timing select a state.
        policy = SignalPolicy.fit([(signal, Decimal("2")), (FAST, -1), (FAST, -1)] * MIN_EPISODES)
        self.assertEqual(policy.estimate(signal), policy.estimate(FAST))
        self.assertEqual(policy.estimate(signal).take_r, 0)
        self.assertFalse(policy.accepts(signal))

    def test_invalid_inputs_cannot_enable_a_state(self):
        policy = SignalPolicy.fit([])
        with self.assertRaises(ValueError):
            policy.accepts({"entry_type": "breakout"})
        with self.assertRaises(ValueError):
            SignalPolicy.fit([(FAST, float("inf"))])
        for replacement in ({"episodes": -1, "take_r": 1}, {"episodes": True, "take_r": 1},
                            {"episodes": 0, "take_r": 2}, {"episodes": 12, "take_r": float("nan")}):
            data = policy.to_dict()
            data["cells"]["pullback-2"] = replacement
            with self.subTest(replacement=replacement), self.assertRaises(ValueError):
                SignalPolicy.from_dict(data)
        for key, value in (("version", "other"), ("cells", {}), ("min_episodes", 1)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                SignalPolicy.from_dict(dict(policy.to_dict(), **{key: value}))
