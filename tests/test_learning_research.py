"""Research replay and dashboard lifecycle checks on isolated, synthetic history."""
import json
import tempfile
import time
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import learning
import learning_dashboard as dashboard
from learning_experiment import Experiment, RESEARCH_METHODS, action_for, metrics, window
from learning_replay import Replay
from tests.test_learning import sessions
from tests.test_learning_replay import bar, prepare


EXECUTION = dict(research=True, min_price=5, min_dollar_volume=1_000_000, max_spread_bps=100,
                 event_buffer=1, max_positions=5, max_open_risk=.03, slippage_bps=0)


def settings(**changes):
    options = dict(EXECUTION, enhanced=True, updates=3, validate_every=2, folds_count=2,
                   mode="combined", cost_bps=5, min_trades=4, max_drawdown=.15, seed=42, seeds=[42],
                   target=.52, benchmark=False, delay=0, limit=None)
    return dict(options, **changes)


class ResearchReplayTests(unittest.TestCase):
    def test_decisions_apply_on_next_session_with_original_position_size_and_risk(self):
        for action, price, reason in (("close", 109, "policy exit"), ("breakeven", 100, "stop"),
                                      ("trail", 105, "stop"), ("hold", 90, "stop")):
            with self.subTest(action=action):
                replay = Replay(prepare({"AAA": [bar(1, stop=90), bar(2, 100, 116, 95, 115),
                                                bar(3, 109, 111, 89, 110)]}).days)
                policy = lambda _: (.25, 2.)
                policy.exit = lambda symbol, values: action
                run = replay.run(policy, 0, execution=EXECUTION)
                ledger = replay.run(policy, 0, ledger=True, execution=EXECUTION)
                trade, = ledger["history"]
                self.assertEqual((trade["exit"], trade["reason"], trade["qty"], trade["stop"]),
                                 (price, reason, 25, 90))
                self.assertEqual(trade["exit_time"], "2025-04-03")
                self.assertEqual(run["curve"], [100000, 100375, 100000 + (price-100)*25])
                self.assertEqual(ledger["equity"], run["curve"][-1])
                self.assertEqual(trade["realised_r"], Decimal(price-100) / 10)
                self.assertEqual(run["net_r"][-1], (price-100) / 10)

    def test_screening_and_priority_precede_risk_reservation(self):
        setups = {"A": {}, "B": {"confirmed_frame": "daily"}, "C": {"spread_bps": 101},
                  "D": {"avg_dollar_volume": 999}, "E": {"earnings_days": 1}, "F": {"event_days": 0}}
        graph = Replay(prepare({s: [dict(bar(1, stop=90), **values), bar(2, high=122)]
                                for s, values in setups.items()}).days)
        policy = lambda _: (.25, 2.)
        policy.rank = lambda x: 1 - x[1]
        config = dict(EXECUTION, max_positions=1)
        ledger = graph.run(policy, 0, execution=config, ledger=True)
        self.assertEqual(ledger["history"][0]["symbol"], "B")
        self.assertEqual((ledger["risk_skips"], ledger["screen_skips"]), (1, 4))
        self.assertEqual(graph.run(policy, 0, execution=dict(config, min_price=101))["screen_skips"], 6)

    def test_reference_never_uses_future_outcomes_and_stays_frozen_in_validation(self):
        graph = Replay(prepare({"A": [bar(1, stop=90), bar(2, high=121), bar(3, stop=90), bar(4, low=89),
                                      bar(5, stop=90), bar(6, low=89)]}).days)
        train, valid = graph.period(0, 2), graph.period(2, 6)
        table = train.fit_reference(EXECUTION, 0)
        model = dict(method="Fixed", risk=.25, target_r=2., reference=table, execution=EXECUTION)
        inputs = []
        for period in (train, valid):
            period.run(action_for(model), 0, observe=lambda d, s, x, *args: inputs.append(x[-2:]))
        self.assertEqual(inputs, [(0., 0.), (2/21, 1/21), (2/21, 1/21)])
        self.assertIsNone(valid._estimates)

    def test_net_costs_and_benchmark_use_only_matched_dates(self):
        rows = [bar(1, stop=90), bar(2, low=89), bar(3, stop=90), bar(4, low=89)]
        days = {row["time"]: dict(combined=[("ONE", row)], _benchmark_return=b)
                for row, b in zip(rows, (None, .01, None, .02))}
        run = window(days, "combined").run(None, 10, execution=EXECUTION)
        scores = metrics([run], "DR1")
        self.assertEqual(scores["benchmark_days"], 2)
        self.assertAlmostEqual(scores["excess_return"], scores["roi"] + 1 - 1.01*1.02)
        self.assertAlmostEqual(scores["net_r_per_trade"], -1.019)
        self.assertEqual((scores["recovery_days"], scores["max_loss_streak"]), (3, 2))
        self.assertLess(scores["sortino"], 0.)


class ResearchLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(learning, "ROOT", self.root))
        self.enterContext(patch.object(dashboard, "_failure", None))

    def test_partial_batches_and_exact_resume_all_methods(self):
        run = learning.register(sessions(), ["ONE"], {}, "Test", settings())
        self.assertEqual(run["limit"], 10)
        self.assertEqual(run["coverage"]["close"]["total"], 80)
        self.assertEqual(run["preflight"]["periods"][0][1], sorted(sessions())[119])
        learning.control("train", background=False, limit=4)
        learning.control("train", background=False, limit=10)
        first = learning.status()
        self.assertNotIn("test", first)
        self.assertEqual(first["training_steps"], 12)
        self.assertEqual([trial["method"] for trial in first["history"]], list(RESEARCH_METHODS)*2)
        self.assertEqual([trial["updates"] for trial in first["history"]], [2]*5 + [3]*5)
        self.assertEqual([trial["training_steps"] for trial in first["history"]], [2]*4 + [0] + [1]*4 + [0])
        with closing(learning.database()) as db:
            development, checkpoint = learning.load(db, first)
            experiment = Experiment(development, first)
            for cycle, text in db.execute("SELECT cycle, models FROM trials WHERE run=1"):
                trial = first["history"][cycle-1]
                actors = [action_for(m) for m in json.loads(text)]
                validation = [valid.run(actor, first["cost_bps"])
                              for (_, valid), actor in zip(experiment.folds["combined"], actors, strict=True)]
                self.assertEqual(metrics(validation, trial["method"])["sharpe"], trial["sharpe"])
                self.assertEqual(trial["closed"], trial["analysis"]["totals"]["closed"])
                if trial["method"] in ("Hierarchical", "Ensemble"):
                    self.assertTrue(all(callable(p.exit) and callable(p.rank) for p in actors))
        self.assertIn("Hierarchical", dashboard.learning_page())
        days = sessions()
        for day in sorted(days)[160:]:
            days[day] = {}
        learning.register(days, ["ONE"], {}, "Test", settings())
        learning.control("train", background=False)
        second = learning.status()
        self.assertEqual(first["history"], second["history"])
        with closing(learning.database()) as db:
            self.assertEqual(checkpoint, learning.load(db, second)[1])

    def test_browser_preparation_uses_defaults_cache_and_preserves_archived_rows(self):
        old = learning.register(sessions(), ["ONE"], {}, "US listings", settings(limit=1))
        with closing(learning.database()) as db, learning.edit(db) as state:
            state["version"] = "old"
        dates = old["start"], old["end"]
        (self.root / f"prices-{dates[0]}-{dates[1]}.sqlite3").touch()
        with (patch.object(learning, "public_history") as prices,
              patch.object(learning, "prepare_context", return_value=(None, None)),
              patch.object(learning, "compile_days", return_value=(sessions(), ["ONE"], {})),
              patch.object(learning, "control") as start):
            learning.prepare_and_start(old["id"], cached_dates=dashboard._cached_dates(old))
            self.assertTrue(prices.call_args.args[-1])
            start.assert_called_once_with("start", expected_run=2)
            with self.assertRaisesRegex(ValueError, "changed"):
                learning.prepare_and_start(old["id"])
        current = learning.status()
        self.assertEqual((current["updates"], current["validate_every"], current["limit"]), (100, 5, 300))
        with closing(learning.database()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 2)

    def test_stale_or_duplicate_final_test_cannot_open_new_checkpoint(self):
        run = learning.register(sessions(), ["ONE"], {}, "Test", settings(limit=1))
        learning.control("start", background=False, expected_run=run["id"])
        current = learning.status()
        self.assertIn("test", dashboard._actions(current))
        with patch.object(learning, "load", side_effect=AssertionError("Unexpected access")):
            with self.assertRaisesRegex(ValueError, "changed"):
                learning.final_test(expected_run=2, expected_cycle=1)
            with self.assertRaisesRegex(ValueError, "changed"):
                learning.final_test(expected_run=1, expected_cycle=0)
        learning.final_test(expected_run=1, expected_cycle=1)
        self.assertEqual(dashboard._actions(learning.status()), "start")
        with self.assertRaisesRegex(ValueError, "untested"):
            learning.final_test(expected_run=1, expected_cycle=1)

    def test_browser_controls_run_end_to_end_on_a_disposable_archive(self):
        learning.register(sessions(), ["ONE"], {}, "Test", settings(limit=2, delay=30, validate_every=1))

        def press(action, cycles):
            self.assertEqual(dashboard.request_control(dashboard._TOKEN, action, "1", str(cycles)), {"ok": True})

        def wait_until(condition):
            end = time.monotonic() + 20
            while time.monotonic() < end:
                snapshot = dashboard._snapshot()
                self.assertFalse(snapshot.get("failure"), snapshot.get("failure"))
                if condition(snapshot):
                    return snapshot
                time.sleep(.05)
            self.fail(f"Worker still {snapshot['state']} after {snapshot['cycles']} cycles")

        press("start", 0)
        wait_until(lambda r: r["cycles"] == 1)
        press("pause", 1)
        paused = wait_until(lambda r: dashboard._state(r) == "paused")
        self.assertNotIn("test", paused)
        press("resume", 1)
        completed = wait_until(lambda r: dashboard._state(r) == "completed")
        self.assertIn("test", dashboard._actions(completed))
        press("test", 2)
        final = wait_until(lambda r: "test" in r and not r.get("busy"))
        self.assertEqual(dashboard._actions(final), "start")
        self.assertIn("error", dashboard.request_control(dashboard._TOKEN, "test", "1", "2"))
