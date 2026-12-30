import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
import zlib

import learning
import learning_restore as restore
import learning_startup as boot
import learning_sync as sync
from tests.test_learning_sync import MemoryCloud, SOURCE


def sample(db, n, state="running"):
    snapshot = dict(id=1, version=learning.version(), cycles=n, state=state, limit=0, message=state,
                    best=dict(cycle=1, method="RL", sharpe=.75))
    checkpoint = dict(optimizers={"steps": n}, best_models=[{"weight": 1}])
    with db:
        db.execute("INSERT OR REPLACE INTO runs VALUES(1,?,?)", (json.dumps(snapshot), json.dumps(checkpoint)))
        db.execute("INSERT OR REPLACE INTO inputs VALUES(1,'{}',?,?)", (zlib.compress(b'{"dates":[]}'),
                                                                          zlib.compress(b'{}')))
        db.executemany("INSERT OR IGNORE INTO trials VALUES(1,?,?,?)",
                       [(i, json.dumps(dict(cycle=i)), '[{"weight":1}]') for i in range(1,n+1)])


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        restore.schema(self.db)
        self.remote = MemoryCloud()
        source = sqlite3.connect(":memory:")
        self.addCleanup(source.close)
        restore.schema(source)
        sample(source, 103)
        restore.backup_inputs(self.remote, source, SOURCE, 1, learning.version())
        sync.mirror(self.remote, source, SOURCE)

    def recover(self):
        return restore.reconcile(self.remote, self.db, SOURCE)

    def test_complete_recovery_is_idempotent_and_preserves_both_models(self):
        self.assertEqual(self.recover(), [1])
        self.assertEqual(self.recover(), [])
        state = learning.latest(self.db)
        data, models = learning.load(self.db, state)
        self.assertEqual(data, {"dates": []})
        self.assertEqual(models["optimizers"]["steps"], 103)
        self.assertEqual(models["best_models"], [{"weight": 1}])
        self.assertEqual(self.db.execute("SELECT count(*) FROM trials").fetchone()[0], 103)
        self.assertTrue(boot.should_resume(state))

    def test_newer_local_retained_and_missing_inputs_repaired(self):
        sample(self.db, 120)
        self.assertEqual(self.recover(), [])
        self.db.execute("DELETE FROM inputs")
        self.recover()
        state = learning.latest(self.db)
        self.assertEqual(learning.load(self.db, state)[1]["optimizers"]["steps"], 120)

    def test_cloud_newer_updates_without_overriding_pause(self):
        sample(self.db, 4, "paused")
        self.recover()
        state = learning.latest(self.db)
        self.assertEqual(state["cycles"], 103)
        self.assertEqual(state["state"], "paused")
        self.assertFalse(boot.should_resume(state))

    def test_missing_best_can_be_restored_independently(self):
        sample(self.db, 103)
        self.db.execute("UPDATE runs SET checkpoint=?", (json.dumps(dict(optimizers={"steps":103})),))
        self.recover()
        self.assertTrue(learning.load(self.db, learning.latest(self.db))[1]["best_models"])

    def test_broken_cloud_does_not_replace_local(self):
        sample(self.db, 3)
        del self.remote.data[SOURCE, 1, "trial", 50]
        with self.assertRaises(ValueError):
            self.recover()
        self.assertEqual(learning.latest(self.db)["cycles"], 3)
        self.assertEqual(self.db.execute("SELECT count(*) FROM trials").fetchone()[0], 3)

    def test_damaged_inputs_rejected(self):
        self.remote.data[SOURCE, -1, "checkpoint", 0]["models"]["test"] = "YQ=="
        with self.assertRaises(ValueError):
            self.recover()
        self.assertEqual(self.db.execute("SELECT count(*) FROM runs").fetchone()[0], 0)

    def test_no_resume_after_stop_limit_or_final_test(self):
        sample(self.db, 103)
        state = learning.latest(self.db)
        for override in [dict(state="stopped"), dict(state="completed"), dict(version="old"),
                         dict(limit=103), dict(test={"sharpe":2})]:
            self.assertFalse(boot.should_resume(dict(state, **override)))

    def test_offline_retry_precedes_automatic_start(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(boot, "ROOT", root))
        sqlite3.connect(root / "experiments.sqlite3").close()
        self.enterContext(patch.object(boot, "profile", return_value=root/"experiments.sqlite3"))
        config = json.dumps(dict(url="https://example.supabase.co",key="sb_secret_test",source=SOURCE))
        self.enterContext(patch.object(boot, "protect", return_value=config))
        retry = self.enterContext(patch.object(boot.time, "sleep"))
        action = self.enterContext(patch.object(boot, "recover", side_effect=[TimeoutError(), None]))
        launch = self.enterContext(patch.object(boot, "launch"))
        watch = self.enterContext(patch.object(sync, "watch"))
        boot.startup()
        self.assertEqual(action.call_count, 2)
        retry.assert_called_once_with(15)
        launch.assert_called_once_with("dashboard.py", "--port", "8765")
        watch.assert_called_once()
