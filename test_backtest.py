import re
import unittest
from datetime import date, timedelta
from decimal import Decimal
from html import unescape
from io import BytesIO
from math import sqrt
from unittest.mock import Mock, patch

from alpaca import AlpacaError
from dashboard import DashboardServer, Handler
from paper import STARTING_CASH
from review_cases import demo_bars
from signal_selection import RULES
from strategy_review import ENTRY_RULES, backtest, portfolio_backtest


class BacktestTests(unittest.TestCase):
    def setUp(self):
        self.bars = demo_bars()
        self.signal = date(2025, 5, 6)

    def run_window(self, start, end):
        return backtest(self.bars, start, end, selection=RULES)

    def test_open_position_daily_marks_and_sharpe_include_cash_session(self):
        result = self.run_window(self.signal, date(2025, 5, 8))
        self.assertEqual(result["history"], [])
        self.assertEqual(result["open_count"], 1)
        self.assertEqual(result["equity_curve"], [
            ("2025-05-06", 100000), ("2025-05-07", 100051), ("2025-05-08", 100501)])
        self.assertEqual(result["roi"], Decimal("0.00501"))
        returns = [0, 51 / 100000, 450 / 100051]
        average = sum(returns) / 3
        sample_sd = sqrt(sum((r - average) ** 2 for r in returns) / 2)
        self.assertAlmostEqual(float(result["sharpe"]), sqrt(252) * average / sample_sd)

    def test_no_orders_or_capital_carried_in_from_warmup(self):
        for start in (date(2025, 5, 7), date(2025, 5, 8)):
            with self.subTest(start=start):
                result = self.run_window(start, date(2025, 5, 9))
                self.assertEqual((result["history"], result["open_count"], result["pending"]), ([], 0, None))
                self.assertTrue(all(equity == STARTING_CASH for _, equity in result["equity_curve"]))
                self.assertEqual(result["roi"], 0)
                self.assertIsNone(result["sharpe"])

    def test_both_exits_touched_on_entry_day_preserves_stop_priority(self):
        stamp = self.bars[47][0]
        self.bars[47] = (stamp, 99, 111, 104, 105, 1000)
        result = self.run_window(self.signal, date(2025, 5, 7))
        trade, = result["history"]
        self.assertEqual((trade["reason"], trade["pnl"]), ("stop", -999))
        self.assertEqual(result["roi"], Decimal("-0.00999"))
        self.assertAlmostEqual(float(result["sharpe"]), -sqrt(126))

    def test_one_session_and_empty_window(self):
        result = self.run_window(self.signal, self.signal)
        self.assertIsNotNone(result["pending"])
        self.assertIsNone(result["sharpe"])
        self.assertEqual(result["equity_curve"], [(self.signal.isoformat(), STARTING_CASH)])
        with self.assertRaisesRegex(ValueError, "No completed trading sessions"):
            self.run_window(date(2025, 5, 10), date(2025, 5, 11))

    def test_watchlist_uses_shared_cash_and_one_return_per_day(self):
        stock = backtest(self.bars, self.signal, date(2025, 5, 9), selection=RULES, include_sessions=True)
        result = portfolio_backtest(dict.fromkeys(["ZZZ", "CCC", "BBB", "AAA"], stock))
        # All four trigger together. Only 67 shares of the final stock fit in the account.
        self.assertEqual([(t["symbol"], t["qty"]) for t in result["history"]],
                         [("AAA", 300), ("BBB", 300), ("CCC", 300), ("ZZZ", 67)])
        self.assertEqual(result["equity_curve"], [
            ("2025-05-06", 100000), ("2025-05-07", Decimal("100164.39")),
            ("2025-05-08", Decimal("101614.89")), ("2025-05-09", Decimal("106440.22"))])
        self.assertEqual(result["roi"], Decimal("0.0644022"))
        self.assertAlmostEqual(float(result["sharpe"]), 11.46018134)
        self.assertEqual(stock["equity"], 101998)

    def test_one_member_matches_single_stock_for_every_rule(self):
        for mode in ENTRY_RULES:
            with self.subTest(mode=mode):
                stock = backtest(self.bars, self.signal, date(2025, 5, 8), mode,
                                 selection=RULES, include_sessions=True)
                result = portfolio_backtest({"AAA": stock})
                for key in ("equity_curve", "open_count", "unrealised", "roi", "sharpe"):
                    self.assertEqual(result[key], stock[key])

    def test_different_calendars_keep_last_mark_and_count_each_session_once(self):
        early = backtest(self.bars, self.signal, date(2025, 5, 7), selection=RULES, include_sessions=True)
        late = backtest(self.bars, date(2025, 5, 7), date(2025, 5, 9), selection=RULES, include_sessions=True)
        result = portfolio_backtest({"AAA": early, "BBB": late})
        self.assertEqual(result["equity_curve"], [
            ("2025-05-06", 100000), ("2025-05-07", 100051),
            ("2025-05-08", 100051), ("2025-05-09", 100051)])


class BacktestPageTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", DR1_SIGNAL_MODE="rules"))
        self.enterContext(patch.object(Handler, "log_message"))
        self.fetch = self.enterContext(patch("backtest_dashboard.download_daily_bars", return_value=demo_bars()))
        self.watchlist = self.enterContext(patch("watchlist_dashboard.load_watchlist",
                                                return_value={"symbols": ["ZZZ", "AAA", "AAA"]}))

    def get(self, path):
        connection = Mock()
        connection.makefile.return_value = BytesIO(f"GET {path} HTTP/1.0\r\nHost: localhost:8765\r\n\r\n".encode())
        response = bytearray()
        connection.sendall.side_effect = response.extend
        Handler(connection, ("127.0.0.1", 0), Mock(server_port=8765))
        headers, body = response.decode().split("\r\n\r\n", 1)
        return int(headers.split()[1]), body

    def test_backtesting_stays_last_after_following_each_main_link(self):
        paths = ["/", "/orders", "/history", "/backtest"]
        with (patch("dashboard.account_overview", return_value=""),
              patch("watchlist_dashboard._local_snapshot", return_value=None),
              patch("watchlist_dashboard._selector_memberships", return_value=({"daily": [], "weekly": []}, ""))):
            for path in paths:
                with self.subTest(path=path):
                    status, page = self.get(path)
                    self.assertEqual(status, 200)
                    nav = page.split('<nav aria-label="Main navigation">', 1)[1].split("</nav>", 1)[0]
                    self.assertEqual(re.findall(r'href="([^"]+)"', nav), paths)
                    self.assertIn(f'href="{path}" aria-current="page"', nav)

    def test_second_dashboard_cannot_share_a_running_dashboard_port(self):
        server = self.enterContext(DashboardServer(("127.0.0.1", 0), Handler))
        with self.assertRaises(OSError):
            self.enterContext(DashboardServer(server.server_address, Handler))

    def test_offline_example_and_market_submission(self):
        status, page = self.get("/backtest")
        self.fetch.assert_not_called()
        self.watchlist.assert_not_called()
        self.assertIn('<option value="dr1" selected>DR1 watchlist', page)
        self.assertEqual(status, 200)
        self.assertIn('href="/backtest" aria-current="page"', page)
        self.assertIn('Fictional example', page)
        self.assertIn('Annualized Sharpe ratio</dt><dd>2.68', page)
        self.assertNotIn('http-equiv="refresh"', page)
        status, page = self.get("/backtest?symbol=msft&start=2025-05-06&end=2025-05-09&mode=daily")
        symbol, first, until = self.fetch.call_args.args
        self.assertEqual((symbol, until), ("MSFT", date(2025, 5, 10)))
        self.assertLess(first, date(2025, 5, 6) - timedelta(weeks=52))
        self.assertEqual(status, 200)
        for value in ('MSFT', 'Yahoo Finance daily prices', '2.00%', '$101,998.00', 'Take profit (TP)'):
            self.assertIn(value, page)
        self.assertNotIn('Fictional example', page)
        self.watchlist.assert_not_called()

    def test_whole_list_runs_once_per_ticker_and_links_preserve_settings(self):
        status, page = self.get("/backtest?scope=dr1&mode=daily&start=2025-05-06&end=2025-05-09")
        self.assertEqual(status, 200)
        self.watchlist.assert_called_once_with()
        self.assertCountEqual([c.args[0] for c in self.fetch.call_args_list], ["AAA", "ZZZ"])
        self.assertIn("DR1 watchlist portfolio · 2 of 2 stocks", page)
        self.assertIn("$103,996.00", page)
        self.assertIn("4.00%", page)
        self.assertIn("Portfolio trades", page)
        self.assertIn("<th>Symbol</th>", page)
        self.assertEqual(page.count("2.00%"), 2)
        link = unescape(re.search(r'href="([^"]+)">AAA</a>', page).group(1))
        status, details = self.get(link)
        self.assertEqual(status, 200)
        self.assertIn("AAA · Yahoo Finance daily prices", details)
        self.assertIn("Daily DR1 · 2025-05-06 to 2025-05-09", details)
        self.assertIn("$101,998.00", details)
        self.watchlist.assert_called_once_with()

    def test_market_signals_all_deduplicates_across_frames(self):
        groups = {"daily": ["AAA", "BBB"], "weekly": ["BBB", "CCC"]}
        with (patch("watchlist_dashboard._local_snapshot", return_value=None),
              patch("watchlist_dashboard._selector_memberships", return_value=(groups, ""))):
            for scope, expected in (("all", ["AAA", "BBB", "CCC"]), *groups.items()):
                with self.subTest(scope=scope):
                    self.fetch.reset_mock()
                    status, page = self.get(f"/backtest?scope={scope}&start=2025-05-06&end=2025-05-09")
                    self.assertEqual(status, 200)
                    self.assertCountEqual([c.args[0] for c in self.fetch.call_args_list], expected)
                    self.assertIn(f'<option value="{scope}" selected>', page)
        self.watchlist.assert_not_called()

    def test_open_positions_show_portfolio_fills_and_total(self):
        status, page = self.get("/backtest?scope=dr1&start=2025-05-06&end=2025-05-08")
        self.assertEqual(status, 200)
        self.assertIn("Open positions · 2", page)
        self.assertIn("<td>AAA</td><td>300</td>", page)
        self.assertIn("<td>ZZZ</td><td>300</td>", page)
        self.assertIn('class="positive">1,002.00</span>', page)
        self.assertIn("$101,002.00", page)

    def test_market_signals_discloses_fallback(self):
        snapshot = {"updated": 1746489600, "plans": [{"frame": "daily", "symbol": "AAA"}]}
        with (patch("watchlist_dashboard._local_snapshot", return_value=snapshot),
              patch("watchlist_dashboard.read_selector_watchlists", side_effect=AlpacaError("offline")),
              patch("watchlist_dashboard._last_memberships", None)):
            status, page = self.get("/backtest?scope=all&start=2025-05-06&end=2025-05-09")
        self.assertEqual(status, 200)
        self.assertIn("Using the local watchlists from 06 May 2025", page)
        self.assertEqual(self.fetch.call_args.args[0], "AAA")

    def test_unavailable_prices_exclude_only_affected_tickers(self):
        def fetch(symbol, start, end):
            if symbol == "ZZZ":
                raise OSError("offline")
            return demo_bars()

        path = "/backtest?scope=dr1&start=2025-05-06&end=2025-05-09"
        self.fetch.side_effect = fetch
        status, page = self.get(path)
        self.assertEqual(status, 200)
        self.assertIn("1 of 2 stocks", page)
        self.assertIn("Excluded · Daily price history for ZZZ is unavailable", page)
        self.assertIn("$101,998.00", page)
        self.fetch.side_effect = OSError("offline")
        status, page = self.get(path)
        self.assertEqual(status, 503)
        self.assertEqual(page.count("Excluded ·"), 2)
        self.assertNotIn('<dl class="backtest-metrics">', page)

    def test_empty_or_unavailable_watchlist_does_not_substitute_a_stock(self):
        self.watchlist.return_value = {"symbols": []}
        status, page = self.get("/backtest?scope=dr1")
        self.assertEqual(status, 422)
        self.assertIn("no stocks to test", page)
        self.watchlist.side_effect = AlpacaError("offline")
        status, page = self.get("/backtest?scope=dr1")
        self.assertEqual(status, 503)
        self.assertIn("Could not load DR1 watchlist", page)
        self.fetch.assert_not_called()

    def test_invalid_inputs_and_unavailable_history_keep_the_form(self):
        for query in ("symbol=", "symbol=%3Cscript%3E", "scope=unknown", "mode=other", "start=bad",
                      "start=2025-06-01&end=2025-05-31", "end=9999-01-01"):
            with self.subTest(query=query):
                status, page = self.get("/backtest?" + query)
                self.assertEqual(status, 400)
                self.assertIn("Run backtest", page)
                self.assertNotIn('<dl class="backtest-metrics">', page)
        self.fetch.assert_not_called()
        self.watchlist.assert_not_called()
        self.fetch.side_effect = OSError("offline")
        status, page = self.get("/backtest?symbol=MSFT")
        self.assertEqual(status, 503)
        self.assertIn("Daily price history for MSFT is unavailable", page)
        self.assertNotIn('<dl class="backtest-metrics">', page)

    def test_cancelled_entry_explains_flat_performance(self):
        bars = self.fetch.return_value
        bars[47] = (bars[47][0], 98, 101, 99, 100, 1000)
        status, page = self.get("/backtest?symbol=MSFT&start=2025-05-06&end=2025-05-09")
        self.assertEqual(status, 200)
        self.assertIn("Opened at or below stop before entry", page)
        self.assertIn("Annualized Sharpe ratio</dt><dd>N/A", page)

