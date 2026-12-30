import copy
import json
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import patch

import alpaca
import alpaca_execution as broker
import watchlist_execution as execution
from dashboard import FIXTURE
from market_scan import evaluate
from weekly import STRATEGY


class WatchlistExecutionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", DR1_SIGNAL_MODE="rules"))
        self.now = datetime.fromisoformat("2026-11-30T10:00:00-05:00")
        self.time = self.enterContext(patch("watchlist_execution.time.time", return_value=self.now.timestamp()))
        stamp = int(datetime(2026, 11, 27, 14, 30, tzinfo=timezone.utc).timestamp())
        bars = [[stamp-(6-i)*86400, lo, hi, op, cl, 200000]
                for i, (op, hi, lo, cl) in enumerate(FIXTURE[:7])]
        _, _, raw = evaluate(bars, stamp+86400)
        self.signal = dict(json.loads(raw), strategy=STRATEGY, liquidity_sessions=20,
                           average_dollar_volume=20_000_000)
        self.candidate = dict(frame="weekly", symbol="TEST", bar=stamp, evidence=self.signal, market_cap=3e9,
                              last_price=104, screened_at=self.now.timestamp(), checked=self.now.timestamp(),
                              quote=dict(symbol="TEST", price=104, currency="USD", quote_time=int(self.now.timestamp())))
        self.account = dict(id="paper-account", status="ACTIVE", currency="USD", equity="100000", cash="100000",
                            buying_power="200000", trading_blocked=False, account_blocked=False)
        self.snapshot = dict(account=self.account, positions=[], orders=[])
        self.client_id = execution.identifier(self.account["id"], "TEST", stamp)
        self.order = dict(id="00000000-0000-0000-0000-000000000001", client_order_id=self.client_id,
                          symbol="TEST", side="buy", order_class="bracket", status="accepted", qty="300", filled_qty="0",
                          submitted_at=self.now.isoformat(), limit_price="103.33", legs=[
                              dict(side="sell", type="stop", stop_price="100.00"),
                              dict(side="sell", type="limit", limit_price="109.99")])
        self.enterContext(patch("watchlist_execution.alpaca.credentials", return_value=("key", "secret")))
        self.fetch = self.enterContext(patch("watchlist_execution.alpaca.fetch_snapshot", return_value=self.snapshot))
        self.clock = self.enterContext(patch("watchlist_execution.broker.clock", return_value=dict(
            timestamp=self.now.isoformat(), is_open=True, next_close="2026-11-30T16:00:00-05:00")))
        calendar = [dict(date=day, open="09:30", close=close) for day, close in (
            ("2026-11-27", "13:00"), ("2026-11-30", "16:00"), ("2026-12-01", "16:00"), ("2026-12-02", "16:00"))]
        self.enterContext(patch("watchlist_execution.broker.calendar", side_effect=lambda keys, start, end:
                                [day for day in calendar if start <= day["date"] <= end]))
        self.enterContext(patch("watchlist_execution.broker.asset", return_value=dict(status="active", tradable=True, **{"class": "us_equity"})))
        self.lookup = self.enterContext(patch("watchlist_execution.broker.by_client_id", return_value=None))
        self.submit = self.enterContext(patch("watchlist_execution.broker.submit", return_value=self.order))
        self.cancel = self.enterContext(patch("watchlist_execution.broker.cancel"))
        self.executor = execution.PaperExecutor()

    def candidate_at(self, symbol, price=104, entry=None):
        quote = dict(self.candidate["quote"], symbol=symbol, price=price)
        signal = copy.deepcopy(self.signal)
        if entry is not None:
            entry = Decimal(str(entry))
            signal.update(entry=str(entry), stop=str(entry - 2), entry_floor=str(entry - 1),
                          target=str(entry + 4), peak=str(entry + 5))
            for event in signal["events"]:
                if event["kind"] == "setup":
                    event.update(price=signal["entry"], stop=signal["stop"], target=signal["target"])
        return dict(self.candidate, symbol=symbol, quote=quote, evidence=signal)

    def use_paper_order_store(self):
        accepted = {}
        def submit(keys, payload):
            cid = payload["client_order_id"]
            self.assertNotIn(cid, accepted)
            order = dict(payload, id=cid, status="accepted", filled_qty="0")
            accepted[cid] = order
            return order
        self.submit.side_effect = submit
        self.lookup.side_effect = lambda keys, cid: accepted.get(cid)
        return accepted

    def plan(self, symbol, frame, price, entry=100):
        result = self.candidate_at(symbol, price, entry)
        result["frame"] = frame
        if frame == "daily":
            result["evidence"]["strategy"] = execution.RULES.version
        return result

    def select(self, plans, **kwargs):
        quotes = {p["symbol"]: p["quote"] for p in plans}
        with patch.object(execution, "fetch_quote", side_effect=quotes.get):
            return self.executor.select(plans, **kwargs)

    def test_trace_follows_quote_worker_and_risk_tools_and_only_records_real_submissions(self):
        from langfuse_trace import workflow
        config = ("https://example.invalid", "pk-test", "sk-test")
        plan = self.plan("TEST", "daily", 99.9)
        plan["plan_id"] = "b" * 16
        self.use_paper_order_store()
        with patch("langfuse_trace._send", return_value={"langfuse_status": "accepted"}) as send:
            for shadow in (True, False):
                with workflow("selector", config=config):
                    row, = self.select([plan], shadow=shadow)
                self.assertIn(row["state"], ("selected", "submitted"))
                spans = send.call_args.args[-1]
                names = {s["spanId"]: s["name"] for s in spans}
                edges = {(names.get(s.get("parentSpanId")), s["name"]) for s in spans}
                self.assertIn(("selector", "fetch_quote"), edges)
                self.assertIn(("Risk Agent", "size_position"), edges)
                self.assertIn(("size_position", "trade_capacity"), edges)
                self.assertIn(plan["plan_id"], repr(spans))
                self.assertNotIn(self.account["id"], repr(spans))
                self.assertNotIn(self.client_id, repr(spans))
                self.assertEqual("submit_paper_order" in names.values(), not shadow)
        self.submit.assert_called_once()

    def test_selector_cutoff_is_strict_independent_and_applies_when_paused(self):
        self.account.update(cash="101000", equity="101000")  # Both eligible 500-share orders fit.
        plans = [self.plan("ONE", "daily", 102.01), self.plan("ONE", "weekly", 102.01, 102),
                 self.plan("TWO", "daily", 102), self.plan("LOW", "daily", 90),
                 self.plan("STALE", "weekly", 110)]
        plans[0]["checked"] = 0
        plans[-1]["quote"]["quote_time"] -= 121
        rows = self.select(plans, allow_entries=False)
        self.assertEqual([r["state"] for r in rows], ["removed"] + ["deferred"] * 4)
        self.assertIsNone(rows[-1]["price"])
        self.assertEqual(self.select(plans)[2]["state"], "selected")
        self.submit.assert_not_called()
        self.cancel.assert_not_called()

    def test_shadow_selector_ranks_by_gap_over_entry_with_one_plan_and_slot(self):
        self.snapshot["positions"] = [dict(symbol=s, qty="1") for s in ("A", "B", "C", "D")]
        plans = [self.plan("X", "weekly", 100.9), self.plan("X", "daily", 100.9, 101.8),
                 self.plan("Y", "daily", 101)]
        rows = self.select(plans)
        self.assertEqual([r["state"] for r in rows], ["deferred", "selected", "deferred"])
        self.assertAlmostEqual(rows[1]["gap_pct"], .9 / 101.8 * 100)
        selected = rows[1]["risk"]
        self.assertEqual((selected["qty"], selected["remaining_trades"], selected["remaining_trades_after"]),
                         (500, 1, 0))
        self.assertEqual(rows[2]["risk"]["qty"], 0)
        self.assertEqual(rows[2]["risk"]["remaining_trades"], 0)
        self.submit.assert_not_called()
        self.assertEqual(self.executor.decisions, [])

    def test_selector_tie_favors_earlier_confirmation_and_old_daily_expires(self):
        self.snapshot["positions"] = [dict(symbol=s, qty="1") for s in ("A", "B", "C", "D")]
        plans = [self.plan("AAA", "weekly", 100), self.plan("ZZZ", "daily", 100)]
        with patch.object(execution, "_sessions", return_value=(
                {"weekly": "2026-11-25", "daily": "2026-11-25"},
                dict(date="2026-11-30", open="09:30", close="16:00"))):
            for plan in plans:
                plan["bar"] -= 2 * execution.DAY
                plan["evidence"]["time"] = plan["bar"]
                for event in plan["evidence"]["events"]:
                    event["signal_time"] = plan["bar"]
            rows = self.select(plans)
            self.assertEqual([r["state"] for r in rows], ["deferred", "selected"])
        self.assertEqual(self.select(plans)[1]["state"], "removed")

    def test_selector_rechecks_quote_and_exposure_before_post(self):
        plan = self.plan("TEST", "daily", 101)
        with patch.object(execution, "fetch_quote", side_effect=[
                plan["quote"], dict(plan["quote"], price=102.01)]):
            self.assertEqual(self.executor.select([plan], shadow=False)[0]["state"], "removed")
        self.fetch.side_effect = [self.snapshot, dict(self.snapshot, positions=[dict(symbol="TEST", qty="1")])]
        decision, = self.select([plan], shadow=False)
        self.assertEqual(decision["state"], "skipped")
        self.assertEqual(decision["risk"]["code"], "duplicate_symbol")
        self.assertEqual(decision["risk"]["qty"], 0)
        self.submit.assert_not_called()

    def test_price_recheck_that_changes_the_tie_winner_requires_a_new_ranking(self):
        plans = [self.plan("TEST", "weekly", 99.9, 99), self.plan("TEST", "daily", 99.9, 101)]
        plans[1]["evidence"]["entry_floor"] = "99.50"
        quote = plans[0]["quote"]
        with patch.object(execution, "fetch_quote", side_effect=[quote, dict(quote, price=99.99)]):
            rows = self.executor.select(plans, shadow=False)
        self.assertEqual([row["state"] for row in rows], ["deferred", "deferred"])
        self.assertTrue(all("fresh ranking" in row["detail"] for row in rows))
        self.submit.assert_not_called()

    def test_fresh_analyst_quote_above_cutoff_survives_a_lower_selector_quote(self):
        plan = self.plan("TEST", "weekly", 102.01)
        with patch.object(execution, "fetch_quote", return_value=dict(plan["quote"], price=100)):
            rows = self.executor.select([plan], shadow=False)
        self.assertEqual(rows[0]["state"], "removed")
        self.submit.assert_not_called()

    def test_selector_is_the_only_entry_point_and_invalid_mode_cannot_submit(self):
        self.assertFalse(hasattr(self.executor, "execute"))
        for invalid in (None, "", 0):
            with self.subTest(mode=invalid), self.assertRaises(ValueError):
                self.select([self.candidate], shadow=invalid)
        self.submit.assert_not_called()

    def test_selector_keeps_daily_bracket_and_recovers_after_restart(self):
        orders = self.use_paper_order_store()
        plans = [self.plan("TEST", "weekly", 100.5, 99), self.plan("TEST", "daily", 100.5)]
        rows = self.select(plans, shadow=False)
        self.assertEqual([r["state"] for r in rows], ["deferred", "submitted"])
        order, = orders.values()
        self.assertNotEqual(order["client_order_id"], self.client_id)
        self.assertEqual((order["limit_price"], order["stop_loss"]["stop_price"],
                          order["take_profit"]["limit_price"]), ("100", "98", "104"))
        self.executor = execution.PaperExecutor()
        self.select(plans, shadow=False)
        self.submit.assert_called_once()

    def test_selector_does_not_submit_below_range_or_after_breakout(self):
        plans = [self.plan("AAA", "weekly", 98.50), self.plan("BBB", "daily", 101)]
        plans[1]["evidence"]["entry_type"] = "breakout"
        self.assertEqual([r["state"] for r in self.select(plans, shadow=False)], ["deferred", "deferred"])
        self.submit.assert_not_called()

    def test_selector_pauses_after_ambiguous_post(self):
        self.submit.side_effect = broker.PaperAPIError("private")
        plans = [self.plan("AAA", "daily", 100), self.plan("BBB", "weekly", 101)]
        for _ in range(2):
            rows = self.select(plans, shadow=False)
            self.assertEqual([row["state"] for row in rows], ["deferred", "deferred"])
            self.assertNotIn("private", str(rows))
        self.submit.assert_called_once()

    def test_selector_uses_early_close_quote_and_utc_release(self):
        now = datetime.fromisoformat("2026-11-27T19:30:00-05:00")
        self.time.return_value = now.timestamp()
        self.clock.return_value.update(timestamp=now.isoformat(), is_open=False)
        plan = self.plan("AAA", "daily", 100)
        plan.update(checked=now.timestamp(), screened_at=now.timestamp())
        plan["quote"]["quote_time"] = int(now.replace(hour=13, minute=0).timestamp())
        self.assertEqual(self.select([plan])[0]["state"], "selected")
        plan["quote"]["quote_time"] -= 121
        self.assertEqual(self.select([plan])[0]["state"], "deferred")

    def paper(self, plans, **kwargs):
        return self.select(plans, shadow=False, **kwargs)

    def test_fixed_risk_matches_daily_and_weekly_shadow_and_paper_plans(self):
        self.account.update(equity="115000")
        orders = self.use_paper_order_store()
        plans = [self.plan("ABC", "daily", 70, 70), self.plan("XYZ", "weekly", 70, 70)]
        for plan in plans:
            plan["evidence"].update(stop="60", target="90", peak="92")
        shadow = self.select(plans)
        self.submit.assert_not_called()
        submitted = self.paper(plans)
        self.assertEqual([d["state"] for d in shadow], ["selected", "selected"])
        self.assertEqual([d["state"] for d in submitted], ["submitted", "submitted"])
        self.assertEqual([d["risk"] for d in shadow], [d["risk"] for d in submitted])
        self.assertEqual(len(orders), 2)
        for order in orders.values():
            self.assertEqual((order["qty"], order["limit_price"], order["stop_loss"]["stop_price"],
                              order["take_profit"]["limit_price"]), ("100", "70", "60", "90"))

    def test_bracket_uses_rounded_model_size_without_database(self):
        with patch("sqlite3.connect", side_effect=AssertionError("Database used")):
            row, = self.paper([self.candidate])
            self.assertEqual(row["state"], "submitted")
        payload = self.submit.call_args.args[1]
        self.assertEqual((payload["qty"], payload["limit_price"], payload["time_in_force"]), ("300", "103.33", "gtc"))
        self.assertEqual(payload["stop_loss"], {"stop_price": "100.00"})
        self.assertEqual(payload["take_profit"], {"limit_price": "109.99"})
        self.assertEqual(str(row["risk"]["qty"]), payload["qty"])
        self.assertEqual(Decimal(row["risk"]["model_qty"]), 1000 / Decimal("3.33"))
        self.assertEqual(Decimal(row["risk"]["notional"]), Decimal("30999.00"))
        self.assertEqual(Decimal(row["risk"]["stop_risk"]), Decimal("999.00"))
        self.assertEqual(Decimal(row["risk"]["target_gain"]), Decimal("1998.00"))
        self.assertEqual((row["risk"]["remaining_trades"], row["risk"]["remaining_trades_after"]), (5, 4))

    def test_restart_recovers_closed_order_without_resubmission(self):
        self.lookup.return_value = dict(self.order, status="canceled")
        self.assertEqual(self.paper([self.candidate])[0]["state"], "skipped")
        self.submit.assert_not_called()

    def test_snapshot_lag_does_not_release_earlier_cash_reservations(self):
        self.account["buying_power"] = "61997.99"  # One cent short of two 300-share orders.
        accepted = self.use_paper_order_store()
        plans = [self.candidate_at(s) for s in ("AAA", "BBB", "CCC")]
        for shadow in (True, False):
            rows = self.select(plans, shadow=shadow)
            self.assertEqual([r["risk"]["qty"] for r in rows], [300, 0, 0])
            self.assertEqual([r["state"] for r in rows[1:]], ["deferred", "deferred"])
            self.assertTrue(all(r["risk"]["code"] == "insufficient_funds" for r in rows[1:]))
        self.assertEqual([(o["symbol"], o["qty"]) for o in accepted.values()], [("AAA", "300")])

    def test_ambiguous_post_never_repeats_and_blocks_other_entries(self):
        self.submit.side_effect = broker.PaperAPIError("timeout")
        self.assertEqual(self.paper([self.candidate])[0]["state"], "deferred")
        self.assertEqual(self.paper([self.candidate, self.candidate_at("NEXT")])[1]["state"], "deferred")
        self.submit.assert_called_once()
        self.lookup.return_value = self.order
        self.paper([self.candidate])
        self.submit.assert_called_once()

    def test_four_nearest_of_eleven_plus_held_never_exceed_five_across_passes_and_restart(self):
        # Fund all four full sizes so the slot limit determines the cutoff.
        self.account.update(cash="500000", buying_power="500000", equity="500000")
        self.snapshot["positions"] = [dict(symbol="LEGN", qty="17")]
        self.snapshot["orders"] = [dict(id="stop", symbol="LEGN", side="sell", status="held")]
        specs = [("SMALL", 20.4, 20), ("TIEC", 101.5, 100), ("TIEB", 101.5, 100), ("NEAR", 120, 120),
                 ("HIGH", 503, 500), ("TIEA", 101.5, 100), ("FARA", 130, 100), ("FARB", 130, 100),
                 ("FARC", 130, 100), ("FARD", 70, 100), ("FARE", 130, 100), ("LEGN", 100, 100)]
        candidates = [self.candidate_at(*spec) for spec in specs]
        accepted = self.use_paper_order_store()
        self.paper(candidates)
        # HIGH has a $3 gap, SMALL only $0.40, but HIGH is nearer in percentage terms.
        # The three TIE names share a price and entry. Only two slots remain.
        self.assertEqual([o["symbol"] for o in accepted.values()], ["NEAR", "HIGH", "TIEA", "TIEB"])
        self.assertEqual({o["qty"] for o in accepted.values()}, {"500"})
        # Alpaca acknowledges the buys by client ID before open orders show them.
        # Re-ranking the remaining stocks must not create additional exposure.
        for c in candidates:
            if c["symbol"].startswith("FAR"):
                c["quote"]["price"] = 100
        for executor in (self.executor, execution.PaperExecutor()):
            self.executor = executor
            self.paper(candidates)
            self.assertEqual(self.submit.call_count, 4)
        self.cancel.assert_not_called()

    def test_one_new_slot_after_cancellation_uses_latest_percentage_to_entry(self):
        self.snapshot["positions"] = [dict(symbol=s, qty="1") for s in ("ONE", "TWO", "THREE", "FOUR")]
        self.snapshot["orders"] = [dict(id="old", symbol="FIVE", side="buy", qty="1", limit_price="10")]
        accepted = self.use_paper_order_store()
        candidates = [self.candidate_at("BELOW", 99, 100), self.candidate_at("ABOVE", 101.01, 100)]
        self.paper(candidates)
        self.submit.assert_not_called()
        self.snapshot["orders"] = []
        self.paper(candidates)
        # Relative to entry, BELOW is 1.00% away and ABOVE is 1.01% away.
        self.assertEqual([o["symbol"] for o in accepted.values()], ["BELOW"])

    def test_recheck_after_exit_then_wait_for_fifth_fill_without_a_sixth_buy(self):
        self.snapshot["positions"] = [dict(symbol=s, qty="1") for s in "ABCDE"]
        accepted = self.use_paper_order_store()
        candidates = [self.candidate_at("NEAR", 100, 100), self.candidate_at("NEXT", 101, 100)]
        self.assertEqual(self.paper(candidates)[0]["risk"]["code"], "portfolio_full")
        self.submit.assert_not_called()

        self.snapshot["positions"].pop()
        first, second = self.paper(candidates)
        self.assertEqual(first["state"], "submitted")
        self.assertEqual(self.executor.capacity, dict(held_count=4, reserved_count=1,
                                                      reserved_symbols=["NEAR"], free_slots=0))
        self.assertEqual(second["risk"]["code"], "slots_reserved")
        self.assertEqual(second["risk"]["reserved_symbols"], ["NEAR"])
        buy, = accepted.values()
        self.snapshot["orders"] = [buy]
        self.assertEqual(self.paper(candidates)[1]["risk"]["held_count"], 4)

        self.snapshot["positions"].append(dict(symbol="NEAR", qty="1"))
        buy.update(status="partially_filled", filled_qty="1")
        self.assertEqual(self.paper(candidates)[1]["risk"]["code"], "portfolio_full")
        buy.update(status="filled", filled_qty=buy["qty"])
        self.snapshot["positions"][-1]["qty"] = buy["qty"]
        self.snapshot["orders"] = [dict(symbol="NEAR", side="sell", status="new")]
        self.assertEqual(self.paper(candidates)[1]["risk"]["code"], "portfolio_full")
        self.submit.assert_called_once()

    def test_no_active_setups_still_refreshes_capacity_and_clears_it_on_account_failure(self):
        self.snapshot["positions"] = [dict(symbol=s, qty="1") for s in "ABCD"]
        self.assertEqual(self.paper([]), [])
        self.assertEqual(self.executor.capacity["free_slots"], 1)
        self.fetch.side_effect = alpaca.AlpacaError("unavailable")
        self.assertEqual(self.paper([]), [])
        self.assertIsNone(self.executor.capacity)
        self.assertEqual(self.fetch.call_count, 2)
        self.clock.assert_not_called()
        self.submit.assert_not_called()

    def test_initial_scan_shows_current_broker_capacity_without_order_changes(self):
        self.snapshot["positions"] = [dict(symbol=s, qty="1") for s in "ABCD"]
        self.snapshot["orders"] = [dict(self.order, status="new", time_in_force="gtc", position_intent="buy_to_open")]
        row, = self.paper([self.candidate_at("NEXT")], allow_entries=False,
                          cancel_retired=[("weekly", "TEST", self.candidate["bar"])])
        self.assertEqual(row["state"], "deferred")
        self.assertEqual(self.executor.capacity, dict(held_count=4, reserved_count=1,
                                                      reserved_symbols=["TEST"], free_slots=0))
        self.cancel.assert_not_called()
        self.submit.assert_not_called()

    def test_retired_daily_buy_keeps_slot_until_cancellation_confirmed_then_refills_once(self):
        self.snapshot["positions"] = [dict(symbol=s, qty="1") for s in "ABCD"]
        accepted = self.use_paper_order_store()
        retired = [("daily", "TEST", self.candidate["bar"])]
        cid = execution.identifier(self.account["id"], "TEST", f"daily:{self.candidate['bar']}")
        old = dict(self.order, client_order_id=cid, status="new", time_in_force="gtc", position_intent="buy_to_open")
        self.snapshot["orders"] = [old]
        accepted[cid] = old
        candidates = [self.candidate_at("NEAR", 100, 100), self.candidate_at("NEXT", 101, 100)]
        self.paper(candidates)
        self.cancel.assert_not_called()
        rows = self.paper(candidates, cancel_retired=retired)
        self.assertEqual(rows[0]["risk"]["code"], "slots_reserved")
        old["status"] = "pending_cancel"
        self.paper(candidates, cancel_retired=retired)
        self.snapshot["orders"] = []  # A lagging snapshot is not proof of cancellation.
        self.paper(candidates, cancel_retired=retired)
        self.cancel.assert_called_once_with(("key", "secret"), old["id"])
        self.submit.assert_not_called()
        old["status"] = "canceled"
        rows = self.paper(candidates, cancel_retired=retired)
        self.assertEqual([r["state"] for r in rows], ["submitted", "deferred"])
        self.assertEqual(self.submit.call_args.args[1]["symbol"], "NEAR")
        self.paper(candidates, cancel_retired=retired)
        self.submit.assert_called_once()

    def test_retired_cleanup_excludes_other_setups_manual_orders_exits_and_fills(self):
        key = ("weekly", "TEST", self.candidate["bar"])
        old = dict(self.order, status="new", time_in_force="gtc", position_intent="buy_to_open")
        self.lookup.return_value = old
        self.snapshot["orders"] = [old]
        self.paper([], cancel_retired=[("daily", "TEST", key[2]), ("weekly", "TEST", key[2] - 1)])
        self.paper([], cancel_retired=[key], allow_entries=False)
        self.select([self.candidate], shadow=True, cancel_retired=[key])
        for change in (dict(client_order_id="manual"), dict(side="sell"), dict(position_intent="buy_to_close"),
                       dict(status="partially_filled", filled_qty="1"), dict(filled_qty="1"),
                       dict(status="pending_cancel"), dict(status="pending_replace")):
            with self.subTest(change=change):
                self.executor = execution.PaperExecutor()
                self.snapshot["orders"] = [dict(old, **change)]
                self.paper([], cancel_retired=[key])
        self.snapshot["orders"] = [old]
        self.snapshot["positions"] = [dict(symbol="TEST", qty="1")]
        self.paper([], cancel_retired=[key])
        self.snapshot["positions"] = []
        self.lookup.return_value = dict(old, status="partially_filled", filled_qty="1")
        self.paper([], cancel_retired=[key])
        self.cancel.assert_not_called()
        self.submit.assert_not_called()

    def test_retired_buy_fills_during_cancellation_and_no_sixth_order_is_sent(self):
        key = ("weekly", "TEST", self.candidate["bar"])
        old = dict(self.order, status="new", time_in_force="gtc", position_intent="buy_to_open")
        self.snapshot["positions"] = [dict(symbol=s, qty="1") for s in "ABCD"]
        self.snapshot["orders"] = [old]
        self.lookup.side_effect = lambda keys, cid: old if cid == self.client_id else None
        self.cancel.side_effect = broker.PaperAPIError("outcome unknown")
        self.paper([self.candidate_at("NEXT")], cancel_retired=[key])
        self.cancel.assert_called_once()
        self.snapshot["orders"] = []
        self.snapshot["positions"].append(dict(symbol="TEST", qty=old["qty"]))
        old.update(status="filled", filled_qty=old["qty"])
        row, = self.paper([self.candidate_at("NEXT")], cancel_retired=[key])
        self.assertEqual(row["risk"]["code"], "portfolio_full")
        self.submit.assert_not_called()

    def test_canceled_partial_fill_stays_reserved_across_multiple_lagging_snapshots(self):
        old = dict(self.order, status="new", time_in_force="gtc", position_intent="buy_to_open")
        self.lookup.side_effect = lambda keys, cid: old if cid == self.client_id else None
        self.snapshot["positions"] = [dict(symbol=s, qty="1") for s in "ABCD"]
        self.snapshot["orders"] = [old]
        self.paper([], cancel_retired=[("weekly", "TEST", self.candidate["bar"])])
        self.cancel.assert_called_once()
        old.update(status="canceled", filled_qty="17")
        self.snapshot["orders"] = []
        with patch("watchlist_execution.broker._request", return_value=old):
            for _ in range(3):
                row, = self.paper([self.candidate_at("NEXT")])
                self.assertEqual(row["risk"]["reserved_symbols"], ["TEST"])
        self.snapshot["positions"].append(dict(symbol="TEST", qty="17"))
        row, = self.paper([self.candidate_at("NEXT")])
        self.assertEqual(row["risk"]["code"], "portfolio_full")
        self.submit.assert_not_called()

    def test_terminal_zero_fill_response_tries_next_eligible_stock_in_same_pass(self):
        self.snapshot["positions"] = [dict(symbol=s, qty="1") for s in "ABCD"]
        candidates = [self.candidate_at("AAA"), self.candidate, self.candidate_at("ZZZ")]
        for status in ("rejected", "canceled", "expired"):
            with self.subTest(status=status):
                self.executor = execution.PaperExecutor()
                failed = dict(self.order, status=status, symbol="AAA",
                              client_order_id=execution.identifier(self.account["id"], "AAA", self.candidate["bar"]))
                self.submit.reset_mock()
                self.submit.side_effect = [failed, self.order]
                rows = self.paper(candidates)
                self.assertEqual([r["state"] for r in rows], ["skipped", "submitted", "deferred"])
                self.assertEqual(rows[2]["risk"]["reserved_symbols"], ["TEST"])
                self.assertEqual(self.submit.call_count, 2)

    def test_single_pass_submission_budget_is_shared_across_execution_checks(self):
        self.executor = execution.PaperExecutor(max_new_orders=1)
        accepted = self.use_paper_order_store()
        candidates = [self.candidate_at("NEAR", 103.33), self.candidate_at("FAR", 105)]
        self.paper(candidates)
        rows = self.paper(candidates)
        self.assertEqual([o["symbol"] for o in accepted.values()], ["NEAR"])
        self.assertEqual(rows[1]["state"], "deferred")
        self.assertEqual(rows[1]["risk"]["remaining_trades"], 0)
        self.assertEqual(rows[1]["risk"]["code"], "pass_limit")

    def test_new_manual_exposure_can_consume_the_remaining_slots_before_next_post(self):
        initial = dict(self.snapshot, positions=[dict(symbol="LEGN", qty="1")])
        updated = dict(self.snapshot, positions=[dict(symbol=s, qty="1") for s in ("LEGN", "ONE", "TWO", "THREE")])
        self.fetch.side_effect = lambda keys: updated if self.submit.called else initial
        accepted = self.use_paper_order_store()
        self.paper([self.candidate_at(s) for s in ("AAA", "BBB", "CCC", "DDD")])
        self.assertEqual([o["symbol"] for o in accepted.values()], ["AAA"])

    def test_manual_buys_sell_exits_and_positions_count_once_per_broker_symbol(self):
        self.snapshot["positions"] = [dict(symbol="BRK.B", qty="2"), dict(symbol="SHORT", qty="-3")]
        self.snapshot["orders"] = [dict(id="stop", symbol="BRK.B", side="sell", status="held"),
                                   dict(id="entry", symbol="MAN", side="buy", qty="1", filled_qty="0", limit_price="50"),
                                   dict(id="exit", symbol="EXIT", side="sell", qty="1", status="new")]
        accepted = self.use_paper_order_store()
        self.paper([self.candidate_at(s) for s in ("BRK-B", "EXIT", "MAN", "NEW", "SHORT", "ZZZ")])
        self.assertEqual([o["symbol"] for o in accepted.values()], ["NEW"])

    def test_only_plans_with_valid_quotes_can_take_a_slot(self):
        self.snapshot["positions"] = [dict(symbol=s, qty="1") for s in ("ONE", "TWO", "THREE", "FOUR")]
        missing = self.candidate_at("MISSING")
        missing["quote"] = None
        invalid = self.candidate_at("BAD", price=0)
        other_currency = self.candidate_at("EUR")
        other_currency["quote"]["currency"] = "EUR"
        for bad in (missing, invalid, other_currency):
            with self.subTest(symbol=bad["symbol"]):
                self.executor = execution.PaperExecutor()
                self.use_paper_order_store()
                rows = self.paper([bad, self.candidate_at("GOOD")])
                self.assertEqual([r["state"] for r in rows], ["deferred", "submitted"])

    def test_filled_entry_reserves_a_slot_until_nested_exits_account_for_the_position(self):
        self.snapshot["positions"] = [dict(symbol=s, qty="1") for s in ("ONE", "TWO", "THREE", "FOUR")]
        accepted = self.use_paper_order_store()
        prior = dict(self.order, status="filled", filled_qty="96")
        accepted[self.client_id] = prior
        stop = dict(prior["legs"][0], qty="96", status="new", filled_qty="0")
        target = dict(prior["legs"][1], qty="96", status="new", filled_qty="0")
        full = dict(prior, legs=[stop, target])
        candidates = [self.candidate, self.candidate_at("AAA")]
        with patch("watchlist_execution.broker._request", return_value=full) as nested:
            self.paper(candidates)
            nested.assert_called_with("/v2/orders/" + prior["id"] + "?nested=true", ("key", "secret"))
            self.submit.assert_not_called()
            target.update(status="filled", filled_qty="96")
            stop.update(status="canceled")
            self.paper(candidates)
        self.assertEqual([o["symbol"] for o in accepted.values()], ["TEST", "AAA"])

    def test_filled_buy_counts_and_no_duplicate_for_existing_exposure(self):
        self.lookup.return_value = dict(self.order, status="filled")
        self.paper([self.candidate])
        self.assertEqual(self.executor.decisions[0]["state"], "filled")
        self.lookup.return_value = None
        self.snapshot["positions"] = [dict(symbol="TEST", qty="1")]
        self.executor = execution.PaperExecutor()
        self.paper([self.candidate])
        self.submit.assert_not_called()

    def test_broker_owns_entries_and_exits_across_closes_and_data_outages(self):
        for state in ("new", "partially_filled", "filled", "canceled"):
            self.snapshot["orders"] = [dict(self.order, status=state, submitted_at="2026-11-27T10:00:00-05:00"),
                                       dict(self.order, side="sell", status="held")]
            executor = execution.PaperExecutor()
            self.assertEqual(executor.select([], shadow=False, allow_entries=False), [])
        self.cancel.assert_not_called()
        self.clock.assert_not_called()

    def test_breakout_has_broker_trigger_and_a_hard_entry_cap(self):
        self.signal["entry_type"] = "breakout"
        self.candidate["quote"]["price"] = 103
        self.paper([self.candidate])
        payload = self.submit.call_args.args[1]
        self.assertEqual((payload["type"], payload["stop_price"], payload["limit_price"]),
                         ("stop_limit", self.signal["entry"], self.signal["entry"]))
        self.assertEqual(payload["order_class"], "bracket")

    def test_rejection_does_not_prevent_other_symbols_and_duplicate_id_recovers(self):
        self.submit.side_effect = [broker.PaperAPIError("Invalid bracket", 422), self.order]
        self.paper([self.candidate_at("AAA"), self.candidate])
        self.assertEqual({r["symbol"]: r["state"] for r in self.executor.decisions},
                         {"AAA": "rejected", "TEST": "accepted"})
        self.lookup.side_effect = [None, self.order]
        self.submit.side_effect = broker.PaperAPIError("Duplicate client ID", 422)
        self.executor = execution.PaperExecutor()
        self.paper([self.candidate])
        self.assertEqual(self.executor.decisions[0]["broker_id"], self.order["id"])

    def test_prices_can_be_submitted_at_weekend_or_midweek_after_market_close(self):
        for stamp, close in (("2026-11-28T12:00:00-05:00", "2026-11-27T13:00:00-05:00"),
                             ("2026-12-02T18:00:00-05:00", "2026-12-02T16:00:00-05:00")):
            now = datetime.fromisoformat(stamp).timestamp()
            self.time.return_value = now
            self.clock.return_value.update(timestamp=stamp, is_open=False)
            self.executor = execution.PaperExecutor()
            rows = self.paper(
                [dict(self.candidate, checked=now, screened_at=now,
                      quote=dict(self.candidate["quote"], quote_time=int(datetime.fromisoformat(close).timestamp())))])
            self.assertEqual(rows[0]["state"], "submitted")

    def test_unavailable_screen_and_expired_fundamentals_do_not_enter(self):
        self.paper([self.candidate], allow_entries=False)
        self.paper([dict(self.candidate, screened_at=0)])
        self.paper([dict(self.candidate, checked=0)])
        self.paper([dict(self.candidate, market_cap=1)])
        self.submit.assert_not_called()

    def test_unsupported_asset_and_blocked_signal_do_not_enter(self):
        candidate = copy.deepcopy(self.candidate)
        candidate["evidence"]["events"][0]["blocked"] = "another order"
        self.paper([candidate])
        self.submit.assert_not_called()

    def test_stale_clock_and_previous_confirmation_week_do_not_enter(self):
        self.clock.return_value["timestamp"] = "2026-11-30T09:00:00-05:00"
        with self.assertRaisesRegex(alpaca.AlpacaError, "clock"):
            self.paper([self.candidate])
        later = datetime.fromisoformat("2026-12-07T10:00:00-05:00")
        self.clock.return_value["timestamp"] = later.isoformat()
        self.time.return_value = later.timestamp()
        self.paper([dict(self.candidate, checked=later.timestamp(), screened_at=later.timestamp())])
        self.submit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
