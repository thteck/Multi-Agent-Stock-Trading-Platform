import errno
import json
import re
import unittest
from datetime import date, timedelta
from decimal import Decimal
from html import unescape
from io import BytesIO, StringIO
from math import sqrt
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from alpaca import AlpacaError
from dashboard import DashboardServer, Handler, main
from learning_dashboard import learning_status
from evaluate_signals import download_daily_bars
from learning_algorithms import ACTIONS, FEATURES, initialize
from paper import STARTING_CASH
from review_cases import _daily_bars, demo_bars
from signal_selection import RULES
from strategy_review import ENTRY_RULES, PortfolioBacktest, backtest, portfolio_backtest


# DR1 detects a $70 pullback with a $60 stop, filled on the last candle.
PULLBACK = [
    (72, 81, 66, 72), (69, 78, 63, 69), (72, 84, 66, 78),
    (78, 84, 63, 69), (69, 90, 69, 72), (72, 73, 60.01, 61.50),
    (72, 75, 60.30, 71.25), (72, 75, 68, 71),
]


def replays(candles):
    stock = backtest(_daily_bars(candles), date(2025, 3, 3), date(2025, 5, 1), "daily",
                     selection=RULES, include_sessions=True)
    return stock, portfolio_backtest({"AAA": stock})


class BacktestTests(unittest.TestCase):
    def setUp(self):
        self.bars = demo_bars()
        self.signal = date(2025, 5, 6)

    def run_window(self, start, end):
        return backtest(self.bars, start, end, selection=RULES)

    def test_fixed_risk_after_both_wins_and_losses(self):
        win = PULLBACK + [(71, 90, 70, 87)]
        loss = PULLBACK + [(71, 74, 60, 62)]
        for ledger in replays(win + loss + win):
            trades = ledger["history"]
            self.assertEqual([(t["entry"], t["stop"], t["target"], t["qty"], t["fixed_risk"])
                              for t in trades], [(70, 60, 90, 100, 1000)] * 3)
            self.assertEqual([(t["exit"], t["pnl"], t["realised_r"]) for t in trades],
                             [(90, 2000, 2), (60, -1000, -1), (90, 2000, 2)])
            self.assertEqual((ledger["realised_r"], ledger["equity"]), (3, 103000))

    def test_improved_fill_uses_actual_distance_for_size_and_target(self):
        for ledger in replays(PULLBACK[:-1] + [(68, 84, 67, 83)]):
            trade, = ledger["history"]
            self.assertEqual((trade["planned_entry"], trade["entry"], trade["qty"], trade["target"]),
                             (70, 68, 125, 84))
            self.assertEqual((trade["pnl"], trade["realised_r"]), (2000, 2))

    def test_gaps_keep_bracket_prices_and_r_multiples(self):
        for opening, reason, price, multiple in [(55, "gap stop", 60, -1), (95, "gap target", 90, 2)]:
            with self.subTest(opening=opening):
                for ledger in replays(PULLBACK + [(opening,) * 4]):
                    trade, = ledger["history"]
                    self.assertEqual((trade["reason"], trade["exit"], trade["realised_r"]), (reason, price, multiple))
                    self.assertEqual(ledger["equity"], STARTING_CASH + 1000 * multiple)

    def test_full_size_must_fit_available_cash(self):
        # Shift all prices equally. The $10 stop distance still requires 100 shares.
        for offset, fills in [(Decimal("930"), 1), (Decimal("930.01"), 0)]:
            candles = [tuple(Decimal(str(price)) + offset for price in candle) for candle in PULLBACK]
            stock, portfolio = replays(candles)
            for ledger in (stock, portfolio):
                self.assertEqual((ledger["open_count"], ledger["cash_skips"]), (fills, 1 - fills))
                self.assertEqual(ledger["realised_r"], 0)
            self.assertEqual(portfolio["cash"], 0 if fills else STARTING_CASH)
            self.assertEqual(stock["equity_curve"], portfolio["equity_curve"])

    def test_open_position_daily_marks_and_sharpe_include_cash_session(self):
        result = self.run_window(self.signal, date(2025, 5, 8))
        self.assertEqual(result["history"], [])
        self.assertEqual(result["open_count"], 1)
        self.assertEqual(result["equity_curve"], [
            ("2025-05-06", 100000), ("2025-05-07", Decimal("100051.05")), ("2025-05-08", Decimal("100501.50"))])
        self.assertEqual(result["roi"], Decimal("0.005015"))
        returns = [0, 51.05 / 100000, 450.45 / 100051.05]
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
        self.assertEqual((trade["reason"], trade["pnl"], trade["realised_r"]), ("stop", -1000, -1))
        self.assertEqual(result["roi"], Decimal("-0.01"))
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
        # The fourth full position cannot be funded with the remaining cash.
        self.assertEqual([t["symbol"] for t in result["history"]], ["AAA", "BBB", "CCC"])
        self.assertEqual(result["cash_skips"], 1)
        for trade in result["history"]:
            self.assertEqual((trade["qty"], trade["pnl"]), (1000 / Decimal("3.33"), 2000))
        self.assertEqual(result["equity_curve"], [
            ("2025-05-06", 100000), ("2025-05-07", Decimal("100153.15")),
            ("2025-05-08", Decimal("101504.50")), ("2025-05-09", 106000)])
        self.assertEqual((result["cash"], result["realised_r"], result["roi"]), (106000, 6, Decimal("0.06")))
        self.assertAlmostEqual(float(result["sharpe"]), 11.45694315)
        self.assertEqual(stock["equity"], 102000)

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
            ("2025-05-06", 100000), ("2025-05-07", Decimal("100051.05")),
            ("2025-05-08", Decimal("100051.05")), ("2025-05-09", Decimal("100051.05"))])


class BacktestPageTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", DR1_SIGNAL_MODE="rules"))
        self.enterContext(patch.object(Handler, "log_message"))
        self.model = self.enterContext(patch("learning.backtest_model", return_value=None))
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

    def stock_links(self, page):
        return re.findall(r'href="/backtest\?scope=single[^"]*">([^<]+)</a>', page)

    def use_model(self, policy):
        self.model.return_value = dict(run_id=7, cycle=3, method=policy["method"], model=policy, cost_bps=5,
                                       source="US listings", symbols=7058,
                                       entry_rule="daily", sharpe=1.25, test_start="2024-01-01", end="2024-12-31")
        self.fetch.return_value = _daily_bars(PULLBACK + [(71, 90, 70, 87)])

    def test_tested_rl_is_default_in_portfolio_and_stock_links_with_dr1_override(self):
        weights = initialize(1)["weights"]
        weights[ACTIONS.index((.5, 1.5))][FEATURES.index("bias")] = 1.
        self.use_model(dict(method="RL", weights=weights))
        status, page = self.get("/backtest?scope=dr1&start=2025-03-03&end=2025-04-01")
        self.assertEqual(status, 200)
        self.model.assert_called_once_with()
        self.assertIn('value="tested-7" selected>RL · Daily DR1 (tested)', page)
        self.assertIn('US listings · 7,058 stocks', page)
        self.assertIn('5 bps per side · Fees $7.76', page)
        self.assertIn('$101,492.24', page)
        self.assertIn('+746.12</td><td>+1.50R', page)
        self.assertNotIn("1R = $1,000", page)
        link = unescape(re.search(r'href="([^"]+)">AAA</a>', page).group(1))
        self.assertIn("mode=tested-7", link)
        status, single = self.get(link)
        self.assertEqual(status, 200)
        self.assertIn("$100,746.12", single)
        self.assertIn("Fees $3.88", single)
        status, original = self.get(link.replace("tested-7", "daily"))
        self.assertEqual(status, 200)
        self.assertIn("$102,000.00", original)
        self.assertIn("1R = $1,000", original)
        self.assertEqual(self.get(link.replace("tested-7", "tested-6"))[0], 409)

    def test_shared_portfolio_recomputes_rl_decisions_using_available_cash(self):
        weights = initialize(1)["weights"]
        weights[ACTIONS.index((1., 2.))][FEATURES.index("cash_fraction")] = 1.
        weights[ACTIONS.index((0., 2.))][FEATURES.index("bias")] = .99
        self.use_model(dict(method="RL", weights=weights))
        self.fetch.side_effect = lambda symbol, *_: _daily_bars(
            ([PULLBACK[0]] if symbol == "ZZZ" else []) + PULLBACK + [(71, 90, 70, 87)])
        status, page = self.get("/backtest?scope=dr1&start=2025-03-03&end=2025-04-01")
        self.assertEqual(status, 200)
        self.assertIn("2 trades filled across independent tests", page)
        self.assertIn("Trades filled</dt><dd>1", page)

    def test_tested_bayesian_policy_can_skip_an_entry(self):
        self.use_model(dict(method="Bayesian", min_stop=0., max_stop=1., min_close=.9, size=.5, target=2.5))
        status, page = self.get("/backtest?symbol=AAA&start=2025-03-03&end=2025-04-01")
        self.assertEqual(status, 200)
        self.assertIn("Skipped by the backtesting policy", page)
        self.assertIn("Risk $500 · Target 2.5R", page)
        self.assertIn("$100,000.00", page)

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

    def test_repeated_launch_points_to_existing_learning_dashboard(self):
        conflict = OSError("address already in use")
        conflict.winerror = 10048
        with (patch("dashboard.DashboardServer", side_effect=conflict),
              patch("dashboard.HTTPConnection") as http, patch("sys.stdout", new_callable=StringIO) as output):
            response = http.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.side_effect = BytesIO(learning_status({"state": "empty"}).encode()).read
            main(["--port", "8791"])
            http.assert_called_once_with("127.0.0.1", 8791, timeout=2)
            http.return_value.request.assert_called_once_with("GET", "/learning/status")
            self.assertIn("already running", output.getvalue())
            self.assertIn("http://127.0.0.1:8791/learning", output.getvalue())

    def test_launch_does_not_mistake_another_service_or_a_timeout_for_the_dashboard(self):
        with (patch("dashboard.DashboardServer", side_effect=OSError(errno.EADDRINUSE, "busy")),
              patch("dashboard.HTTPConnection") as http, patch("sys.stderr", new_callable=StringIO) as error):
            response = http.return_value.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.side_effect = [b"unrelated page", TimeoutError()]
            for _ in range(2):
                with self.assertRaises(SystemExit) as failed:
                    main([])
                self.assertEqual(failed.exception.code, 1)
            self.assertIn("Port 8765 is in use", error.getvalue())
            self.assertIn("--port", error.getvalue())

    def test_launch_preserves_other_bind_errors(self):
        with (patch("dashboard.DashboardServer", side_effect=PermissionError(errno.EACCES, "denied")),
              patch("dashboard.HTTPConnection") as http, patch("sys.stderr", new_callable=StringIO) as error):
            with self.assertRaises(SystemExit) as failed:
                main([])
            self.assertEqual(failed.exception.code, 1)
            self.assertIn("denied", error.getvalue())
            http.assert_not_called()

    def test_default_replays_ten_calendar_years_through_yesterday(self):
        with patch("backtest_dashboard.datetime") as clock:
            clock.now.return_value.date.return_value = date(2027, 1, 1)
            status, page = self.get("/backtest")
            self.assertEqual(status, 200)
            self.assertIn('name="start" value="2017-01-01"', page)
            self.assertIn('name="end" value="2026-12-31"', page)
            self.fetch.assert_not_called()

            status, page = self.get("/backtest?symbol=MSFT")
            self.assertEqual(status, 200)
            self.fetch.assert_called_once_with("MSFT", date(2017, 1, 1) - timedelta(days=400), date(2027, 1, 1))
            self.assertIn("2025-03-03 to", page)  # Only the available sessions are reported.

    def test_default_start_follows_the_requested_end_across_leap_days(self):
        clock = self.enterContext(patch("backtest_dashboard.datetime"))
        clock.now.return_value.date.return_value = date(2030, 3, 1)
        for end, start in [("2028-02-28", "2018-02-28"), ("2028-02-29", "2018-03-01"),
                           ("2030-02-28", "2020-03-01")]:
            with self.subTest(end=end):
                status, page = self.get(f"/backtest?symbol=MSFT&end={end}")
                self.assertEqual(status, 200)
                self.assertIn(f'name="start" value="{start}"', page)
                self.fetch.assert_called_with("MSFT", date.fromisoformat(start) - timedelta(days=400),
                                              date.fromisoformat(end) + timedelta(days=1))

    def test_ten_year_market_replay_keeps_cash_days_and_later_setups(self):
        # A closed trade, years in cash, then a second setup near the end of the window.
        bars = _daily_bars(PULLBACK + [(71, 101, 70, 100)] + [(100,) * 4] * 2592 + PULLBACK)
        self.fetch.return_value = bars
        portfolio = PortfolioBacktest()
        with (patch("backtest_dashboard.datetime") as clock,
              patch("market_scan.universe", return_value={"AAA"}),
              patch("backtest_dashboard.PortfolioBacktest", return_value=portfolio)):
            clock.now.return_value.date.return_value = date(2035, 3, 3)
            status, page = self.get("/backtest?scope=market&mode=daily")
        self.assertEqual(status, 200)
        self.assertIn("Trades filled</dt><dd>2", page)
        stock = backtest(bars, date(2025, 3, 3), date(2035, 3, 2), "daily", selection=RULES, include_sessions=True)
        self.assertEqual(portfolio.replay(), portfolio_backtest({"AAA": stock}))
        self.assertLess(sum(map(len, portfolio.days.values())), 10)

    def test_offline_example_and_market_submission(self):
        status, page = self.get("/backtest")
        self.fetch.assert_not_called()
        self.watchlist.assert_not_called()
        self.assertIn('<option value="market" selected>All supported US listings', page)
        self.assertIn('<option value="dr1">DR1 watchlist', page)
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
        for value in ('MSFT', 'Yahoo Finance daily prices', '2.00%', '$102,000.00', 'Take profit (TP)',
                      '1R = $1,000', 'Stop −$1,000 (−1R)', 'Target +$2,000 (+2R)', 'Realised +2R',
                      '<th>Risk/share</th>', '<td>300.3003</td>', '<td>+2,000.00</td><td>+2.00R</td>'):
            self.assertIn(value, page)
        self.assertNotIn('Fictional example', page)
        self.watchlist.assert_not_called()

    def test_default_rescans_listings_without_current_quotes_or_watchlist_filters(self):
        directories = [b"Symbol|Test Issue|ETF\nAAA|N|N\nOFF|N|N\nTEST|Y|N\n",
                       b"ACT Symbol|Test Issue|ETF\nAAA|N|N\nBRK.B|N|N\nNEW|N|N\nETF|N|Y\n"]

        def history(url):
            symbol = urlsplit(url).path.split("/")[-1]
            bars = demo_bars()
            if symbol == "BRK-B":  # The historical low hits the stop on the fill day.
                bars[47] = (bars[47][0], 99, 105, 104, 102, 1000)
            elif symbol == "NEW":
                bars = bars[47:50]  # No setup or invented pre-listing candles.
            times, lows, highs, opens, closes, volumes = zip(*bars)
            quote = dict(low=lows, high=highs, open=opens, close=closes, volume=volumes)
            meta = dict(symbol=symbol, instrumentType="EQUITY", currency="USD", dataGranularity="1d",
                        regularMarketPrice=0.01)
            feed = dict(meta=meta, timestamp=times, indicators=dict(quote=[None if symbol == "OFF" else quote]))
            return json.dumps({"chart": {"result": [feed]}})

        self.fetch.side_effect = download_daily_bars
        with (patch("market_scan.read_url", side_effect=directories) as listings,
              patch("evaluate_signals.read_url", side_effect=history),
              patch("market_scan.stock_fundamentals") as screen,
              patch("dashboard.latest_quote") as quote,
              patch("backtest_dashboard.watchlist_symbols") as watchlist):
            status, page = self.get("/backtest?mode=daily&start=2025-05-06&end=2025-05-09")
        self.assertEqual(status, 200)
        self.assertEqual(listings.call_count, 2)
        screen.assert_not_called()
        quote.assert_not_called()
        watchlist.assert_not_called()
        self.assertCountEqual([c.args[0] for c in self.fetch.call_args_list], ["AAA", "BRK-B", "NEW", "OFF"])
        self.assertIn("All supported US listings portfolio · 3 of 4 stocks", page)
        self.assertIn("2 trades filled across independent tests", page)
        self.assertIn("Trades filled</dt><dd>2", page)
        self.assertIn("Closed trades 2 · Take profits 1 · Stop losses 1", page)
        self.assertIn("Daily · Bullish Pin</td><td>100.00</td><td>109.99", page)
        self.assertIn("Take profit (TP)", page)
        self.assertIn("Stop loss (SL)", page)
        self.assertEqual(self.stock_links(page), ["AAA", "BRK-B"])
        self.assertIn("$101,000.00", page)
        self.assertIn("Realised +1R", page)
        self.assertIn("<td>-1,000.00</td><td>-1.00R</td>", page)

    def test_unavailable_listing_directory_does_not_fall_back_to_watchlists(self):
        with patch("market_scan.universe", side_effect=OSError("offline")):
            status, page = self.get("/backtest?scope=market")
        self.assertEqual(status, 503)
        self.assertIn("Could not load the US listing directories", page)
        self.watchlist.assert_not_called()
        self.fetch.assert_not_called()

    def test_market_form_streams_progress_and_one_final_report(self):
        path = "/backtest?scope=market&progress=1&mode=daily&start=2025-05-06&end=2025-05-09"
        self.fetch.side_effect = lambda symbol, *_: demo_bars() if symbol == "AAA" else demo_bars()[:47]
        with patch("market_scan.universe", return_value={"ZZZ", "AAA"}):
            status, page = self.get(path)
            self.assertEqual(status, 200)
            self.assertEqual(page.count("<!doctype html>"), 1)
            self.assertLess(page.index('max="2" value="0"'), page.index('reportScan(2, "Checked 2 stocks'))
            self.assertLess(page.index('reportScan(2,'), page.index("portfolio · 2 of 2 stocks"))
            self.assertEqual(self.stock_links(page), ["AAA"])
            self.assertTrue(page.endswith("</main></body></html>"))
            self.assertEqual(self.fetch.call_count, 2)
            self.fetch.side_effect = OSError("offline")
            _, failed = self.get(path)
            self.assertIn("No stocks could be tested", failed)
            self.assertEqual(self.stock_links(failed), [])
            self.assertNotIn('<dl class="backtest-metrics">', failed)

    def test_all_fills_count_independently_even_when_shared_cash_runs_out(self):
        with patch("market_scan.universe", return_value={"EE", "DD", "CC", "BB", "AA"}):
            status, page = self.get("/backtest?scope=market&start=2025-05-06&end=2025-05-08")
        self.assertEqual(status, 200)
        self.assertIn("5 trades filled across independent tests", page)
        self.assertIn("Trades filled</dt><dd>3", page)
        self.assertIn("Open positions · 3", page)
        self.assertIn("Skipped for insufficient cash 2", page)
        self.assertEqual(self.stock_links(page), ["AA", "BB", "CC", "DD", "EE"])
        self.assertIn("Daily · Bullish Pin</td><td>103.33</td><td>100.00</td><td>109.99", page)

    def test_whole_list_runs_once_per_ticker_and_links_preserve_settings(self):
        status, page = self.get("/backtest?scope=dr1&mode=daily&start=2025-05-06&end=2025-05-09")
        self.assertEqual(status, 200)
        self.watchlist.assert_called_once_with()
        self.assertCountEqual([c.args[0] for c in self.fetch.call_args_list], ["AAA", "ZZZ"])
        self.assertIn("DR1 watchlist portfolio · 2 of 2 stocks", page)
        self.assertIn("$104,000.00", page)
        self.assertIn("4.00%", page)
        self.assertIn("Portfolio trades", page)
        self.assertIn("<th>Symbol</th>", page)
        self.assertEqual(page.count("2.00%"), 2)
        link = unescape(re.search(r'href="([^"]+)">AAA</a>', page).group(1))
        status, details = self.get(link)
        self.assertEqual(status, 200)
        self.assertIn("AAA · Yahoo Finance daily prices", details)
        self.assertIn("Daily DR1 · 2025-05-06 to 2025-05-09", details)
        self.assertIn("$102,000.00", details)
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
        self.assertIn("<td>AAA</td><td>300.3003</td>", page)
        self.assertIn("<td>ZZZ</td><td>300.3003</td>", page)
        self.assertIn('class="positive">1,003.00</span>', page)
        self.assertIn("$101,003.00", page)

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
        self.assertEqual(self.stock_links(page), ["AAA"])
        self.assertIn("$102,000.00", page)
        self.fetch.side_effect = OSError("offline")
        status, page = self.get(path)
        self.assertEqual(status, 503)
        self.assertIn("No stocks could be tested", page)
        self.assertEqual(self.stock_links(page), [])
        self.assertNotIn('<dl class="backtest-metrics">', page)

    def test_pending_and_cancelled_orders_do_not_create_stock_rows(self):
        def history(symbol, *_):
            bars = demo_bars()
            if symbol == "AAA":
                return bars[:47]  # Confirmation with no later session to fill.
            bars[47] = (bars[47][0], 98, 101, 99, 100, 1000)  # Gap below the stop.
            return bars

        self.fetch.side_effect = history
        status, page = self.get("/backtest?scope=dr1&start=2025-05-06&end=2025-05-09")
        self.assertEqual(status, 200)
        self.assertIn("2 of 2 stocks", page)
        self.assertIn("Pending entries 1", page)
        self.assertIn("No trades filled during the selected period.", page)
        self.assertEqual(self.stock_links(page), [])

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
                      "start=", "end=", "end=bad",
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

