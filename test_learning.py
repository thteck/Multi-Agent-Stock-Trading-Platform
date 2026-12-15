"""Exercise real optimizer, replay and checkpoint interactions in temporary workspaces."""
import json
import math
import statistics
import tempfile
import time
import unittest
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import learning as app
import learning_data as inputs
from learning_dashboard import learning_page
from learning_experiment import metrics, reward, split, deflated_sharpe, window
from review_cases import demo_bars
from strategy_review import backtest, portfolio_backtest, RULES
from test_learning_replay import bar


def sessions():
    days = {}
    for i in range(200):
        stamp = (date(2021, 1, 1) + timedelta(days=i)).isoformat()
        if i % 2 == 0:
            row = bar(1, stop=90)
        elif i % 6 == 1:
            row = bar(2, low=89)
        else:
            row = bar(2, high=130)
        days[stamp] = {"combined": [("ONE", dict(row, time=stamp))]}
    return days


class TrainingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(app, "ROOT", self.root))

    def register(self, days=None, limit=4, delay=0):
        return app.register(days or sessions(), ["ONE"], {}, "Fixture",
                            dict(cost_bps=5, mode="combined", max_drawdown=.15, target=.52,
                                 min_trades=4, limit=limit, delay=delay, seed=42, benchmark=False))

    def checkpoint(self):
        with closing(app.database()) as db:
            return json.loads(db.execute("SELECT checkpoint FROM runs ORDER BY id DESC LIMIT 1").fetchone()[0])

    def test_resume_is_identical_to_uninterrupted_training_and_keeps_prior_runs(self):
        self.assertEqual(app.status()["state"], "empty")
        self.register(limit=2)
        app.control("start", background=False)
        self.assertEqual(app.status()["cycles"], 2)
        app.control("train", background=False, limit=4)
        first = app.status()
        checkpoint = self.checkpoint()
        self.assertEqual(first["state"], "completed")
        self.assertEqual([r["method"] for r in first["history"]], ["RL", "Bayesian"] * 2)
        self.assertIn("Validation equity", learning_page())
        self.register()
        app.control("train", background=False)
        self.assertEqual(app.status()["history"], first["history"])
        self.assertEqual(self.checkpoint(), checkpoint)
        with closing(app.database()) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM trials").fetchone()[0], 8)

    def test_holdout_isolated_and_once_open_freezes_training(self):
        self.register()
        app.control("train", background=False)
        first = app.status()
        days = sessions()
        for day in sorted(days)[160:]:
            if not days[day]["combined"][0][1].get("confirmed_entry"):
                days[day]["combined"][0][1].update(low=89, high=100)
        self.register(days)
        app.control("train", background=False)
        self.assertEqual(app.status()["history"], first["history"])
        self.assertNotIn("test", app.status())
        self.assertIsNotNone(self.checkpoint()["best_models"])
        app.final_test()
        self.assertLess(app.status()["test"]["roi"], 0)
        self.assertEqual(len(app.status()["test"]["curve"]), 40)
        with self.assertRaises(ValueError):
            app.final_test()
        with self.assertRaises(ValueError):
            app.control("train", background=False, limit=8)

    def test_search_rotates_rules_and_keeps_going_after_target(self):
        days = sessions()
        for rows in days.values():
            rows.update({k: rows["combined"] for k in app.ENTRY_RULES})
        app.register(days, ["ONE"], {}, "Fixture",
                     dict(cost_bps=5, mode="search", max_drawdown=.15, target=.52,
                          min_trades=4, limit=8, delay=0, seed=42, benchmark=True))
        app.control("train", background=False)
        run = app.status()
        self.assertEqual(run["cycles"], 8)
        self.assertGreater(run["best"]["sharpe"], .52)
        self.assertEqual(len(run["comparisons"]), 40)
        self.assertEqual(run["comparisons"][0]["target_r"], 3)
        self.assertEqual([r["entry_rule"] for r in run["history"]], [k for k in app.ENTRY_RULES for _ in range(2)])
        self.assertIn("3R", learning_page())

    def test_pausing_stopping_and_recovering_from_a_crash(self):
        self.register(limit=0, delay=1)
        with closing(app.worker_lock()):
            with self.assertRaises(ValueError):
                app.control("start")
        app.control("start")
        try:
            deadline = time.monotonic() + 10
            while not app.status()["cycles"] and time.monotonic() < deadline:
                time.sleep(.05)
            self.assertGreater(app.status()["cycles"], 0)
            self.assertEqual(app.status()["state"], "running")
        finally:
            app.control("pause")
            for _ in range(100):
                try:
                    app.worker_lock().close()
                    break
                except ValueError:
                    time.sleep(.03)
        self.assertEqual(app.status()["state"], "paused")
        app.control("stop")
        with closing(app.database()) as db, app.edit(db) as run:
            run["state"] = "running"
        self.assertEqual(app.status()["state"], "stopped")
        before = app.status()["cycles"]
        app.control("resume", limit=before+1, background=False)
        self.assertEqual(app.status()["cycles"], before+1)

    def test_exceptions_cannot_partially_commit_optimizer_state(self):
        self.register()
        initial = self.checkpoint()
        with patch.object(app.Experiment, "cycle", side_effect=RuntimeError("failed")):
            with self.assertRaises(RuntimeError):
                app.control("train", background=False)
        self.assertEqual(self.checkpoint(), initial)
        self.assertEqual(app.status()["state"], "error")
        self.assertEqual(app.status()["cycles"], 0)
        with self.assertRaises(ValueError):
            app.final_test()
        with patch.object(app, "version", return_value="changed"), self.assertRaises(ValueError):
            app.control("resume", background=False)

    def test_input_cache_offline_and_csv(self):
        start, end = date(2020, 1, 1), date(2021, 1, 1)
        path = self.root / "ABC.csv"
        path.write_text("date,open,high,low,close\n2020-01-02,1,2,1,2\n")
        rows = list(inputs.local_history(path, start, end))
        with patch.object(inputs, "download_daily_bars", return_value=rows[0][1]) as feed:
            first = list(inputs.public_history(start, end, ["ABC"], root=self.root))
            self.assertEqual(first, list(inputs.public_history(start, end, ["ABC"], root=self.root, offline=True)))
            feed.assert_called_once()
            with patch.object(inputs, "universe", side_effect=AssertionError):
                with self.assertRaises(ValueError):
                    list(inputs.public_history(start, end, root=self.root, offline=True))
        self.assertEqual(first[0][1][0][1:5], [1, 2, 1, 2])
        self.assertEqual(inputs.sample(["A","B","C"], 2), inputs.sample(["C","B","A"], 2))

    def test_shared_signal_cache_preserves_each_entry_rule_and_cash_days(self):
        start, end = date(2025, 3, 3), date(2025, 6, 1)
        data = [("AAA", demo_bars()), ("BBB", demo_bars()), ("EMPTY", [])]
        days, included, excluded = inputs.compile_days(data, start, end, "search", self.root, workers=1)
        self.assertEqual(included, ["AAA", "BBB"])
        self.assertIn("EMPTY", excluded)
        with patch.object(inputs.ProcessPoolExecutor, "submit", side_effect=AssertionError):
            again = inputs.compile_days(data, start, end, "search", self.root, workers=1)
        self.assertEqual(again, (days, included, excluded))
        for mode in app.ENTRY_RULES:
            original = backtest(demo_bars(), start, end, mode, selection=RULES, include_sessions=True)
            result = portfolio_backtest(dict.fromkeys(included, original))
            replay = window(days, mode)
            self.assertEqual(list(zip(replay.dates, replay.run(cost_bps=0)["curve"])),
                             [(d, float(amount)) for d, amount in result["equity_curve"]])

    def test_impossible_rules_stay_in_grid_but_do_not_consume_updates(self):
        data = sessions()
        app.register(data, ["ONE"], {}, "Fixture",
                     dict(cost_bps=5, mode="search", max_drawdown=.15, target=.52,
                          min_trades=4, limit=2, delay=0, seed=42, benchmark=False))
        app.control("train", background=False)
        run = app.status()
        self.assertEqual(run["trainable"], ["combined"])
        self.assertEqual(len(run["comparisons"]), 40)
        self.assertEqual([item["entry_rule"] for item in run["history"]], ["combined"] * 2)
        self.assertIn("Fixed comparison only", learning_page())

    def test_walk_forward_and_sharpe_conventions(self):
        dev, test, cuts = split(sessions())
        self.assertEqual(cuts, [120, 140, 160])
        self.assertLess(max(dev), min(test))
        with self.assertRaises(ValueError):
            split(test)
        run = dict(curve=[100000., 110000., 99000.], fills=2, closed=2)
        pair = metrics([run, run], "RL")
        self.assertAlmostEqual(pair["roi"], -.0199)
        self.assertAlmostEqual(pair["drawdown"], .109)
        returns = [0., .1, -.1] * 2
        expected = statistics.mean(returns) / statistics.stdev(returns) * math.sqrt(252)
        self.assertAlmostEqual(pair["sharpe"], expected)
        settings = dict(min_trades=4, max_drawdown=.1)
        self.assertAlmostEqual(reward(pair, settings), expected - .09)
        self.assertEqual(reward(dict(pair, closed=3), settings), -5)
        self.assertIsNone(metrics([dict(run, curve=[100000.] * 3)], "RL")["sharpe"])
        moments = {}
        self.assertIsNone(deflated_sharpe(moments, pair, pair))
        diagnostic = deflated_sharpe(moments, pair, dict(pair, sharpe=1))
        self.assertTrue(0 < diagnostic < .5)
