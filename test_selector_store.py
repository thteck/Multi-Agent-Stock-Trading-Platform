import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import selector_store as store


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

    def test_replaced_confirmation_cannot_receive_an_old_decision(self):
        self.observe("daily", 101)
        self.assertIn(("daily", "ABC", 100), self.lists.removed)
        with self.assertRaises(ValueError):
            self.lists.apply([dict(frame="daily", symbol="ABC", bar=100,
                                   state="removed", detail="Expired")], 201)
        self.assertEqual(self.lists.active["daily", "ABC"]["bar"], 101)
