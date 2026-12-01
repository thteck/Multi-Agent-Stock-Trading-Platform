import unittest
from decimal import Decimal

from trade_journal import broker_journal, broker_open_risk


def fill(day, side, qty, price, symbol="AAPL"):
    return dict(id=f"{symbol}-{day}", symbol=symbol, transaction_time=f"2026-11-{day:02d}T13:00:00Z",
                side=side, qty=str(qty), price=str(price))


def journal(*fills, positions=(), closed_orders=(), token=None, next_token=None):
    history = dict(fills=list(reversed(fills)), closed_orders=closed_orders, next_fill_token=next_token)
    return broker_journal(history, dict(positions=positions, orders=[]), token)


class BrokerJournalTests(unittest.TestCase):
    def test_weighted_partial_fills_and_signed_reversal(self):
        trades = journal(fill(1, "buy", ".25", 10), fill(2, "buy", ".75", 14),
                         fill(3, "sell", ".5", 17), fill(4, "sell", "2.5", 15),
                         fill(5, "buy", 2, 14))
        self.assertEqual([(t["direction"], t["qty"], t["entry"], t["exit"], t["pnl"], t["duration"])
                          for t in trades], [("Long", 1, 13, 16, 3, 3), ("Short", 2, 15, 14, 2, 1)])
        self.assertIsNone(trades[0]["r"])
        self.assertIsNone(trades[0]["open_comm"])

    def test_newest_page_with_existing_inventory_at_both_ends(self):
        # Starts long two shares, closes those, completes a short and opens a new long.
        trades = journal(fill(1, "sell", 2, 8), fill(2, "sell", 1, 11),
                         fill(3, "buy", 1, 10), fill(4, "buy", 3, 12),
                         positions=[dict(symbol="AAPL", side="long", qty="3")], next_token="older")
        self.assertEqual([(t["direction"], t["pnl"]) for t in trades], [("Short", 1)])

    def test_oldest_and_unanchored_middle_pages(self):
        pair = [fill(1, "buy", 1, 8), fill(3, "sell", 1, 9)]
        self.assertEqual(len(journal(*pair, token="newer")), 1)
        self.assertEqual(journal(*pair, token="newer", next_token="older"), [])

    def test_invalid_unreconciled_and_non_equity_symbols_are_excluded(self):
        pair = [fill(1, "buy", 1, 8), fill(3, "sell", 1, 9)]
        self.assertEqual(journal(*pair, positions=[dict(symbol="AAPL", qty=1, side="long")]), [])
        self.assertEqual(journal(*pair, closed_orders=[dict(symbol="AAPL", asset_class="us_option")]), [])
        self.assertEqual(journal(*pair, fill(4, "buy", 1, "NaN")), [])
        self.assertEqual(journal(*pair, dict(pair[0], price="16")), [])
        self.assertEqual(len(journal(*pair, pair[0])), 1)
        unaffected = [fill(1, "buy", 1, 10, "MSFT"), fill(2, "sell", 1, 10, "MSFT")]
        self.assertEqual([t["symbol"] for t in journal(*pair, fill(4, "sell", 1, "?"), *unaffected)], ["MSFT"])

    def test_market_position_snapshot_older_than_execution(self):
        history = dict(closed_orders=[], fills=[fill(2, "sell", 1, 11), fill(1, "buy", 1, 10)])
        snapshot = dict(orders=[], positions=[], fetched_at="2026-11-02T12:58:00Z")
        self.assertEqual(broker_journal(history, snapshot), [])


class OpenRiskTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = dict(account={"equity": "1000"}, positions=[
            dict(symbol="AAPL", side="long", qty="1.25", avg_entry_price="100"),
            dict(symbol="IBM", side="short", qty="-1", avg_entry_price="70")], orders=[
            dict(symbol="AAPL", side="sell", type="stop", stop_price="95", qty="1.25", filled_qty="0", status="new"),
            dict(symbol="IBM", side="buy", type="stop", stop_price="73", qty="2", filled_qty="1",
                 status="partially_filled")])

    def test_risk_uses_remaining_protected_quantity_and_floors_locked_in_gains(self):
        self.assertEqual(broker_open_risk(self.snapshot), Decimal(".925"))
        self.snapshot["orders"][0]["stop_price"] = "105"
        self.assertEqual(broker_open_risk(self.snapshot), Decimal(".3"))
        self.snapshot["positions"] = []
        self.assertEqual(broker_open_risk(self.snapshot), 0)

    def test_unprotected_or_ambiguous_quantity_has_no_open_risk_estimate(self):
        for change in (dict(qty="1"), dict(status="held"), dict(type="limit")):
            orders = [dict(self.snapshot["orders"][0], **change), self.snapshot["orders"][1]]
            self.assertIsNone(broker_open_risk(dict(self.snapshot, orders=orders)))
        self.assertIsNone(broker_open_risk(dict(self.snapshot, orders_truncated=True)))
