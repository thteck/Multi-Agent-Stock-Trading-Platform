"""Offline contract tests for the SQLite to Supabase training mirror."""
from contextlib import redirect_stdout
from io import StringIO
import json
import sqlite3
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs

import learning_sync as sync


SOURCE = "12345678-1234-4321-9876-123456789012"
OTHER = "98765432-1234-4321-9876-123456789012"


class MemoryCloud:
    """Model the source-scoped reads and primary-key upserts used by the mirror."""

    def __init__(self):
        self.data = {}
        self.batches = []

    def __call__(self, query, rows=None):
        if rows is not None:
            self.batches.append(rows)
            for row in rows:
                key = tuple(row[k] for k in ("source_id", "run_id", "kind", "cycle"))
                self.data[key] = row
            return None

        params = parse_qs(query)
        items = list(self.data.values())
        for field in ("source_id", "run_id", "kind", "cycle"):
            for condition in params.get(field, []):
                op, value = condition.split(".", 1)
                if op == "eq":
                    items = [r for r in items if str(r[field]) == value]
                elif op == "gt":
                    items = [r for r in items if r[field] > int(value)]
                else:
                    raise AssertionError(f"Unsupported filter {condition}")
        descending = params.get("order", [""])[0].endswith(".desc")
        items.sort(key=lambda r: r["cycle"], reverse=descending)
        offset = int(params.get("offset", [0])[0])
        limit = min(1000, int(params.get("limit", [1000])[0]))
        fields = params.get("select", ["*"])[0].split(",")

        def project(row):
            if fields == ["*"]:
                return row
            projected = {}
            for field in fields:
                alias, _, expression = field.rpartition(":")
                parts = expression.replace("->>", "->").split("->")
                value = row
                for part in parts:
                    value = value[part]
                projected[alias or parts[-1]] = str(value) if "->>" in field else value
            return projected

        return [project(r) for r in items[offset:offset + limit]]

    def trial_cycles_written(self):
        return [r["cycle"] for batch in self.batches for r in batch if r["kind"] == "trial"]


class LearningSyncTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE runs(id INTEGER PRIMARY KEY, snapshot TEXT, checkpoint TEXT);
            CREATE TABLE trials(run INTEGER, cycle INTEGER, result TEXT, models TEXT,
                                PRIMARY KEY(run, cycle));
            CREATE TABLE inputs(id INTEGER PRIMARY KEY, manifest TEXT, development BLOB, test BLOB);
            INSERT INTO inputs VALUES(1, 'PRIVATE_INPUTS', X'01', X'02');
            CREATE TABLE account(details TEXT);
            INSERT INTO account VALUES('PRIVATE_ACCOUNT');
        """)
        self.cloud = MemoryCloud()
        self.enterContext(redirect_stdout(StringIO()))

    def record(self, end, run=1):
        snapshot = json.dumps(dict(cycles=end, state="running"))
        checkpoint = json.dumps(dict(optimizers={"steps": end}))
        self.db.execute("INSERT OR REPLACE INTO runs VALUES(?,?,?)", (run, snapshot, checkpoint))
        self.db.executemany("INSERT OR IGNORE INTO trials VALUES(?,?,?,?)", (
            (run, n, json.dumps({"cycle": n, "sharpe": .52}), json.dumps([{"weight": n}]))
            for n in range(1, end + 1)))
        self.db.commit()

    def mirror(self):
        sync.mirror(self.cloud, self.db, SOURCE)

    def test_initial_batches_and_incremental_sync_preserve_all_cycles(self):
        self.record(1103)
        self.mirror()
        self.assertGreater(sum(any(r["kind"] == "trial" for r in batch)
                               for batch in self.cloud.batches), 1)
        self.assertEqual(sorted(self.cloud.trial_cycles_written()), list(range(1, 1104)))
        self.assertEqual(len(self.cloud.data), 1104)
        for row in self.cloud.data.values():
            self.assertEqual(set(row), {"source_id", "run_id", "kind", "cycle", "result", "models"})
            self.assertNotIn("PRIVATE_", json.dumps(row))
        trial = self.cloud.data[SOURCE, 1, "trial", 1103]
        self.assertEqual(trial["result"], dict(cycle=1103, sharpe=.52))
        self.assertEqual(trial["models"], [{"weight": 1103}])

        self.cloud.batches.clear()
        self.mirror()
        self.assertEqual(self.cloud.trial_cycles_written(), [])
        self.record(1105)
        self.mirror()
        self.assertEqual(self.cloud.trial_cycles_written(), [1104, 1105])
        self.assertEqual(len(self.cloud.data), 1106)
        saved = self.cloud.data[SOURCE, 1, "checkpoint", 0]
        self.assertEqual(saved["result"]["cycles"], 1105)
        self.assertEqual(saved["models"]["optimizers"]["steps"], 1105)

    def test_final_test_syncs_even_when_cycle_limit_already_completed_the_run(self):
        self.record(2)
        state = dict(cycles=2, state="completed", best=dict(cycle=1))
        self.db.execute("UPDATE runs SET snapshot=? WHERE id=1", (json.dumps(state),))
        previous = sync.mirror(self.cloud, self.db, SOURCE)
        before = sync.changes(self.db)
        self.cloud.batches.clear()

        state.update(test=dict(sharpe=.7), promoted=True)
        self.db.execute("UPDATE runs SET snapshot=? WHERE id=1", (json.dumps(state),))
        self.assertNotEqual(sync.changes(self.db), before)
        verified = sync.mirror(self.cloud, self.db, SOURCE, previous)
        self.assertEqual(self.cloud.data[SOURCE, 1, "checkpoint", 0]["result"], state)
        self.assertEqual(self.cloud.trial_cycles_written(), [])
        self.assertEqual(sync.changes(self.db), {1: verified[1][1:]})

    def test_missing_middle_cycle_is_repaired_despite_current_checkpoint(self):
        self.record(8)
        self.mirror()
        del self.cloud.data[SOURCE, 1, "trial", 4]
        self.cloud.batches.clear()
        self.mirror()
        self.assertEqual(self.cloud.trial_cycles_written(), [4])
        self.assertEqual(self.cloud.data[SOURCE, 1, "trial", 4]["models"], [{"weight": 4}])

    def test_audit_rejects_different_results_or_models_at_the_same_cycle(self):
        self.record(3)
        for field, changed in (("result", dict(cycle=2, sharpe=.99)), ("models", [{"weight": 0}])):
            with self.subTest(field=field):
                self.cloud = MemoryCloud()
                self.mirror()
                self.cloud.batches.clear()
                self.cloud.data[SOURCE, 1, "trial", 2][field] = changed
                with self.assertRaisesRegex(ValueError, "run 1, cycle 2"):
                    self.mirror()
                self.assertEqual(self.cloud.batches, [])

    def test_upload_readback_rejects_corruption_before_advancing_checkpoint(self):
        self.record(1)
        previous = sync.mirror(self.cloud, self.db, SOURCE)
        self.record(2)

        def corrupting(query, rows=None):
            if rows and rows[0]["kind"] == "trial":
                rows[0]["models"][0]["weight"] = -1
            return self.cloud(query, rows)

        with self.assertRaisesRegex(ValueError, "run 1, cycle 2"):
            sync.mirror(corrupting, self.db, SOURCE, previous)
        self.assertEqual(self.cloud.data[SOURCE, 1, "checkpoint", 0]["result"]["cycles"], 1)

    def test_frozen_checkpoint_is_preserved_if_test_is_missing_or_different_locally(self):
        self.record(2)
        self.mirror()
        saved = self.cloud.data[SOURCE, 1, "checkpoint", 0]
        saved["result"].update(state="completed", test=dict(sharpe=.7), promoted=True)
        self.cloud.batches.clear()
        with self.assertRaisesRegex(ValueError, "frozen"):
            self.mirror()
        state = dict(saved["result"], test=dict(sharpe=.5))
        self.db.execute("UPDATE runs SET snapshot=? WHERE id=1", (json.dumps(state),))
        with self.assertRaisesRegex(ValueError, "frozen"):
            self.mirror()
        self.assertEqual(self.cloud.batches, [])

    def test_checkpoint_changed_during_audit_is_not_overwritten(self):
        self.record(2)
        self.mirror()
        self.cloud.batches.clear()
        self.db.execute("UPDATE runs SET snapshot=? WHERE id=1",
                        (json.dumps(dict(cycles=2, state="paused")),))

        def concurrent(query, rows=None):
            if "kind=eq.trial" in query:
                saved = self.cloud.data[SOURCE, 1, "checkpoint", 0]
                saved["result"] = dict(cycles=2, state="completed", test=dict(sharpe=.7))
            return self.cloud(query, rows)

        with self.assertRaisesRegex(ValueError, "changed during verification"):
            sync.mirror(concurrent, self.db, SOURCE)
        self.assertEqual(self.cloud.batches, [])

    def test_incremental_readback_respects_server_cap_and_captured_local_checkpoint(self):
        self.record(4)
        previous = sync.mirror(self.cloud, self.db, SOURCE)
        self.record(9)
        reads = []

        def capped(query, rows=None):
            if "kind=eq.trial" in query:
                self.assertFalse(self.db.in_transaction)
                reads.append(int(parse_qs(query)["cycle"][0].split(".")[1]))
                if len(reads) == 1:
                    self.record(10)  # Training continues after the local snapshot.
                return self.cloud(query)[:2]
            return self.cloud(query, rows)

        verified = sync.mirror(capped, self.db, SOURCE, previous)
        self.assertEqual(verified[1][0], 9)
        self.assertEqual(self.cloud.data[SOURCE, 1, "checkpoint", 0]["result"]["cycles"], 9)
        self.assertEqual(reads, [4, 4, 6, 8, 9])
        self.assertNotIn((SOURCE, 1, "trial", 10), self.cloud.data)

    def test_cloud_trial_beyond_local_checkpoint_blocks_overwrite(self):
        self.record(3)
        self.mirror()
        self.record(2)
        del self.cloud.data[SOURCE, 1, "checkpoint", 0]
        self.cloud.batches.clear()
        with self.assertRaisesRegex(ValueError, "Cloud run is newer"):
            self.mirror()
        self.assertEqual(self.cloud.batches, [])

    def test_runs_and_sources_do_not_share_a_cursor(self):
        self.record(6)
        sync.mirror(self.cloud, self.db, OTHER)
        self.record(3)
        self.record(0, run=2)
        self.mirror()
        for source, run, expected in ((OTHER, 1, 6), (SOURCE, 1, 3), (SOURCE, 2, 0)):
            saved = self.cloud.data[source, run, "checkpoint", 0]
            self.assertEqual(saved["result"]["cycles"], expected)

    def test_newer_cloud_is_never_rolled_back(self):
        self.record(6)
        self.mirror()
        self.record(3)
        self.cloud.batches.clear()
        with self.assertRaises(ValueError):
            self.mirror()
        self.assertEqual(self.cloud.batches, [])
        self.assertEqual(self.cloud.data[SOURCE, 1, "checkpoint", 0]["result"]["cycles"], 6)

    def test_checkpoint_ahead_of_trial_list_also_blocks_overwrite(self):
        self.record(2)
        self.mirror()
        self.cloud.data[SOURCE, 1, "checkpoint", 0]["result"]["cycles"] = 4
        self.cloud.batches.clear()
        with self.assertRaises(ValueError):
            self.mirror()
        self.assertEqual(self.cloud.batches, [])

    def test_lost_trial_write_is_detected_before_checkpoint(self):
        self.record(1)
        self.mirror()
        self.record(3)

        def lossy(query, rows=None):
            if rows and rows[0]["kind"] == "trial":
                return
            return self.cloud(query, rows)

        with self.assertRaises(ValueError):
            sync.mirror(lossy, self.db, SOURCE)
        self.assertEqual(self.cloud.data[SOURCE, 1, "checkpoint", 0]["result"]["cycles"], 1)
        self.mirror()
        self.assertEqual(self.cloud.data[SOURCE, 1, "checkpoint", 0]["result"]["cycles"], 3)

    def test_new_scores_do_not_rewrite_checkpoint_or_duplicate_existing_trials(self):
        self.record(2)
        prior = sync.mirror(self.cloud, self.db, SOURCE)
        self.cloud.batches.clear()
        self.record(5)
        self.record(1, run=2)
        scores = sync._sync_new_scores(self.cloud, self.db, SOURCE, {1: 2})
        self.assertEqual(scores, {1: 5})
        self.assertEqual(self.cloud.trial_cycles_written(), [3, 4, 5])
        self.assertEqual(self.cloud.data[SOURCE, 1, "checkpoint", 0]["result"]["cycles"], 2)
        self.assertEqual(sync._sync_new_scores(self.cloud, self.db, SOURCE, scores), scores)
        self.cloud.batches.clear()
        sync.mirror(self.cloud, self.db, SOURCE, prior)
        self.assertEqual(self.cloud.trial_cycles_written(), [1])  # Newly discovered run.
        self.assertEqual(self.cloud.data[SOURCE, 1, "checkpoint", 0]["result"]["cycles"], 5)

    def test_score_tail_is_checked_after_checkpoint_restore(self):
        self.record(2)
        self.mirror()
        self.record(3)
        sync._sync_new_scores(self.cloud, self.db, SOURCE, {1: 2})
        self.record(2)
        self.cloud.batches.clear()
        with self.assertRaises(sync.TrialsAhead):
            self.mirror()
        self.assertEqual(self.cloud.batches, [])
        self.record(3)
        self.cloud.data[SOURCE, 1, "trial", 3]["result"]["sharpe"] = 42
        with self.assertRaisesRegex(ValueError, "Cloud trial differs"):
            self.mirror()
        self.assertEqual(self.cloud.batches, [])

    def test_worker_schedules_regular_and_early_uploads_and_retries(self):
        self.record(1)
        receipts = []
        attempts = []
        clock = [0]
        worker_mirror = sync.mirror

        def attempt(*args):
            attempts.append(clock[0])
            if len(attempts) == 1:
                raise TimeoutError
            return worker_mirror(*args)

        def sleep(seconds):
            clock[0] += seconds
            if clock[0] == 20:
                self.record(2)
            if clock[0] == 25:
                self.db.execute("UPDATE runs SET snapshot=? WHERE id=1",
                                (json.dumps(dict(cycles=2, state="running", best=dict(cycle=2))),))
                self.db.commit()
            if clock[0] == 330:
                raise KeyboardInterrupt

        def receipt(state, verified, checked, scores):
            if clock[0] == 20:
                self.assertEqual(scores[1], 2)
                self.assertEqual(verified[1][0], 1)
            receipts.append(state)

        # No filesystem access or real delays.
        with patch.object(sync, "ROOT") as root, patch.object(sync, "mirror", side_effect=attempt), \
                patch.object(sync, "write_status", side_effect=receipt), \
                patch.object(sync.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(sync.time, "sleep", side_effect=sleep):
            root.__truediv__.return_value.exists.return_value = False
            with self.assertRaises(KeyboardInterrupt):
                sync.watch(self.cloud, self.db, SOURCE)
        self.assertEqual(attempts, [0, 15, 25, 325])
        self.assertEqual(receipts, ["retrying", "running", "running", "running", "running", "stopped"])
        self.assertEqual(self.cloud.trial_cycles_written(), [1, 2])

    def test_dashboard_reports_only_local_verification_and_detects_stale_status(self):
        import learning_dashboard as ui
        now = 1750000000
        report = dict(state="running", updated=now, checked=now, cycles={"7": 18})
        with patch("learning.ROOT") as root, patch.object(ui.time, "time", return_value=now) as clock:
            file = root.__truediv__.return_value
            file.read_text.return_value = json.dumps(report)
            run = dict(id=7, cycles=20)
            self.assertIn("Scores through cycle 18 · 2 pending", ui._sync_summary(run))
            file.read_text.return_value = json.dumps(dict(report, score_cycles={"7": 20}))
            self.assertIn("Scores through cycle 20 · 0 pending · Recovery checkpoint 18", ui._sync_summary(run))
            clock.return_value = now + 800
            self.assertIn("No recent update", ui._sync_summary(run))
            file.read_text.return_value = "incomplete"
            self.assertEqual(ui._sync_summary(run), "")

    def test_missing_local_cycle_cannot_advance_checkpoint(self):
        self.record(2)
        self.mirror()
        self.record(6)
        self.db.execute("DELETE FROM trials WHERE run=1 AND cycle=4")
        with self.assertRaises(ValueError):
            self.mirror()
        self.assertEqual(self.cloud.data[SOURCE, 1, "checkpoint", 0]["result"]["cycles"], 2)

    @patch.object(sync, "build_opener")
    def test_connection_requires_a_hosted_https_project_and_keeps_key_out_of_url(self, opener):
        url = "https://example123.supabase.co"
        key = "sb_secret_" + "A" * 32
        for invalid in ("http://example123.supabase.co", url + ".invalid", url + "/path",
                        url + "?key=" + key, "https://user@example123.supabase.co"):
            with self.subTest(url=invalid), self.assertRaises(ValueError) as message:
                sync.connect(invalid, key)
            self.assertNotIn(key, str(message.exception))
        with self.assertRaises(ValueError):
            sync.connect(url, "sb_publishable_example")
        opener.return_value.open.assert_not_called()

        response = opener.return_value.open.return_value.__enter__.return_value
        response.read.return_value = b"[]"
        request = sync.connect(url, key)
        self.assertEqual(request("select=cycle"), [])
        sent = opener.return_value.open.call_args.args[0]
        self.assertEqual(sent.full_url, url + "/rest/v1/dr1_training?select=cycle")
        self.assertEqual(sent.get_header("Apikey"), key)
        self.assertNotIn(key, repr(sent))
        self.assertIsNone(sync.NoRedirect().redirect_request(None, None, 307, "", {}, url))
        for table in ("dr1_trials", "dr1_folds"):
            self.assertEqual(request("select=cycle", table=table), [])
            sent = opener.return_value.open.call_args.args[0]
            self.assertEqual(sent.full_url, f"{url}/rest/v1/{table}?select=cycle")
            with self.assertRaises(ValueError):
                request("", [{"cycle": 1}], table=table)
        with self.assertRaises(ValueError):
            request("", table="../other")
