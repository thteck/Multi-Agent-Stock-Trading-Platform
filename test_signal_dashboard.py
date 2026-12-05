from html.parser import HTMLParser
import json
import unittest
from unittest.mock import patch

from alpaca import AlpacaError
from dashboard import FIXTURE, scanner_page
from weekly import STRATEGY
from market_scan import evaluate
from signal_chart import signal_detail
import watchlist_dashboard


class WorkspaceParser(HTMLParser):
    """Track column ancestry without depending on whitespace or attribute order."""

    def __init__(self, page):
        super().__init__()
        self.parents = []
        self.elements = []
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        name = attrs.get("id") or attrs.get("class")
        if name in ("signal-list", "setup", "signal-chart", "strategy-panel", "candles"):
            self.elements.append((name, self.parents.copy()))
        if "data-quote-symbol" in attrs:
            self.elements.append((attrs["data-quote-symbol"], self.parents.copy()))
        if tag in ("div", "section"):
            self.parents.append(name)

    def handle_endtag(self, tag):
        if tag in ("div", "section"):
            self.parents.pop()

    def handle_data(self, text):
        if "Chart temporarily unavailable" in text:
            self.elements.append(("unavailable", self.parents.copy()))


class SignalDashboardTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", DR1_SIGNAL_MODE="rules"))
        self.bars = [[i*86400, low, high, opening, close, 1000]
                     for i, (opening, high, low, close) in enumerate(FIXTURE[:7])]
        state, self.stamp, payload = evaluate(self.bars, 7*86400)
        self.assertEqual(state, "match")
        self.evidence = dict(json.loads(payload), strategy=STRATEGY)
        watchlist_dashboard._watchlist.cache_clear()
        self.addCleanup(watchlist_dashboard._watchlist.cache_clear)
        self.enterContext(patch("watchlist_dashboard.alpaca.credentials", return_value=("key", "secret")))
        self.load_watchlist = self.enterContext(patch("watchlist_dashboard.load_watchlist",
            return_value=dict(id="dr1", name="DR1", assets=[], symbols=[], exists=True)))
        self.entry_orders = self.enterContext(patch("watchlist_dashboard._entry_orders", return_value={}))

    def assert_workspace(self, page, symbol, chart_content):
        # Both selected-ticker columns must refresh together inside #setup.
        elements = WorkspaceParser(page).elements
        self.assertEqual([name for name, _ in elements],
                         ["signal-list", "setup", "signal-chart", symbol, chart_content, "strategy-panel"])
        parents = dict(elements)
        self.assertEqual(parents["signal-chart"][-1], "setup")
        self.assertEqual(parents["strategy-panel"], parents["signal-chart"])
        self.assertIn("signal-chart", parents[symbol])
        self.assertIn("signal-chart", parents[chart_content])

    def test_price_levels_and_signal_snapshot(self):
        self.assertEqual(self.evidence["lp_time"], self.bars[1][0])
        chart = signal_detail("BKNG", self.stamp, self.evidence)
        for value in ("LP 101.00", "Sell stop 100.00", "Pullback buy limit 103.33", "Planned target 109.99",
                      "Bullish Pin", "$102.55 to $105.00", "06 Jan 1970 closed at", "$100.50, below the $101.00 LP"):
            self.assertIn(value, chart)
        self.assertEqual(chart.count("<g><title>"), 7)
        self.assertNotIn("Buy fill", chart)

    def test_previously_breached_pivot_excluded(self):
        self.bars[3][1] = 98
        self.assertEqual(evaluate(self.bars, 7*86400)[0], "clear")

    def test_alpaca_membership_drives_selection_and_chart_without_sqlite(self):
        self.load_watchlist.return_value = dict(id="dr1", name="DR1", assets=[],
                                               symbols=["MSFT", "BKNG"], exists=True)
        with (patch("sqlite3.connect", side_effect=AssertionError("Market page must not open SQLite")),
              patch("watchlist_dashboard.chart_data", return_value=(self.bars, self.evidence, None)) as chart):
            for requested, expected in ((None, "BKNG"), ("MSFT", "MSFT"), ("ABSENT", "BKNG")):
                with self.subTest(requested=requested):
                    page = scanner_page(requested)
                    self.assertIn('data-symbol="BKNG"', page)
                    self.assertIn('data-symbol="MSFT"', page)
                    self.assertIn(f'href="/?signal={expected}" aria-current="true"', page)
                    self.assertIn(f"<h2>{expected}</h2>", page)
                    self.assert_workspace(page, expected, "candles")
                    self.assertIn("LP 101.00", page)
                    self.assertNotIn('data-symbol="ABSENT"', page)
                    self.assertEqual(chart.call_args.args[0], expected)
            self.assertIn("Symbol is not in DR1. Showing BKNG", page)
        self.load_watchlist.assert_called_once_with(("key", "secret"))

    def test_saved_members_remain_visible_without_a_current_signal_or_entry_screen(self):
        self.load_watchlist.return_value = dict(id="dr1", name="DR1", assets=[],
                                               symbols=["CHEAP", "OLD"], exists=True)
        cheap_bars = [[self.stamp, .50, .80, .65, .75, 1]]
        with (patch("sqlite3.connect", side_effect=AssertionError("No saved screen needed")),
              patch("market_scan.screen_limits", side_effect=AssertionError("Membership is not a new entry")),
              patch("watchlist_dashboard.chart_data", return_value=(cheap_bars, None, None))):
            page = scanner_page("CHEAP")
        self.assertIn('data-symbol="CHEAP"', page)
        self.assertIn('data-symbol="OLD"', page)
        self.assertIn("No confirmed setup in the current chart window", page)
        self.assertIn("<h2>CHEAP</h2>", page)
        self.assertIn('<svg class="candles"', page)

    def test_empty_and_missing_watchlists_do_not_invent_sample_tickers(self):
        for exists, message in ((True, "No shortlisted symbols yet"), (False, "DR1 watchlist not created yet")):
            with self.subTest(exists=exists):
                watchlist_dashboard._watchlist.cache_clear()
                self.load_watchlist.return_value = dict(symbols=[], exists=exists)
                with patch("watchlist_dashboard.chart_data") as chart:
                    page = scanner_page("AAPL")
                self.assertIn(message, page)
                self.assertNotIn('data-symbol="AAPL"', page)
                self.assertNotIn('data-quote-symbol=', page)
                chart.assert_not_called()

    def test_failed_refresh_reports_unavailable_instead_of_an_empty_or_saved_list(self):
        self.load_watchlist.side_effect = [dict(symbols=["BKNG"], exists=True),
                                          AlpacaError("offline <retry>")]
        with (patch("watchlist_dashboard.time.monotonic", return_value=30),
              patch("watchlist_dashboard.chart_data", return_value=(self.bars, self.evidence, None))):
            self.assertIn('data-symbol="BKNG"', scanner_page())
        with (patch("watchlist_dashboard.time.monotonic", return_value=60),
              patch("watchlist_dashboard.chart_data") as chart):
            page = scanner_page()
        self.assertIn("Watchlist unavailable", page)
        self.assertIn("offline &lt;retry&gt;", page)
        self.assertNotIn('data-symbol="BKNG"', page)
        self.assertNotIn("No shortlisted symbols yet", page)
        chart.assert_not_called()

    def test_chart_outage_keeps_the_selected_broker_member(self):
        self.load_watchlist.return_value = dict(symbols=["MSFT"], exists=True)
        with patch("watchlist_dashboard.chart_data", side_effect=OSError("offline")):
            page = scanner_page("MSFT")
        self.assertIn('href="/?signal=MSFT" aria-current="true"', page)
        self.assert_workspace(page, "MSFT", "unavailable")
        self.assertIn("remains in the DR1 watchlist", page)

    def test_rows_show_broker_buy_status_or_an_explicit_missing_order(self):
        self.load_watchlist.return_value = dict(symbols=["AAPL", "BKNG", "MSFT"], exists=True)
        self.entry_orders.return_value = {"AAPL": {"status": "accepted"}, "BKNG": {"status": "filled"}}
        with patch("watchlist_dashboard.chart_data", return_value=(self.bars, None, None)):
            page = scanner_page()
            self.assertIn("2 of 3 tickers", page)
            for status in ("Latest DR1 buy · Accepted", "Latest DR1 buy · Filled", "No DR1 buy order"):
                self.assertIn(status, page)
            self.assertNotIn("monitoring", page.lower())
            self.entry_orders.side_effect = AlpacaError("offline")
            page = scanner_page()
        self.assertIn("Order status unavailable", page)
        self.assertNotIn("No DR1 buy order", page)
        self.assertIn('data-symbol="AAPL"', page)
