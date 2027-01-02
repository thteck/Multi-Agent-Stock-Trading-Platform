"""Exercise real optimizer, replay and checkpoint interactions in temporary workspaces."""
import json
import math
import statistics
import tempfile
import time
import unittest
from contextlib import closing
from datetime import date, timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import learning as app
import learning_data as inputs
from backtest_dashboard import backtest_page
from dashboard import FIXTURE
from learning_dashboard import learning_page
from learning_experiment import metrics, reward, split, deflated_sharpe, window
from review_cases import _daily_bars, demo_bars
from strategy_review import backtest, portfolio_backtest, RULES
from tests.test_learning_replay import bar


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

    def prepare(self, *options):
        args = ["learning.py", "prepare", "--start", "2025-03-03", "--end", "2025-12-31",
                "--min-trades", "4", "--limit", "1", "--min-dollar-volume", "0", "--max-spread-bps", "0", *options]
        with patch("sys.argv", args), patch("builtins.print"), patch("learning_context._download_index", return_value={}):
            app.main()
        return app.status()

    def test_default_market_expands_cached_selection_and_replays_all_listings(self):
        listings = {"AAPL", "MSFT", "BRK-B"}
        with (patch.object(inputs, "universe", return_value=listings) as directory,
              patch.object(inputs, "download_daily_bars", return_value=_daily_bars(FIXTURE * 10)) as feed):
            selected = self.prepare("--symbols", "AAPL", "MSFT")
            self.assertEqual(selected["symbols"], 2)
            directory.assert_not_called()
            run = self.prepare()
            self.assertEqual(run["symbols"], len(listings))
            self.assertEqual({call.args[0] for call in feed.call_args_list}, listings)
            directory.assert_called_once_with()
            self.assertEqual(feed.call_count, len(listings))
        with closing(app.database()) as db:
            for test in (False, True):
                days, _ = app.load(db, run, test=test)
                self.assertEqual({s for day in days.values() for s, _ in day.get("combined", [])}, listings)
        app.control("start", background=False)
        app.final_test()
        result = app.status()
        self.assertEqual(result["current"]["method"], "RL")
        # Two repetitions of the pattern per stock in the reserved 20% of dates.
        for key in ("test_baseline", "test"):
            self.assertEqual(result[key]["fills"], 2 * len(listings))
        with (patch("market_scan.universe", return_value=listings),
              patch("backtest_dashboard.download_daily_bars", return_value=_daily_bars(FIXTURE * 10))):
            code, page = backtest_page(dict(scope=["market"], start=[result["test_start"]], end=[result["end"]]))
        self.assertEqual(code, 200)
        self.assertIn(f'Annualized Sharpe ratio</dt><dd>{result["test"]["sharpe"]:.2f}', page)
        self.assertIn(f'Ending equity</dt><dd>${result["test"]["curve"][-1]:,.2f}', page)
        self.assertIn(f'Trades filled</dt><dd>{result["test"]["fills"]}', page)
        cached = self.prepare("--market", "--offline")
        self.assertEqual(cached["baseline"], run["baseline"])

    def test_default_market_rejects_an_incomplete_offline_sample(self):
        with (patch.object(inputs, "universe", return_value={"ONE", "TWO", "THREE"}),
              patch.object(inputs, "download_daily_bars", return_value=_daily_bars(FIXTURE * 10))):
            sample = self.prepare("--market", "--sample", "2")
        self.assertEqual(sample["symbols"], 2)
        with patch("sys.stderr", new_callable=StringIO) as error, self.assertRaises(SystemExit):
            self.prepare("--offline")
        self.assertIn("Less than 80% market coverage", error.getvalue())
        self.assertEqual(app.status()["id"], sample["id"])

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
        self.assertFalse(app.status()["promoted"])
        self.assertIsNone(app.backtest_model())
        self.assertEqual(len(app.status()["test"]["curve"]), 40)
        with self.assertRaises(ValueError):
            app.final_test()
        with self.assertRaises(ValueError):
            app.control("train", background=False, limit=8)

    def test_only_a_final_test_win_replaces_the_backtesting_model(self):
        self.assertIsNone(app.backtest_model())
        self.register()
        app.control("train", background=False)
        self.assertIsNone(app.backtest_model())
        expected = self.checkpoint()["best_models"][-1]
        app.final_test()
        first = app.backtest_model()
        self.assertEqual(first["model"], expected)
        self.assertTrue(app.status()["promoted"])
        self.assertNotIn("model", app.status()["backtest_model"])
        self.assertIn("Backtesting default updated", learning_page())
        self.assertIn("Target 3R", backtest_page({})[1])

        self.register()
        self.assertEqual(app.backtest_model(), first)
        app.control("train", background=False)
        app.final_test()
        tie = app.status()
        self.assertGreater(tie["test"]["sharpe"], tie["test_baseline"]["sharpe"])
        self.assertEqual(tie["test"]["sharpe"], tie["test_incumbent"]["sharpe"])
        self.assertFalse(tie["promoted"])
        self.assertEqual(app.backtest_model(), first)
        self.assertIn("Prior default · Run 1", learning_page())

        # Re-score the incumbent on these prices. Its old test Sharpe is not comparable.
        days = sessions()
        for day in days.values():
            row = day["combined"][0][1]
            if row["high"] == 130:
                row["high"] = 125
        self.register(days)
        app.control("train", background=False)
        app.final_test()
        new = app.status()
        self.assertLess(new["test"]["sharpe"], first["sharpe"])
        self.assertGreater(new["test"]["sharpe"], new["test_incumbent"]["sharpe"])
        self.assertEqual(app.backtest_model()["run_id"], new["id"])
        self.assertIn("Target 2.5R", backtest_page({})[1])
        with patch.object(app, "version", return_value="different"):
            self.assertIsNone(app.backtest_model())

    def test_inconclusive_or_ineligible_final_tests_keep_the_default(self):
        candidate = dict(sharpe=1., closed=12, roi=.1, drawdown=.08)
        run = dict(test=candidate, test_baseline=dict(sharpe=.5), min_trades=10, max_drawdown=.15, mode="daily")
        for change in (dict(sharpe=None), dict(sharpe=.5), dict(closed=9), dict(roi=0), dict(drawdown=.16)):
            with self.subTest(change=change):
                self.assertFalse(app._promotion_decision(dict(run, test=dict(candidate, **change)), {}, None)[0])
        self.assertFalse(app._promotion_decision(dict(run, test_baseline=dict(sharpe=None)), {}, None)[0])
        self.assertFalse(app._promotion_decision(run, {}, dict(entry_rule="weekly"))[0])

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
