import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import selector_store as store


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(folder) / "selector.json"
        self.enterContext(patch.object(store, "PATH", self.path))
        self.sleep = self.enterContext(patch("selector_store.time.sleep"))
        store.write_snapshot({"version": 1})

    def test_replace_retries_sharing_errors_with_the_same_closed_file(self):
        old_stage = self.path.with_suffix(".tmp")
        old_stage.write_text("unrelated")
        original = Path.replace
        attempts = []

        def replace(staged, target):
            attempts.append(staged)
            self.assertEqual(staged.parent, self.path.parent)
            self.assertEqual(json.loads(staged.read_text()), {"version": 2})
            self.assertEqual(store.read_snapshot(), {"version": 1})
            if len(attempts) <= 3:
                error = PermissionError("locked") if len(attempts) == 1 else OSError("sharing violation")
                error.winerror = (5, 32, 33)[len(attempts) - 1]
                raise error
            return original(staged, target)

        with patch.object(Path, "replace", replace):
            store.write_snapshot({"version": 2})
        self.assertEqual(len(set(attempts)), 1)
        self.assertEqual(self.sleep.call_count, 3)
        self.assertEqual(store.read_snapshot(), {"version": 2})
        self.assertEqual(old_stage.read_text(), "unrelated")
        self.assertFalse(attempts[0].exists())

    def test_permanent_lock_preserves_previous_snapshot_and_cleans_up(self):
        with patch.object(Path, "replace", side_effect=PermissionError("locked")) as replace:
            with self.assertRaises(PermissionError):
                store.write_snapshot({"version": 2})
        self.assertEqual(replace.call_count, len(store._RETRY_DELAYS) + 1)
        self.assertEqual(store.read_snapshot(), {"version": 1})
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_unrelated_io_error_and_invalid_json_do_not_retry(self):
        with patch.object(Path, "replace", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                store.write_snapshot({"version": 2})
        with self.assertRaises(ValueError):
            store.write_snapshot({"invalid": float("nan")})
        self.sleep.assert_not_called()
        self.assertEqual(store.read_snapshot(), {"version": 1})
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_snapshot_read_retries_a_brief_lock(self):
        with patch.object(Path, "read_text", side_effect=[PermissionError("busy"), '{"version": 1}']):
            self.assertEqual(store.read_snapshot(), {"version": 1})
        self.sleep.assert_called_once()


class WatchlistTests(unittest.TestCase):
    def setUp(self):
        self.lists = store.Watchlists(None)
        self.observe("daily", 100)
        self.observe("weekly", 100)

    def observe(self, frame, bar, state="match", now=200):
        evidence = dict(strategy=frame, entry="100" if frame == "daily" else "102",
                        stop="95", target="115")
        raw = json.dumps(evidence) if state == "match" else None
        self.lists.observe("ABC", frame, (state, bar, raw, [], None, False), now)

    def test_removal_survives_restart_without_affecting_other_frame_or_new_bar(self):
        daily_id = self.lists.active["daily", "ABC"]["plan_id"]
        weekly_id = self.lists.active["weekly", "ABC"]["plan_id"]
        self.assertNotEqual(daily_id, weekly_id)
        self.lists.apply([
            dict(frame="daily", symbol="ABC", bar=100, state="removed", detail="Over 2%"),
            dict(frame="weekly", symbol="ABC", bar=100, state="selected", detail="Closest"),
        ], 201)
        with tempfile.TemporaryDirectory() as folder, patch.object(store, "PATH", Path(folder)/"selector.json"):
            store.write_snapshot(self.lists.snapshot("shadow", "Ready", 201))
            self.lists = store.Watchlists(store.read_snapshot())

        weekly = self.lists.active["weekly", "ABC"]
        self.assertEqual((weekly["plan_id"], weekly["entry"]), (weekly_id, "102"))
        self.assertEqual((weekly["checked"], weekly["state"]), (0, "deferred"))
        self.observe("daily", 100, now=202)
        self.assertNotIn(("daily", "ABC"), self.lists.active)
        removed = self.lists.removed["daily", "ABC", 100]
        self.assertEqual((removed["plan_id"], removed["detail"]), (daily_id, "Over 2%"))

        self.observe("daily", 101, now=203)
        self.assertNotEqual(self.lists.active["daily", "ABC"]["plan_id"], daily_id)
        self.assertEqual(self.lists.active["daily", "ABC"]["bar"], 101)
        self.assertEqual(self.lists.active["weekly", "ABC"]["bar"], 100)

    def test_unavailable_and_outdated_scans_defer_but_current_clear_retires(self):
        daily = self.lists.active["daily", "ABC"]
        weekly = dict(self.lists.active["weekly", "ABC"])
        for state, bar in (("unavailable", None), ("insufficient", 100), ("clear", 99)):
            self.observe("daily", bar, state, now=201)
            self.assertEqual((daily["state"], daily["checked"]), ("deferred", 0))
            self.assertFalse(self.lists.removed)
        self.observe("daily", 100, now=202)
        self.assertEqual(daily["checked"], 202)
        self.observe("daily", 101, "clear", now=203)
        self.assertNotIn(("daily", "ABC"), self.lists.active)
        self.assertEqual(self.lists.removed["daily", "ABC", 100]["removed_at"], 203)
        self.assertEqual(self.lists.active["weekly", "ABC"], weekly)

    def test_only_submitted_sizing_survives_a_restart_as_history(self):
        proposal = dict(qty=10, notional="1000.00", stop_risk="50.00", remaining_trades=3,
                        remaining_trades_after=2)
        for frame, state in (("weekly", "selected"), ("daily", "submitted")):
            self.lists.apply([dict(symbol="ABC", frame=frame, bar=100, state=state,
                                   detail="Eligible", risk=proposal)], 201)
        restored = store.Watchlists(self.lists.snapshot("paper", "Ready", 202))
        self.assertIsNone(restored.active["weekly", "ABC"]["risk"])
        self.assertNotIn("submitted_risk", restored.active["weekly", "ABC"])
        daily = restored.active["daily", "ABC"]
        self.assertIsNone(daily["risk"])
        self.assertEqual(daily["submitted_risk"], dict(proposal, submitted_at=201))

    def test_replaced_confirmation_cannot_receive_an_old_decision(self):
        self.observe("daily", 101)
        self.assertIn(("daily", "ABC", 100), self.lists.removed)
        with self.assertRaises(ValueError):
            self.lists.apply([dict(frame="daily", symbol="ABC", bar=100,
                                   state="removed", detail="Expired")], 201)
        self.assertEqual(self.lists.active["daily", "ABC"]["bar"], 101)
