import json
import sys
import tempfile
import threading
import time
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import ibkr
from ibkr import Config, IBKRError, SnapshotCallbacks, fetch_snapshot, load_config, number, select_account, wait_for


def contract(**changes):
    fields = dict(conId=123, localSymbol="AAPL", symbol="AAPL", secType="STK", currency="USD")
    return SimpleNamespace(**(fields | changes))


def order(**changes):
    fields = dict(account="DU123", clientId=71, permId=9001, action="BUY", orderType="LMT",
                  totalQuantity=Decimal("1.125"), lmtPrice=123.45, auxPrice=sys.float_info.max)
    return SimpleNamespace(**(fields | changes))


class ConfigTests(unittest.TestCase):
    def test_blocks_live_ports_nonlocal_hosts_and_invalid_types(self):
        invalid = [dict(port=p) for p in (7496, 4001, 0, 65536, "7497", True)]
        invalid += [dict(host="192.168.1.2"), dict(client_id=0), dict(client_id=True),
                    dict(account="U123"), dict(account="UR123"), dict(account="DU"),
                    dict(account="DUR"), dict(account="DU123 extra"), dict(account=123)]
        invalid += [dict(timeout=t) for t in (0, 61, float("nan"), float("inf"), True, "10")]
        for fields in invalid:
            with self.subTest(fields=fields), self.assertRaises(IBKRError):
                Config(**fields)
        self.assertEqual(Config(port=4002, account="DU123").account, "DU123")
        self.assertEqual(Config(account="DUR123456").account, "DUR123456")

    def test_missing_config_uses_defaults_and_explicit_config_preserves_types(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ibkr.local.json"
            self.assertEqual(load_config(path), Config())
            path.write_text(json.dumps(dict(port=4002, client_id=72, account="DU123", timeout=2)), encoding="utf-8")
            self.assertEqual(load_config(path), Config(port=4002, client_id=72, account="DU123", timeout=2))
            for invalid in ('{"port": "7497"}', '{"password": "unused"}', '[]', '{'):
                path.write_text(invalid, encoding="utf-8")
                with self.subTest(invalid=invalid), self.assertRaises(IBKRError):
                    load_config(path)

    def test_account_selection_requires_unique_paper_or_explicit_match(self):
        self.assertEqual(select_account(["DU123", "DU123"]), "DU123")
        self.assertEqual(select_account(["DUR123456"]), "DUR123456")
        self.assertEqual(select_account(["DU123", "DU456"], "DU456"), "DU456")
        for accounts, selected in (([], ""), (["U123"], ""), (["DU123", "DU456"], ""),
                                   (["DU123", "U123"], ""), (["DU123"], "DU456"),
                                   (["U123"], "U123")):
            with self.subTest(accounts=accounts, selected=selected), self.assertRaises(IBKRError):
                select_account(accounts, selected)


class CallbackTests(unittest.TestCase):
    def setUp(self):
        self.client = SnapshotCallbacks()
        self.client.account = "DU123"

    def add_value(self):
        self.client.updateAccountValue("NetLiquidation", "100000.25", "USD", "DU123")

    def test_accounts_and_completion_filter_out_other_accounts(self):
        self.client.managedAccounts(" DU123, DU456,, ")
        self.assertEqual(self.client.accounts, ["DU123", "DU456"])
        self.assertTrue(self.client.accounts_ready.is_set())
        self.client.accountDownloadEnd("DU456")
        self.assertFalse(self.client.account_done.is_set())
        self.client.accountDownloadEnd("DU123")
        self.assertTrue(self.client.account_done.is_set())

    def test_values_preserve_each_currency_and_are_detached_from_callback_state(self):
        self.add_value()
        self.client.updateAccountValue("NetLiquidation", "132000.35", "SGD", "DU123")
        self.client.updateAccountValue("NetLiquidation", "999999", "USD", "DU456")
        self.client.updateAccountValue("Unsupported", "ignore", "USD", "DU123")
        self.client.updateAccountTime("18:01")
        snapshot = self.client.snapshot()
        self.assertEqual([(v["currency"], v["value"]) for v in snapshot["values"]],
                         [("SGD", "132000.35"), ("USD", "100000.25")])
        self.assertEqual(snapshot["account_time"], "18:01")
        snapshot["values"][0]["value"] = "changed"
        self.assertEqual(self.client.snapshot()["values"][0]["value"], "132000.35")

    def test_positions_preserve_fractional_quantity_and_filter_account(self):
        self.client.updatePortfolio(contract(), Decimal("1.123456789"), 200, 224.69, 190, 11.23, 0, "DU456")
        self.assertFalse(self.client.positions)
        self.client.updatePortfolio(contract(), Decimal("1.123456789"), 200, 224.69, 190, 11.23, 0, "DU123")
        position = self.client.positions[123]
        self.assertEqual(position["quantity"], "1.123456789")
        self.assertEqual(position["currency"], "USD")
        self.client.updatePortfolio(contract(), Decimal("0"), 0, 0, 0, 0, 0, "DU123")
        self.assertFalse(self.client.positions)

    def test_order_identity_account_filter_and_unset_prices(self):
        state = SimpleNamespace(status="Submitted")
        self.client.openOrder(5, contract(), order(account="U123"), state)
        self.assertFalse(self.client.orders)
        self.client.openOrder(5, contract(), order(), state)
        self.client.openOrder(5, contract(), order(clientId=72, permId=9002, orderType="STP", auxPrice=100), state)
        rows = list(self.client.orders.values())
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["quantity"], "1.125")
        self.assertEqual(rows[0]["limit_price"], "123.45")
        self.assertIsNone(rows[0]["stop_price"])
        self.assertEqual(rows[1]["stop_price"], "100")
        self.assertIsNone(rows[1]["limit_price"])
        self.assertIsNone(number(sys.float_info.max))
        self.assertIsNone(number(float("nan")))

    def test_incomplete_or_resetting_account_is_not_reported_as_valid(self):
        with self.assertRaisesRegex(IBKRError, "incomplete"):
            self.client.snapshot()
        self.add_value()
        self.client.updateAccountValue("AccountReady", "false", "", "DU123")
        with self.assertRaisesRegex(IBKRError, "AccountReady=false"):
            self.client.snapshot()
        self.client.updateAccountValue("AccountReady", "true", "", "DU123")
        self.assertEqual(self.client.snapshot()["account"], "DU123")

    def test_old_and_new_sdk_error_signatures_and_closing(self):
        for args in ((502, "Connection failed", ""), (1730000000000, 502, "Connection failed", "")):
            with self.subTest(args=args):
                client = SnapshotCallbacks()
                client.error(-1, *args)
                self.assertEqual(client.failure, "IBKR 502: Connection failed")
        self.client.error(-1, 2104, "Market data farm connected")
        self.assertIsNone(self.client.failure)
        self.client.connectionClosed()
        self.assertIn("closed", self.client.failure)
        self.client.failure = None
        self.client.closing = True
        self.client.connectionClosed()
        self.assertIsNone(self.client.failure)


