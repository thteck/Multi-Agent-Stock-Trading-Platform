import unittest
from io import BytesIO
from unittest.mock import Mock, patch

from ibkr import IBKRError
from ibkr_dashboard import ibkr_overview


class IBKRDashboardTests(unittest.TestCase):
    def snapshot(self, **changes):
        result = dict(account="DU123456", fetched_at="2026-11-28T01:23:45+00:00",
                      account_time="01:23", warnings=[],
                      values=[dict(tag="NetLiquidation", value="100000.12", currency="USD"),
                              dict(tag="CashBalance", value="25000.00", currency="SGD")],
                      positions=[dict(symbol="AAPL", security_type="STK", currency="USD",
                                      quantity="2", average_cost="200.50", market_price="210.25",
                                      market_value="420.50", unrealised_pnl="19.50", realised_pnl=None)],
                      orders=[dict(order_id=15, symbol="MSFT", security_type="STK", currency="USD",
                                   side="BUY", order_type="LMT", quantity="1", limit_price="450.00",
                                   stop_price=None, status="Submitted")])
        result.update(changes)
        return result

    def render(self, **changes):
        with patch("ibkr_dashboard.load_snapshot", return_value=self.snapshot(**changes)) as load:
            result = ibkr_overview()
        load.assert_called_once_with()
        return result

    def test_shows_broker_snapshot_with_currencies_and_no_replay_valuation(self):
        body = self.render()
        for value in ("DU123456", "2026-11-28T01:23:45+00:00", "01:23", "100000.12",
                      "25000.00", "USD", "SGD", "AAPL", "MSFT", "Submitted", "450.00"):
            self.assertIn(value, body)
        self.assertIn("<td>—</td>", body)
        self.assertIn("point-in-time snapshot", body)
        self.assertIn("separate simulated ledger", body)
        self.assertIn("does not submit orders", body)
        self.assertNotIn("125000.12", body)
        self.assertNotIn("Starting equity", body)

    def test_empty_broker_account_is_reported_explicitly(self):
        body = self.render(values=[], positions=[], orders=[])
        self.assertIn("No balance values were returned", body)
        self.assertIn("No open positions were returned", body)
        self.assertIn("No open orders were returned", body)
        self.assertNotIn("100,000", body)

    def test_escapes_broker_identity_values_positions_orders_and_notices(self):
        unsafe = '<script>alert("broker")</script>'
        body = self.render(account=unsafe, fetched_at=unsafe, account_time=unsafe,
                           values=[dict(tag=unsafe, value=unsafe, currency=unsafe)],
                           positions=[dict(symbol=unsafe)], orders=[dict(status=unsafe)], warnings=[unsafe])
        self.assertNotIn("<script>", body)
        self.assertEqual(body.count("&lt;script&gt;"), 9)
        self.assertIn("Broker notices", body)

    def test_connection_error_is_escaped_and_has_setup_guidance(self):
        with patch("ibkr_dashboard.load_snapshot", side_effect=IBKRError("No <paper> account")):
            body = ibkr_overview()
        self.assertIn("IBKR snapshot unavailable", body)
        self.assertIn("No &lt;paper&gt; account", body)
        self.assertIn("No current broker snapshot", body)
        self.assertIn("Paper Trading", body)
        self.assertIn("Read-Only API", body)
        self.assertIn("127.0.0.1:7497", body)
        self.assertIn("ibkr.local.json", body)
        self.assertNotIn("Broker positions", body)

    def test_http_route_reads_broker_without_loading_local_replay(self):
        from dashboard import Handler

        connection = Mock()
        connection.makefile.return_value = BytesIO(b"GET /ibkr HTTP/1.0\r\n\r\n")
        response = bytearray()
        connection.sendall.side_effect = response.extend
        with patch("ibkr_dashboard.load_snapshot", return_value=self.snapshot()), \
                patch("dashboard.load_account", side_effect=AssertionError("Replay was read")), \
                patch.object(Handler, "log_message"):
            Handler(connection, ("127.0.0.1", 0), None)
        headers, body = response.decode().split("\r\n\r\n", 1)
        self.assertIn("200 OK", headers)
        self.assertIn("Cache-Control: no-store", headers)
        self.assertIn('href="/ibkr" aria-current="page"', body)
        self.assertIn("DU123456", body)
        self.assertIn('http-equiv="refresh" content="60"', body)


if __name__ == "__main__":
    unittest.main()
