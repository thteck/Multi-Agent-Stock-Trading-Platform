"""Offline, read-only score audit contract."""
import json
import sqlite3
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

import learning_audit as audit
import learning_restore
from tests.test_learning_sync import SOURCE, OTHER


class AuditTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        learning_restore.schema(self.db)
        self.remote = {"dr1_trials": [], "dr1_folds": []}
        self.checkpoint = 2
        self.record(1, 3)

    def record(self, run, count):
        with self.db:
            self.db.execute("INSERT INTO runs VALUES(?,?,NULL)", (run, json.dumps(dict(cycles=count))))
            for i in range(1, count + 1):
                score = None if i == 1 else .75
                metrics = dict(eligible=False, roi=.05, drawdown=.2, fills=4)
                folds = [dict(training=None, reward=-5, validation=None, closed=0),
                         dict(training=.5, reward=.4, validation=.2, closed=3)]
                result = dict(cycle=i, train_sharpe=.5, sharpe=score, closed=3, folds=folds, **metrics)
                self.db.execute("INSERT INTO trials VALUES(?,?,?,NULL)", (run, i, json.dumps(result)))
                self.remote["dr1_trials"].append(dict(run_id=run, cycle=i, training_sharpe=.5,
                    validation_sharpe=score, selected_sharpe=None, closed_trades=3, **metrics))
                for n, f in enumerate(folds, 1):
                    self.remote["dr1_folds"].append(dict(run_id=run, cycle=i, fold=n,
                        training_sharpe=f["training"], validation_sharpe=f["validation"],
                        reward=f["reward"], closed_trades=f["closed"]))

    def cloud(self, query, *, table="dr1_training"):
        self.assertFalse(self.db.in_transaction)
        params = parse_qs(query)
        self.assertEqual(params["source_id"], ["eq." + SOURCE])
        run = int(params["run_id"][0].removeprefix("eq."))
        if table == "dr1_training":
            self.assertEqual(params["kind"], ["eq.checkpoint"])
            self.assertEqual(params["cycle"], ["eq.0"])
            self.assertEqual(params["select"], ["cycles:result->cycles"])
            return [] if self.checkpoint is None else [dict(cycles=self.checkpoint)]
        order = "cycle.asc,fold.asc" if table == "dr1_folds" else "cycle.asc"
        self.assertEqual(params["order"], [order])
        fields = params["select"][0].split(",")
        self.assertNotIn("policy", fields)
        rows = [r for r in self.remote[table] if r["run_id"] == run]
        if "cycle" in params:
            end = int(params["cycle"][0].removeprefix("lte."))
            rows = [r for r in rows if r["cycle"] <= end]
        start = int(params["offset"][0])
        size = min(237, int(params["limit"][0]))
        return [{k: row[k] for k in fields} for row in rows[start:start + size]]

    def check(self, checkpointed=False):
        return audit.audit(self.cloud, self.db, SOURCE, checkpointed=checkpointed)

    def test_multiple_runs_capped_pages_split_folds_and_null_scores(self):
        self.record(2, 1001)
        self.record(3, 0)
        self.db.execute("PRAGMA query_only=ON")
        self.assertEqual(self.check(), {1: (3, 6, 0), 2: (1001, 2002, 0), 3: (0, 0, 0)})
        self.remote["dr1_folds"][-1]["reward"] = 0
        with self.assertRaisesRegex(audit.AuditError, "reward at run 2, cycle 1001, fold 2"):
            self.check()

    def test_missing_cycle_or_fold(self):
        for table, idx, where in (("dr1_trials", 1, "cycle 2"), ("dr1_folds", 3, "cycle 2, fold 2")):
            with self.subTest(table=table), patch.dict(self.remote):
                rows = self.remote[table]
                self.remote[table] = rows[:idx] + rows[idx + 1:]
                with self.assertRaisesRegex(audit.AuditError, where):
                    self.check()

    def test_postgres_json_float_rendering(self):
        raw, = self.db.execute("SELECT result FROM trials WHERE run=1 AND cycle=1").fetchone()
        result = dict(json.loads(raw), train_sharpe=0.14009632090051122)
        self.db.execute("UPDATE trials SET result=? WHERE run=1 AND cycle=1", (json.dumps(result),))
        self.db.commit()
        self.remote["dr1_trials"][0]["training_sharpe"] = 0.140096320900511
        self.assertEqual(self.check(), {1: (3, 6, 0)})
        self.remote["dr1_trials"][0]["training_sharpe"] = 0.140096320900512
        with self.assertRaisesRegex(audit.AuditError, "training_sharpe"):
            self.check()

    def test_null_is_distinct_from_zero_and_scores_cannot_change(self):
        for column, value in (("validation_sharpe", 0), ("eligible", True), ("training_sharpe", None)):
            with self.subTest(column=column), patch.dict(self.remote["dr1_trials"][0], {column: value}):
                with self.assertRaisesRegex(audit.AuditError, column):
                    self.check()

    def test_active_audit_stays_at_captured_local_cycle(self):
        with self.db:
            self.db.execute("UPDATE runs SET snapshot=? WHERE id=1",
                            (json.dumps(dict(cycles=3, state="running")),))
        self.remote["dr1_trials"].append(dict(self.remote["dr1_trials"][-1], cycle=4))
        self.remote["dr1_folds"].append(dict(self.remote["dr1_folds"][-1], cycle=4))
        self.assertEqual(self.check(), {1: (3, 6, 0)})

    def test_unexpected_cloud_cycle_and_local_gap(self):
        self.remote["dr1_trials"].append(dict(self.remote["dr1_trials"][-1], cycle=4))
        with self.assertRaisesRegex(audit.AuditError, "Unexpected cloud"):
            self.check()
        self.db.execute("DELETE FROM trials WHERE cycle=2")
        with self.assertRaisesRegex(audit.AuditError, "Incomplete local"):
            self.check()

    def test_checkpoint_reports_tail_and_still_checks_earlier_scores(self):
        self.remote["dr1_folds"].pop()
        self.assertEqual(self.check(True), {1: (2, 4, 1)})
        self.remote["dr1_folds"][0]["training_sharpe"] = 0
        with self.assertRaisesRegex(audit.AuditError, "training_sharpe"):
            self.check(True)
        for self.checkpoint in (None, 4):
            with self.assertRaisesRegex(audit.AuditError, "checkpoint"):
                self.check(True)

    def test_profile_must_match_local_source(self):
        with patch.object(audit, "os") as system, patch.object(audit, "startup") as startup, \
                patch.object(audit.sync, "connect") as connect:
            system.name = "nt"
            startup.protect.return_value = json.dumps(dict(source=OTHER))
            with self.assertRaisesRegex(audit.AuditError, "another archive"):
                audit._connect(SOURCE, None)
            connect.assert_not_called()

    def test_cli_opens_read_only_and_suppresses_raw_errors(self):
        with patch("sys.argv", ["learning_audit.py"]), patch.object(audit.sync, "ROOT") as root, \
                patch.object(sqlite3, "connect") as connect, patch.object(audit, "_connect") as request:
            root.__truediv__.return_value.read_text.return_value = SOURCE
            root.__truediv__.return_value.as_uri.return_value = "file:///test"
            request.side_effect = OSError("PRIVATE")
            with self.assertRaises(SystemExit) as failure:
                audit.main()
            self.assertNotIn("PRIVATE", str(failure.exception))
            connect.assert_called_once_with("file:///test?mode=ro", uri=True)