class FakeClient(SnapshotCallbacks):
    """A broker session that supplies callbacks in response to read-only requests."""
    def __init__(self, accounts="DU123", handshake=True, failure=None, request_error=False,
                 unsubscribe_error=False, disconnect_error=False):
        super().__init__()
        self.available_accounts = accounts
        self.handshake = handshake
        self.connect_failure = failure
        self.request_error = request_error
        self.unsubscribe_error = unsubscribe_error
        self.disconnect_error = disconnect_error
        self.calls = []
        self.stopped = threading.Event()
        self.connected = False

    def connect(self, host, port, client_id):
        self.calls.append(("connect", host, port, client_id))
        if self.connect_failure:
            raise OSError(self.connect_failure)
        self.connected = True
        if self.handshake:
            self.nextValidId(100)
            self.managedAccounts(self.available_accounts)

    def run(self):
        self.stopped.wait(5)

    def isConnected(self):
        return self.connected

    def reqAccountUpdates(self, subscribe, account):
        self.calls.append(("account", subscribe, account))
        if not subscribe and self.unsubscribe_error:
            raise OSError("unsubscribe failed")
        if subscribe:
            if self.request_error:
                raise OSError("request failed")
            self.updateAccountValue("NetLiquidation", "12345.67", "USD", account)
            self.accountDownloadEnd(account)

    def reqAllOpenOrders(self):
        self.calls.append(("orders",))
        self.openOrderEnd()

    def disconnect(self):
        self.calls.append(("disconnect",))
        self.connected = False
        self.stopped.set()
        self.connectionClosed()
        if self.disconnect_error:
            raise OSError("disconnect failed")


