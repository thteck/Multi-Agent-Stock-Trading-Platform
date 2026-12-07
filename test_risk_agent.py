import json
import unittest
from decimal import Decimal

from alpaca import AlpacaError
from risk_agent import RiskAgent, whole_share_quantity


class RiskAgentTests(unittest.TestCase):
    def setUp(self):
        self.account = dict(equity="100000", cash="100000", buying_power="200000")

    def test_quantity_respects_stop_risk_position_value_cash_and_buying_power(self):
        cases = [
            ("70.01", {}, 33, "3300.00", "989.67"),             # stop risk
            ("99", {}, 100, "10000.00", "100.00"),             # position value
            ("99", {"cash": "299.99"}, 2, "200.00", "2.00"),
            ("99", {"buying_power": "199.99"}, 1, "100.00", "1.00"),
        ]
        for stop, changes, qty, notional, stop_risk in cases:
            with self.subTest(stop=stop, changes=changes):
                agent = RiskAgent(dict(self.account, **changes), [], [])
                size = agent.size_position("ABC", "100", stop)
                self.assertEqual((size["qty"], size["notional"], size["stop_risk"]), (qty, notional, stop_risk))
                self.assertEqual((size["remaining_trades"], size["remaining_trades_after"]), (5, 4))
                self.assertEqual(agent.trade_capacity(), 5)  # Sizing a proposal doesn't reserve a slot.
                self.assertEqual(json.loads(json.dumps(size)), size)

    def test_deduplicates_symbols_and_applies_the_remaining_submission_quota(self):
        holdings = [dict(symbol="BRK.B", qty="-1"), dict(symbol="CLOSED", qty="0")]
        orders = [dict(symbol="BRK.B", side="sell"), dict(symbol="XYZ", side="sell")]
        unreported = [dict(symbol="XYZ", side="buy", qty="1", limit_price="10")]
        agent = RiskAgent(self.account, holdings, orders, unreported=unreported, orders_left=1)
        self.assertEqual((agent.free_slots, agent.trade_capacity()), (3, 1))
        for symbol in ("BRK-B", "BRK.B", "brk.b", "XYZ"):
            decision = agent.size_position(symbol, "100", "99")
            self.assertEqual((decision["code"], decision["qty"], decision["remaining_trades_after"]),
                             ("duplicate_symbol", 0, 1))
        size = agent.size_position("CLOSED", "100", "99")
        self.assertEqual((size["qty"], size["remaining_trades"], size["remaining_trades_after"]), (100, 1, 0))

    def test_partial_open_and_unreported_buys_are_reserved_once_from_each_balance(self):
        # The broker has already deducted the reported buy from buying power.
        orders = [dict(symbol="A", side="buy", qty="10", filled_qty="4", limit_price="10")]
        unreported = [dict(symbol="B", side="buy", qty="3", filled_qty="1", limit_price="15")]
        for cash, buying_power, expected in [("500", "200", 17), ("180", "400", 9)]:
            with self.subTest(cash=cash):
                account = dict(self.account, cash=cash, buying_power=buying_power)
                agent = RiskAgent(account, [], orders, unreported=unreported)
                self.assertEqual(agent.size_position("C", "10", "9")["qty"], expected)

    def test_blocked_proposals_cannot_consume_a_slot_or_generate_a_buy_amount(self):
        full = [dict(symbol=symbol, qty="1") for symbol in "ABCDEF"]
        cases = [
            (RiskAgent(self.account, full, []), "portfolio_full", 0),
            (RiskAgent(self.account, [], [], orders_left=0), "pass_limit", 0),
            (RiskAgent(dict(self.account, cash="99.99"), [], []), "insufficient_funds", 5),
            (RiskAgent(self.account, [], [dict(symbol="B", side="buy", qty="1")]), "uncapped_buy", 4),
            (RiskAgent(self.account, [], [], unreported=[dict(symbol="B", side="buy", qty=None)]), "uncapped_buy", 4),
        ]
        for agent, code, remaining in cases:
            with self.subTest(code=code):
                size = agent.size_position("NEW", "100", "99")
                self.assertEqual((size["code"], size["qty"], size["notional"], size["stop_risk"]),
                                 (code, 0, "0.00", "0.00"))
                self.assertEqual((size["remaining_trades"], size["remaining_trades_after"]), (remaining, remaining))

    def test_invalid_prices_and_unavailable_balances_cannot_approve_a_buy(self):
        agent = RiskAgent(self.account, [], [])
        for entry, stop in [("100", "100"), ("0", "5"), ("100", "-1")]:
            self.assertEqual(agent.size_position("ABC", entry, stop)["code"], "invalid_prices")
        for key in self.account:
            with self.subTest(key=key), self.assertRaises(AlpacaError):
                RiskAgent(dict(self.account, **{key: "NaN"}), [], []).size_position("ABC", "100", "99")

    def test_incomplete_or_inconsistent_reservations_cannot_approve_a_buy(self):
        order = dict(symbol="OTHER", side="buy", qty="10", filled_qty="0", limit_price="10")
        for invalid in ({"qty": "-1"}, {"qty": "0"}, {"filled_qty": "-1"}, {"filled_qty": "11"},
                        {"limit_price": "Infinity"}, {"side": None}, {"symbol": None}):
            with self.subTest(invalid=invalid), self.assertRaises(AlpacaError):
                RiskAgent(self.account, [], [dict(order, **invalid)]).size_position("ABC", "100", "99")

    def test_remaining_order_quota_is_a_nonnegative_whole_number(self):
        for quota in (-1, 1.5, True, "3"):
            with self.subTest(quota=quota), self.assertRaises(ValueError):
                RiskAgent(self.account, [], [], orders_left=quota)

    def test_replay_sizing_uses_cash_and_risk_at_the_actual_fill(self):
        self.assertEqual(whole_share_quantity(*map(Decimal, ("100000", "100000", "100", "99"))), 1000)
        self.assertEqual(whole_share_quantity(*map(Decimal, ("100000", "100000", "98", "99"))), 0)
