"""Offline, one-decision reinforcement learning for completed daily DR1 setups.

Each episode chooses between submitting the bracket and skipping for zero R.
The caller supplies terminal, after-cost take rewards from historical simulation.
Confirmation-time state and the minimum support are fixed before evaluation.
"""
from dataclasses import dataclass
from math import fsum, isfinite


POLICY_VERSION = "dr1-bandit-v1"
MIN_EPISODES = 12
STATES = tuple((entry, day) for entry in ("breakout", "pullback") for day in (2, 3))


def _state(signal):
    state = (signal.get("entry_type"), signal.get("confirmation_bar"))
    if state not in STATES or type(state[1]) is not int:
        raise ValueError("Expected a breakout or pullback confirmed on session 2 or 3")
    return state


@dataclass(frozen=True)
class ActionValue:
    episodes: int
    take_r: float


@dataclass(frozen=True)
class SignalPolicy:
    values: tuple[ActionValue, ...]

    @classmethod
    def fit(cls, episodes):
        """Fit Monte Carlo take values from (confirmation evidence, net R) pairs."""
        returns = {state: [] for state in STATES}
        for signal, net_r in episodes:
            reward = float(net_r)
            if not isfinite(reward):
                raise ValueError("Training rewards must be finite")
            returns[_state(signal)].append(reward)
        values = tuple(ActionValue(len(r), fsum(r) / len(r) if r else 0.0)
                       for r in returns.values())
        return cls(values)

    def estimate(self, signal):
        return self.values[STATES.index(_state(signal))]

    def accepts(self, signal):
        value = self.estimate(signal)
        return value.episodes >= MIN_EPISODES and value.take_r > 0

    def to_dict(self):
        cells = {f"{kind}-{day}": {"episodes": value.episodes, "take_r": value.take_r}
                 for (kind, day), value in zip(STATES, self.values, strict=True)}
        return {"version": POLICY_VERSION, "min_episodes": MIN_EPISODES, "cells": cells}

    @classmethod
    def from_dict(cls, data):
        """Reject incompatible features, thresholds or nonfinite action values."""
        if (not isinstance(data, dict) or set(data) != {"version", "min_episodes", "cells"}
                or data["version"] != POLICY_VERSION or type(data["min_episodes"]) is not int
                or data["min_episodes"] != MIN_EPISODES):
            raise ValueError("Incompatible signal policy")
        keys = [f"{kind}-{day}" for kind, day in STATES]
        cells = data["cells"]
        if not isinstance(cells, dict) or set(cells) != set(keys):
            raise ValueError("Invalid signal policy states")
        values = []
        for key in keys:
            cell = cells[key]
            if not isinstance(cell, dict) or set(cell) != {"episodes", "take_r"}:
                raise ValueError("Invalid signal policy cell")
            count, q = cell["episodes"], cell["take_r"]
            if (type(count) is not int or count < 0 or type(q) not in (float, int)
                    or not isfinite(q) or (count == 0 and q != 0)):
                raise ValueError("Invalid signal policy action value")
            values.append(ActionValue(count, q))
        return cls(tuple(values))