class ConnectionTests(unittest.TestCase):
    def test_successful_handshake_requests_only_snapshot_data_and_disconnects(self):
        client = FakeClient()
        result = fetch_snapshot(Config(), lambda: client)
        self.assertEqual(result["account"], "DU123")
        self.assertEqual(client.calls, [("connect", "127.0.0.1", 7497, 71),
                                       ("account", True, "DU123"), ("orders",),
                                       ("account", False, "DU123"), ("disconnect",)])
        self.assertIsNone(client.failure)
        self.assertFalse(client.connected)

    def test_live_ambiguous_and_mismatched_accounts_disconnect_before_subscribing(self):
        for accounts, selected in (("U123", ""), ("DU123,DU456", ""), ("DU123", "DU456")):
            with self.subTest(accounts=accounts, selected=selected):
                client = FakeClient(accounts=accounts)
                with self.assertRaises(IBKRError):
                    fetch_snapshot(Config(account=selected), lambda: client)
                self.assertEqual([call[0] for call in client.calls], ["connect", "disconnect"])

    def test_request_exception_is_normalized_and_cleanup_does_not_mask_it(self):
        client = FakeClient(request_error=True, unsubscribe_error=True, disconnect_error=True)
        with self.assertRaisesRegex(IBKRError, "request failed"):
            fetch_snapshot(Config(), lambda: client)
        self.assertTrue(client.stopped.is_set())
        self.assertIn(("account", False, "DU123"), client.calls)

    def test_successful_snapshot_reports_cleanup_failures(self):
        client = FakeClient(unsubscribe_error=True, disconnect_error=True)
        result = fetch_snapshot(Config(), lambda: client)
        self.assertEqual(len(result["warnings"]), 2)
        self.assertTrue(client.stopped.is_set())

    def test_connect_and_factory_errors_are_actionable(self):
        client = FakeClient(failure="connection refused")
        with self.assertRaisesRegex(IBKRError, "connection refused"):
            fetch_snapshot(Config(), lambda: client)
        self.assertIn(("disconnect",), client.calls)
        with self.assertRaisesRegex(IBKRError, "initialise"):
            fetch_snapshot(Config(), Mock(side_effect=ValueError("bad SDK")))

    def test_handshake_timeout_is_bounded_and_disconnects(self):
        client = FakeClient(handshake=False)
        started = time.monotonic()
        with self.assertRaisesRegex(IBKRError, "TWS handshake"):
            fetch_snapshot(Config(timeout=1), lambda: client)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual([call[0] for call in client.calls], ["connect", "disconnect"])

    def test_wait_checks_failure_even_when_event_is_ready(self):
        client = SnapshotCallbacks()
        client.ready.set()
        client.fail("lost connection")
        with self.assertRaisesRegex(IBKRError, "lost connection"):
            wait_for(client, client.ready, time.monotonic() + 1, "handshake")
        client.failure = None
        with self.assertRaisesRegex(IBKRError, "Timed out"):
            wait_for(client, threading.Event(), time.monotonic() - 1, "account data")


class CacheTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(ibkr, "_cache", None))
        self.config = self.enterContext(patch("ibkr.load_config", return_value=Config()))
        self.clock = self.enterContext(patch("ibkr.time.monotonic", return_value=100))

    def test_cached_snapshot_is_copied_and_expiry_never_returns_stale_success(self):
        with patch("ibkr.fetch_snapshot", side_effect=[{"values": ["original"]}, IBKRError("offline")]) as fetch:
            first = ibkr.load_snapshot()
            first["values"].append("changed")
            self.assertEqual(ibkr.load_snapshot(), {"values": ["original"]})
            self.assertEqual(fetch.call_count, 1)
            self.clock.return_value = 131
            with self.assertRaisesRegex(IBKRError, "offline"):
                ibkr.load_snapshot()
            self.clock.return_value = 132
            with self.assertRaisesRegex(IBKRError, "offline"):
                ibkr.load_snapshot()
            self.assertEqual(fetch.call_count, 2)

    def test_config_change_invalidates_cached_account(self):
        with patch("ibkr.fetch_snapshot", side_effect=[{"account": "DU123"}, {"account": "DU456"}]) as fetch:
            self.assertEqual(ibkr.load_snapshot()["account"], "DU123")
            self.config.return_value = Config(account="DU456")
            self.assertEqual(ibkr.load_snapshot()["account"], "DU456")
            self.assertEqual(fetch.call_count, 2)

    def test_cached_failure_retries_after_short_expiry(self):
        with patch("ibkr.fetch_snapshot", side_effect=[IBKRError("offline"), {"account": "DU123"}]) as fetch:
            with self.assertRaises(IBKRError):
                ibkr.load_snapshot()
            self.clock.return_value = 106
            self.assertEqual(ibkr.load_snapshot()["account"], "DU123")
            self.assertEqual(fetch.call_count, 2)


if __name__ == "__main__":
    unittest.main()
