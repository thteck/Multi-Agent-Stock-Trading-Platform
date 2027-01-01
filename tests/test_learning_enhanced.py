"""Offline integration tests. No persistent archive, market data feed or broker."""
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import learning
import learning_restore
import learning_sync
from learning_dashboard import learning_page
from learning_experiment import METHODS, action_for, metrics, returns, split, window
from learning_objective import eligibility, regime_performance, shaped_reward
from learning_replay import FEATURES, Replay
from tests.test_learning import sessions
from tests.test_learning_replay import bar, prepare
from tests.test_learning_sync import MemoryCloud, SOURCE


EXECUTION = dict(max_positions=5, max_open_risk=.03, slippage_bps=2)


class PortfolioTests(unittest.TestCase):
    def test_slots_and_pending_risk_are_reserved_before_sampling(self):
        stocks = {s: [bar(1, stop=90), bar(2), bar(3, high=125)] for s in "DCBA"}
        graph = Replay(prepare(stocks).days)
        for risk, slots in ((.02, 5), (.05, 2)):
            seen = []

            def take(x):
                seen.append(dict(zip(FEATURES, x, strict=True)))
                return 1, 2

            config = dict(EXECUTION, max_open_risk=risk, max_positions=slots)
            run = graph.run(take, execution=config)
            self.assertEqual(len(seen), 2)
            self.assertAlmostEqual(seen[1]["pending_risk"], .01 / risk)
            self.assertAlmostEqual(seen[1]["risk_available"], 1 - .01 / risk)
            self.assertEqual((run["max_held"], run["risk_skips"], run["closed"]), (2, 2, 2))
            ledger = graph.run(take, execution=config, ledger=True)
            self.assertEqual([p["symbol"] for p in ledger["history"]], ["A", "B"])
            self.assertEqual([float(e) for _, e in ledger["equity_curve"]], run["curve"])

    def test_gap_loss_consumes_slippage_and_can_exceed_planned_risk(self):
        replay = Replay(prepare({"A": [bar(1, stop=90), bar(2),
                                       bar(3, opening=80, low=79, close=85)]}).days)
        config = dict(EXECUTION, slippage_bps=5)
        model = dict(method="Fixed", risk=.5, target_r=2, execution=config)
        ledger = replay.run(action_for(model), 5, ledger=True)
        trade, = ledger["history"]
        self.assertEqual((trade["exit"], trade["reason"], trade["realised_r"]), (80, "gap stop", -2))
        self.assertEqual(trade["fees"], Decimal("9.00"))
        self.assertEqual(ledger["equity"], 98991)
        self.assertEqual(replay.run(action_for(model), 5)["curve"][-1], 98991)
        self.assertEqual(replay.run(cost_bps=0)["curve"][-1], 99000)

    def test_features_include_existing_positions_sector_correlation_and_losses(self):
        trail = {str(i): i * .01 for i in range(8)}
        first = dict(bar(1, stop=90), recent_returns=trail, sector="energy")
        second = dict(bar(2, stop=90), recent_returns=trail, sector="energy")
        graph = Replay(prepare({"A": [first, bar(2), bar(3, low=89)],
                                "B": [second, bar(3, low=89)], "C": [bar(3, stop=90)]}).days)
        seen = []

        def take(x):
            seen.append(dict(zip(FEATURES, x, strict=True)))
            return .5, 2

        graph.run(take, execution=EXECUTION)
        self.assertAlmostEqual(seen[1]["open_positions"], .2)
        self.assertAlmostEqual(seen[1]["portfolio_correlation"], 1.)
        self.assertEqual(seen[1]["sector_concentration"], 1.)
        self.assertEqual(seen[2]["sector_known"], 0.)
        self.assertAlmostEqual(seen[2]["loss_streak"], .4)

    def test_reward_charges_risk_before_limit_and_avoids_turnover(self):
        run = dict(curve=[100000, 97000, 98000, 104000], closed=10, fills=10,
                   turnover=[0.] * 4, open_risk=[0.] * 4)
        config = dict(min_trades=10, max_drawdown=.15)
        result = metrics([run], "training")

        def score(**changes):
            value, daily = shaped_reward(result, dict(run, **changes), config, list(returns(run["curve"])))
            self.assertEqual(len(daily), 4)
            return value

        self.assertLess(score(), result["sharpe"])
        self.assertLess(score(open_risk=[.8]*4), score())
        self.assertLess(score(turnover=[1.]*4), score())

    def test_validation_uses_prior_close_and_requires_latest_profit(self):
        run = dict(curve=[100000, 110000, 99000], regimes=["bull", "bear", "sideways"])
        by_regime = regime_performance([run], returns)
        self.assertAlmostEqual(by_regime["bull"]["roi"], .1)
        self.assertAlmostEqual(by_regime["bear"]["roi"], -.1)
        good = dict(closed=12, drawdown=.1, roi=.05)
        pooled = dict(good, sharpe=1., folds=[{}, {}])
        eligibility([good, dict(good, drawdown=.16)], [good, dict(good, roi=-.01)],
                    pooled, dict(min_trades=10, max_drawdown=.15, enhanced=True))
        self.assertFalse(pooled["eligible"])
        self.assertEqual(pooled["rejections"], ["Training drawdown", "Latest validation return"])
        self.assertEqual(pooled["folds"][1]["rejections"], ["Training drawdown"])


class EnhancedSearchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(learning, "ROOT", self.root))

    def register(self, days=None, limit=8):
        config = dict(EXECUTION, enhanced=True, folds_count=4, seeds=[42, 100], seed=42,
                      mode="combined", min_trades=4, cost_bps=5., max_drawdown=.15,
                      target=.52, benchmark=False, delay=0., limit=limit)
        return learning.register(days or sessions(), ["ONE"], {}, "Fixture", config)

    def checkpoint(self):
        with closing(learning.database()) as db:
            return json.loads(db.execute("SELECT checkpoint FROM runs ORDER BY id DESC LIMIT 1").fetchone()[0])

    def test_expanding_splits_cover_development_and_protect_test(self):
        for n in range(2, 7):
            dev, final, cuts = split(sessions(), n)
            self.assertEqual(len(cuts), n + 1)
            self.assertEqual(cuts[-1], len(dev))
            self.assertEqual(len(final), 40)
            self.assertLess(max(dev), min(final))
            self.assertTrue(all(a < b for a, b in zip(cuts, cuts[1:])))
        self.assertEqual(split(sessions(), 4)[2], [80, 100, 120, 140, 160])

    def test_multi_seed_checkpoint_recovery_and_held_out_prices(self):
        self.register(limit=2)
        learning.control("train", background=False)
        # Resume halfway through a method rotation, including a saved PPO critic.
        learning.control("train", background=False, limit=8)
        original = learning.status()
        self.assertEqual([t["method"] for t in original["history"]], list(METHODS) * 2)
        self.assertEqual([t["seed"] for t in original["history"]], [42]*4 + [100]*4)
        self.assertEqual(len(original["comparisons"]), 15)
        self.assertTrue(all(s["trials"] == 2 for s in original["method_stats"].values()))
        self.assertTrue(all(len(t["folds"]) == 4 for t in original["history"]))
        for t in original["history"]:
            self.assertEqual(sum(v["days"] for v in t["regimes"].values()), 80)
            self.assertIn("reason", t["examples"][0])
            self.assertEqual(t["eligible"], not t["rejections"])
        self.assertIn("Walk-forward stability", learning_page())
        state = self.checkpoint()
        variant = sessions()
        for day in sorted(variant)[160:]:
            variant[day] = {}
        self.register(variant)
        learning.control("train", background=False)
        self.assertEqual(original["history"], learning.status()["history"])
        self.assertEqual(state, self.checkpoint())
        self.assertNotIn("test", learning.status())

    def test_all_frozen_models_replay_and_round_trip_via_mock_mirror(self):
        self.register(limit=4)
        learning.control("train", background=False)
        cloud = MemoryCloud()
        with closing(learning.database()) as db:
            run = learning.latest(db)
            dev, checkpoint = learning.load(db, run)
            dates = sorted(dev)
            for result, models in db.execute("SELECT result,models FROM trials ORDER BY cycle"):
                trial = json.loads(result)
                models = json.loads(models)
                self.assertEqual(len(models), 4)
                for i, model in enumerate(models):
                    self.assertEqual(model["method"], trial["method"])
                    self.assertEqual(model["execution"], EXECUTION)
                    start, end = run["cuts"][i:i+2]
                    replay = window({day: dev[day] for day in dates[start:end]}, "combined")
                    ledger = replay.run(action_for(model), run["cost_bps"], ledger=True)
                    curve = [float(e) for _, e in ledger["equity_curve"]]
                    self.assertEqual(curve[-1] / 100000 - 1, trial["folds"][i]["validation_roi"])
                    self.assertEqual(len(ledger["history"]), trial["folds"][i]["closed"])
            learning_restore.backup_inputs(cloud, db, SOURCE, 1, run["version"])
            learning_sync.mirror(cloud, db, SOURCE)
        with closing(sqlite3.connect(":memory:")) as restored:
            self.assertEqual(learning_restore.reconcile(cloud, restored, SOURCE), [1])
            self.assertEqual(learning.load(restored, learning.latest(restored))[1], checkpoint)
        learning.final_test()
        self.assertEqual(learning.status()["state"], "completed")
        self.assertIn("test", learning.status())
        with self.assertRaises(ValueError):
            learning.final_test()

    def test_archived_runs_stay_read_only(self):
        self.register()
        with closing(learning.database()) as db, learning.edit(db) as state:
            state.update(version="older", state="running")
        self.assertEqual(learning.status()["state"], "archived")
        for action in ("resume", "stop", "pause", "start"):
            with self.assertRaises(ValueError):
                learning.control(action, background=False)
        with closing(learning.database()) as db:
            self.assertEqual(learning.latest(db), state)

    def test_invalid_cli_options_are_rejected_before_fetch(self):
        args = ["learning.py", "prepare", "--start", "2021-01-01", "--end", "2024-01-01"]
        for options in (["--folds", "7"], ["--seeds", "9", "9"], ["--max-open-risk", "nan"],
                        ["--max-positions", "0"], ["--slippage-bps", "-1"], ["--benchmark"],
                        ["--classic", "--folds", "4"]):
            with (self.subTest(options=options), patch("sys.argv", args + options), patch("sys.stderr"),
                  patch.object(learning, "public_history", side_effect=AssertionError), self.assertRaises(SystemExit)):
                learning.main()
