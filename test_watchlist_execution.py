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
        self.enterContext(patch.dict("os.environ", DR1_SIGNAL_MODE="rules", DR1_MAX_ENTRY_GAP_PCT="1"))
        self.now = datetime.fromisoformat("2026-11-30T10:00:00-05:00")
        self.enterContext(patch("watchlist_execution.time.time", return_value=self.now.timestamp()))
        stamp = int(datetime(2026, 11, 27, 14, 30, tzinfo=timezone.utc).timestamp())
        bars = [[stamp-(6-i)*86400, lo, hi, op, cl, 200000]
                for i, (op, hi, lo, cl) in enumerate(FIXTURE[:7])]
        _, _, raw = evaluate(bars, stamp+86400)
        self.signal = dict(json.loads(raw), strategy=STRATEGY, liquidity_sessions=20,
                           average_dollar_volume=20_000_000)
        self.candidate = dict(symbol="TEST", bar=stamp, evidence=self.signal, market_cap=3e9,
                              last_price=104, screened_at=self.now.timestamp(), checked=self.now.timestamp())
        self.account = dict(id="paper-account", status="ACTIVE", currency="USD", equity="100000", cash="100000",
                            buying_power="200000", trading_blocked=False, account_blocked=False)
        self.snapshot = dict(account=self.account, positions=[], orders=[])
        self.observation = dict(price=Decimal("103"), open=Decimal("103"), low=Decimal("102.90"), high=Decimal("104"))
        self.client_id = execution.identifier(self.account["id"], "TEST", stamp)
        self.order = dict(id="00000000-0000-0000-0000-000000000001", client_order_id=self.client_id,
                          symbol="TEST", side="buy", order_class="bracket", status="accepted", filled_qty="0",
                          submitted_at=self.now.isoformat(), limit_price="103.33", legs=[
                              dict(side="sell", type="stop", stop_price="100.00"),
                              dict(side="sell", type="limit", limit_price="109.99")])
        self.enterContext(patch("watchlist_execution.alpaca.credentials", return_value=("key", "secret")))
        self.fetch = self.enterContext(patch("watchlist_execution.alpaca.fetch_snapshot", return_value=self.snapshot))
        self.clock = self.enterContext(patch("watchlist_execution.broker.clock", return_value=dict(
            timestamp=self.now.isoformat(), is_open=True, next_close="2026-11-30T16:00:00-05:00")))
        self.enterContext(patch("watchlist_execution.broker.calendar", return_value=[
            dict(date="2026-11-27"), dict(date="2026-11-30")]))
        self.enterContext(patch("watchlist_execution.broker.asset", return_value=dict(status="active", tradable=True, **{"class": "us_equity"})))
        self.lookup = self.enterContext(patch("watchlist_execution.broker.by_client_id", return_value=None))
        self.quote = self.enterContext(patch("watchlist_execution.market_observation", return_value=self.observation))
        self.submit = self.enterContext(patch("watchlist_execution.broker.submit", return_value=self.order))
        self.cancel = self.enterContext(patch("watchlist_execution.broker.cancel"))
        self.nested = self.enterContext(patch("watchlist_execution.broker._request", return_value=self.order))
        self.executor = execution.PaperExecutor()

    def test_bracket_uses_existing_risk_limits_without_database(self):
        with patch("sqlite3.connect", side_effect=AssertionError("Database used")):
            self.assertIn("submitted 1", self.executor.execute([self.candidate]))
        payload = self.submit.call_args.args[1]
        self.assertEqual((payload["qty"], payload["limit_price"], payload["time_in_force"]), ("96", "103.33", "gtc"))
        self.assertEqual(payload["stop_loss"], {"stop_price": "100.00"})
        self.assertEqual(payload["take_profit"], {"limit_price": "109.99"})

    def test_restart_recovers_closed_order_without_resubmission(self):
        self.lookup.return_value = dict(self.order, status="canceled")
        self.assertIn("submitted 0", execution.PaperExecutor().execute([self.candidate]))
        self.submit.assert_not_called()

    def test_snapshot_lag_does_not_release_earlier_cash_reservations(self):
        self.account["cash"] = "11000"
        self.submit.side_effect = lambda keys, payload: dict(self.order, client_order_id=payload["client_order_id"],
                                                            symbol=payload["symbol"])
        self.executor.execute([dict(self.candidate, symbol=symbol) for symbol in ("AAA", "BBB", "CCC")])
        self.assertEqual([call.args[1]["qty"] for call in self.submit.call_args_list], ["96", "10"])
        self.assertEqual(self.executor.decisions[-1]["state"], "waiting")

    def test_ambiguous_post_never_repeats_and_blocks_other_entries(self):
        self.submit.side_effect = broker.PaperAPIError("timeout")
        self.assertIn("unknown", self.executor.execute([self.candidate]))
        self.assertIn("unknown", self.executor.execute([self.candidate, dict(self.candidate, symbol="NEXT")]))
        self.submit.assert_called_once()
        self.lookup.return_value = self.order
        self.executor.execute([self.candidate])
        self.submit.assert_called_once()

    def test_gap_invalidation_reconstructed_after_restart_and_recovery(self):
        self.observation.update(price=Decimal("103"), high=Decimal("106"))
        for executor in (self.executor, execution.PaperExecutor()):
            executor.execute([self.candidate])
            self.assertEqual(executor.decisions[0]["state"], "invalidated")
        self.submit.assert_not_called()

    def test_old_open_unfilled_parent_is_canceled_after_restart(self):
        self.snapshot["orders"] = [dict(self.order, submitted_at="2026-11-27T10:00:00-05:00")]
        self.lookup.return_value = self.snapshot["orders"][0]
        self.executor.execute([], allow_entries=False)
        self.cancel.assert_called_once_with(("key", "secret"), self.order["id"])

    def test_open_unfilled_parent_restored_from_broker_legs(self):
        self.snapshot["orders"] = [self.order]
        self.executor.execute([], allow_entries=False)
        self.nested.assert_called_once_with("/v2/orders/" + self.order["id"] + "?nested=true", ("key", "secret"))
        self.cancel.assert_not_called()
        self.observation["high"] = Decimal("106")
        self.lookup.return_value = self.order
        self.executor.execute([], allow_entries=False)
        self.cancel.assert_called_once()

    def test_partial_and_filled_parents_and_exit_legs_keep_protection(self):
        self.clock.return_value["is_open"] = False
        for order in (dict(self.order, filled_qty="1", status="partially_filled"),
                      dict(self.order, filled_qty="96", status="filled"),
                      dict(self.order, side="sell")):
            self.snapshot["orders"] = [order]
            execution.PaperExecutor().execute([])
        self.cancel.assert_not_called()

    def test_fill_during_nested_lookup_prevents_cancel(self):
        self.snapshot["orders"] = [self.order]
        self.nested.return_value = dict(self.order, filled_qty="1", status="partially_filled")
        self.observation["high"] = Decimal("200")
        self.executor.execute([])
        self.cancel.assert_not_called()

    def test_missing_monitor_data_cancels_unfilled_parent(self):
        self.snapshot["orders"] = [self.order]
        self.lookup.return_value = self.order
        self.quote.side_effect = alpaca.AlpacaError("offline")
        self.executor.execute([], allow_entries=False)
        self.cancel.assert_called_once()

    def test_session_end_rechecks_fill_before_cancellation(self):
        self.snapshot["orders"] = [self.order]
        self.clock.return_value["is_open"] = False
        self.lookup.return_value = dict(self.order, filled_qty="1", status="partially_filled")
        self.executor.execute([])
        self.cancel.assert_not_called()

    def test_missing_cancel_lookup_pauses_entries_without_cancelling(self):
        self.snapshot["orders"] = [self.order]
        self.clock.return_value["is_open"] = False
        self.assertIn("unknown", self.executor.execute([self.candidate]))
        self.submit.assert_not_called()
        self.cancel.assert_not_called()

    def test_unavailable_screen_and_expired_fundamentals_do_not_enter(self):
        self.executor.execute([self.candidate], allow_entries=False)
        self.executor.execute([dict(self.candidate, screened_at=0)])
        self.executor.execute([dict(self.candidate, checked=0)])
        self.executor.execute([dict(self.candidate, market_cap=1)])
        self.submit.assert_not_called()

    def test_unsupported_asset_and_blocked_signal_do_not_enter(self):
        candidate = copy.deepcopy(self.candidate)
        candidate["evidence"]["events"][0]["blocked"] = "another order"
        self.executor.execute([candidate])
        self.submit.assert_not_called()

    def test_stale_clock_and_last_minute_do_not_enter(self):
        self.clock.return_value["timestamp"] = "2026-11-30T09:00:00-05:00"
        with self.assertRaisesRegex(alpaca.AlpacaError, "clock"):
            self.executor.execute([self.candidate])
        self.clock.return_value["timestamp"] = self.now.isoformat()
        self.clock.return_value["next_close"] = "2026-11-30T10:00:30-05:00"
        self.assertIn("one minute", self.executor.execute([self.candidate]))
        self.submit.assert_not_called()


if __name__ == "__main__":
    unittest.main()
