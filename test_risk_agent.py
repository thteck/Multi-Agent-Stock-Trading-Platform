import json
import unittest
from decimal import Decimal

from alpaca import AlpacaError
from risk_agent import RiskAgent, whole_share_quantity


class RiskAgentTests(unittest.TestCase):
    def setUp(self):
        self.account = dict(equity="100000", cash="100000", buying_power="200000")

    def test_risk_unit_is_fixed_across_equity_changes(self):
        for equity in ("95000", "100000", "124000"):
            with self.subTest(equity=equity):
                agent = RiskAgent(dict(self.account, equity=equity), [], [])
                size = agent.size_position("ABC", "70", "60")
                self.assertEqual((size["risk_budget"], size["risk_per_share"], Decimal(size["model_qty"])),
                                 ("1000.00", "10.00", 100))
                self.assertEqual((size["qty"], size["notional"], size["stop_risk"], size["target_gain"]),
                                 (100, "7000.00", "1000.00", "2000.00"))

    def test_quantity_rounds_down_only_once_without_a_position_value_cap(self):
        cases = [
            ("100", "70.01", 33, "3300.00", "989.67"),
            ("100", "99", 1000, "100000.00", "1000.00"),
            ("103.33", "100", 300, "30999.00", "999.00"),
        ]
        for entry, stop, qty, notional, stop_risk in cases:
            with self.subTest(entry=entry, stop=stop):
                agent = RiskAgent(self.account, [], [])
                size = agent.size_position("ABC", entry, stop)
                self.assertEqual((size["qty"], size["notional"], size["stop_risk"]), (qty, notional, stop_risk))
                self.assertEqual(Decimal(size["model_qty"]), 1000 / (Decimal(entry) - Decimal(stop)))
                self.assertEqual(Decimal(size["target_gain"]), 2 * Decimal(stop_risk))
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
        size = agent.size_position("CLOSED", "100", "90")
        self.assertEqual((size["qty"], size["remaining_trades"], size["remaining_trades_after"]), (100, 1, 0))

    def test_full_means_five_distinct_holdings_not_four_and_an_open_order(self):
        positions = [dict(symbol=s, qty="1") for s in "ABCD"] + [dict(symbol="E", qty="0")]
        orders = [dict(symbol=s, side="sell") for s in "ABCD"]
        entry = dict(symbol="BRK.B", side="buy", qty="10", filled_qty="0", limit_price="100")
        for reported, pending in [([entry], []), ([], [entry]), ([entry], [dict(entry, symbol="BRK-B")])]:
            risk = RiskAgent(self.account, positions, orders + reported, unreported=pending)
            decision = risk.size_position("NEW", 100, 90)
            self.assertEqual((decision["held_count"], decision["reserved_count"], decision["free_slots"]),
                             (4, 1, 0))
            self.assertEqual(decision["reserved_symbols"], ["BRK-B"])
            self.assertEqual((decision["code"], decision["qty"]), ("slots_reserved", 0))
        positions.append(dict(symbol="BRK-B", qty="2"))
        orders.append(dict(entry, filled_qty="2"))
        decision = RiskAgent(self.account, positions, orders).size_position("NEW", 100, 90)
        self.assertEqual((decision["held_count"], decision["reserved_count"], decision["code"]),
                         (5, 0, "portfolio_full"))

    def test_partial_open_and_unreported_buys_are_reserved_once_from_each_balance(self):
        # The broker has already deducted the reported buy from buying power.
        orders = [dict(symbol="A", side="buy", qty="10", filled_qty="4", limit_price="10")]
        unreported = [dict(symbol="B", side="buy", qty="3", filled_qty="1", limit_price="15")]
        # $10,000 needed. Reserve $60 against cash and $30 against both balances.
        for cash, buying_power, expected in [("10090", "10030", 1000), ("10089.99", "10030", 0),
                                             ("10090", "10029.99", 0)]:
            with self.subTest(cash=cash, buying_power=buying_power):
                account = dict(self.account, cash=cash, buying_power=buying_power)
                agent = RiskAgent(account, [], orders, unreported=unreported)
                self.assertEqual(agent.size_position("C", "10", "9")["qty"], expected)

    def test_whole_share_cost_is_all_or_nothing(self):
        for key in ("cash", "buying_power"):
            for funds, expected in [("30999", 300), ("30998.99", 0)]:
                with self.subTest(key=key, funds=funds):
                    agent = RiskAgent(dict(self.account, **{key: funds}), [], [])
                    size = agent.size_position("ABC", "103.33", "100")
                    self.assertEqual(size["qty"], expected)
                    self.assertEqual(size["remaining_trades_after"], 4 if expected else 5)
                    if not expected:
                        self.assertEqual((size["code"], size["target_gain"]), ("insufficient_funds", "0.00"))
        size = RiskAgent(self.account, [], []).size_position("ABC", "1400", "399")
        self.assertEqual((size["code"], size["qty"]), ("risk_limit", 0))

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
