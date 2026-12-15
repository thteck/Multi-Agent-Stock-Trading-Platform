import unittest
from datetime import date
from decimal import Decimal

from learning_replay import FEATURES, Replay, sparse_sessions
from review_cases import demo_bars
from signal_selection import RULES
from strategy_review import ENTRY_RULES, PortfolioBacktest, backtest


def bar(day, opening=100, high=100, low=100, close=100, *, stop=None, pullback=False):
    row = dict(time=f"2025-04-{day:02d}", open=opening, high=high, low=low, close=close)
    if stop is not None:
        row.update(confirmed_stop=stop, confirmed_entry=100, confirmed_target=100 + 2 * (100 - stop),
                   confirmed_entry_type="pullback" if pullback else "breakout",
                   confirmed_entry_floor=95 if pullback else None, confirmed_reward_r=2,
                   confirmed_frame="weekly", confirmed_pattern="Bullish Pin")
    return row


def prepare(stocks, sparse=True):
    portfolio = PortfolioBacktest()
    for symbol, rows in stocks.items():
        for row in rows:
            portfolio.days.setdefault(row["time"], [])
        portfolio.add(symbol, {"sessions": sparse_sessions(rows) if sparse else rows})
    return portfolio


class LearningReplayTests(unittest.TestCase):
    def test_no_cost_policy_matches_existing_portfolio_for_all_modes(self):
        for mode in ENTRY_RULES:
            with self.subTest(mode=mode):
                stock = backtest(demo_bars(), date(2025, 3, 3), date(2025, 6, 1), mode,
                                 selection=RULES, include_sessions=True)
                stocks = dict.fromkeys(("ZZZ", "CCC", "BBB", "AAA"), stock["sessions"])
                original = prepare(stocks, sparse=False).replay()
                replay = Replay(prepare(stocks).days)
                days, values = zip(*original["equity_curve"])
                self.assertEqual(replay.dates, list(days))
                expected = dict(curve=list(map(float, values)), closed=len(original["history"]),
                                fills=len(original["history"]) + original["open_count"])
                self.assertEqual(replay.run(cost_bps=0), expected)
                self.assertEqual(replay.run(lambda _: (1, 2), 0), expected)
                ledger = replay.run(cost_bps=0, ledger=True)
                for key in ("equity_curve", "cash", "equity", "cash_skips", "open_count", "unrealised", "win_rate_pct"):
                    self.assertEqual(ledger[key], original[key])
                self.assertEqual(ledger["fees"], 0)
                self.assertEqual([{k: v for k, v in t.items() if k != "fees"} for t in ledger["history"]],
                                 original["history"])

    def test_ledger_matches_training_and_reconciles_open_and_closed_fees(self):
        replay = Replay(prepare({
            "BBB": [bar(1, stop=90), bar(2), bar(3, high=110, close=107)],
            "AAA": [bar(1, stop=90), bar(2, high=111, close=110), bar(3, high=115, close=115)],
            "CCC": [bar(4, stop=90)],
        }).days)

        def policy(features):
            return .5, 1.5

        fast = replay.run(policy, 10)
        ledger = replay.run(policy, 10, ledger=True)
        self.assertEqual([float(equity) for _, equity in ledger["equity_curve"]], fast["curve"])
        self.assertEqual((fast["fills"], fast["closed"]), (2, 1))
        trade, = ledger["history"]
        self.assertEqual((trade["symbol"], trade["sessions_held"], trade["target"]), ("AAA", 1, 115))
        self.assertEqual((trade["pnl"], trade["fees"], trade["realised_r"]),
                         (Decimal("739.25"), Decimal("10.75"), Decimal("1.5")))
        position = ledger["positions"]["BBB"]
        self.assertEqual((position["unrealised"], position["fees"], position["sessions_held"]), (345, 5, 1))
        self.assertEqual(ledger["pending"]["CCC"]["target"], 115)
        self.assertEqual(ledger["fees"], Decimal("15.75"))
        self.assertEqual(ledger["equity"], 100000 + trade["pnl"] + ledger["unrealised"])
        self.assertEqual(replay.run(policy, 10), fast)

    def test_ledger_distinguishes_skips_cancellations_and_unaffordable_fees(self):
        replay = Replay(prepare({
            "AAA": [bar(1, stop=90), bar(2, opening=89, low=89)],
            "BBB": [bar(1, stop=90, pullback=True)],
            "CCC": [bar(1, stop=99), bar(2)],
        }).days)
        ledger = replay.run(lambda x: (0 if x[FEATURES.index("pullback")] else 1, 2), 1, ledger=True)
        self.assertEqual(ledger["cash_skips"], 1)
        self.assertEqual(ledger["fees"], 0)
        self.assertEqual([(item["symbol"], item["reason"]) for item in ledger["blocked"]], [
            ("BBB", "Skipped by the backtesting policy"),
            ("AAA", "Opened at or below stop before entry"),
            ("CCC", "Insufficient cash for the full position and fees"),
        ])

    def test_commissions_funding_priority_and_deferred_sale_proceeds(self):
        a = [bar(1, stop=99), bar(2, high=102)]
        b = [bar(1, stop=99), bar(2, low=99)]
        replay = Replay(prepare({"ZZZ": b, "AAA": a}).days)
        self.assertEqual(replay.run(cost_bps=0), dict(curve=[100000, 102000], fills=1, closed=1))
        # Both orders need the full account before fees. No leverage or resizing.
        self.assertEqual(replay.run(cost_bps=1), dict(curve=[100000, 100000], fills=0, closed=0))
        rows = [bar(1, stop=90), bar(2, 100, 115, 95, 110), bar(3, 110, 125, 105, 120)]
        replay = Replay(prepare({"A": rows}).days)
        self.assertEqual(replay.run(cost_bps=10)["curve"], [100000, 100990, 101978])

    def test_priority_follows_signal_before_ticker(self):
        first = [bar(1, stop=99), bar(2, 99.5, 99.5, 99.5, 99.5), bar(3, high=102)]
        later = [bar(2, stop=99), bar(3, low=99)]
        replay = Replay(prepare({"AAA": later, "ZZZ": first}).days)
        self.assertEqual(replay.run(cost_bps=0), dict(curve=[100000, 100000, 102000], fills=1, closed=1))

    def test_target_applies_to_pending_cancellation_and_reprices_at_actual_fill(self):
        setup = bar(1, stop=90, pullback=True)
        fill = bar(3, 99, 113, 98, 112)
        replay = Replay(prepare({"A": [setup, bar(2, 118, 118, 110, 113), fill]}).days)
        self.assertEqual(replay.run(lambda _: (1, 1.5), 0)["fills"], 0)
        self.assertEqual(replay.run(lambda _: (1, 2.5), 0)["curve"][-1], 101444.44)
        replay = Replay(prepare({"A": [setup, fill]}).days)
        # 1.5R target at 112.50 instead of the planned 115. Half-risk gain is 750.
        self.assertEqual(replay.run(lambda _: (.5, 1.5), 0),
                         dict(curve=[100000, 100750], closed=1, fills=1))
        self.assertEqual(replay.run(lambda _: (0, 2), 0)["fills"], 0)
        self.assertEqual(replay.run(cost_bps=0)["curve"][-1], 101444.44)

    def test_features_only_use_setup_and_current_closing_portfolio(self):
        rows = [bar(1, stop=90), bar(2, 100, 105, 89, 100, stop=90, pullback=True)]
        other = [bar(1, stop=90), bar(2)]
        observations = []

        def policy(features):
            observations.append(features)
            return 1, 2

        def run(future):
            replay = Replay(prepare({"A": rows + [future], "B": other}).days)
            return replay.run(policy, 0)

        down = run(bar(3, low=89))
        up = run(bar(3, high=125))
        self.assertEqual(observations[:3], observations[3:])
        observation = dict(zip(FEATURES, observations[2], strict=True))
        self.assertEqual([observation[k] for k in FEATURES[:6]], [1, 1, 1, 1, 0, 0])
        self.assertEqual(observation["stop_distance"], 1)
        self.assertEqual(observation["close_location"], 11 / 16)
        self.assertAlmostEqual(observation["cash_fraction"], 89000 / 99000)
        self.assertAlmostEqual(observation["drawdown"], .05)
        self.assertEqual(down["curve"][:2], up["curve"][:2])
        self.assertLess(down["curve"][-1], up["curve"][-1])

    def test_sparse_keeps_overlap_and_intraday_pullback_until_proven_exit(self):
        rows = [bar(1), bar(2, stop=90, pullback=True), bar(3, 109, 130, 99, 105, stop=99),
                bar(4, 100, 120, 95, 110), bar(7, 115, 125, 110, 125),
                bar(8, 125, 130, 125, 130), bar(9)]
        self.assertEqual(list(sparse_sessions(rows)), rows[1:-1])
        replay = Replay(prepare({"A": rows}).days)
        self.assertEqual(replay.run(lambda _: (1, 3), 0)["curve"],
                         [100000, 100000, 100500, 101000, 102500, 103000, 103000])
        self.assertEqual(replay.run(lambda _: (1, 1), 0)["curve"],
                         [100000, 100000, 100500, 101000, 101000, 101000, 101000])

        def skip_pullback(features):
            return (0 if features[FEATURES.index("pullback")] else 1), 2

        self.assertEqual(replay.run(skip_pullback, 0)["curve"][-1], 99000)

    def test_stale_marks_and_cash_days_survive_missing_data(self):
        a = [bar(1, stop=90), bar(2, high=105, close=105), bar(10, high=125, close=125)]
        replay = Replay(prepare({"A": a, "B": [bar(3)]}).days)
        self.assertEqual(replay.run(cost_bps=0),
                         dict(curve=[100000, 100500, 100500, 100500], fills=1, closed=0))

    def test_invalid_actions_and_fees_cannot_breach_limits(self):
        replay = Replay(prepare({"A": [bar(1, stop=90)]}).days)
        for action in [(-1, 2), (1.1, 2), (1, .99), (1, 3.01), (1, float("nan"))]:
            with self.assertRaises(ValueError):
                replay.run(lambda _: action)
        for fee in [-1, float("inf"), 10000]:
            with self.assertRaises(ValueError):
                replay.run(cost_bps=fee)
