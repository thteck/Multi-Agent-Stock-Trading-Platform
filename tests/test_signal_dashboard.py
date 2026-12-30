from html.parser import HTMLParser
import json
import time
import unittest
from unittest.mock import patch

from alpaca import AlpacaError
from dashboard import FIXTURE, scanner_page
from dr1 import STRATEGY as DAILY
from weekly import STRATEGY
from market_scan import SCAN_INTERVAL, evaluate
from risk_agent import RiskAgent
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
        self.snapshot = self.enterContext(patch("watchlist_dashboard.read_snapshot", return_value=None))
        self.cloud = self.enterContext(patch("watchlist_dashboard.read_selector_watchlists",
                                             return_value={"daily": [], "weekly": []}))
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

    def plans(self):
        self.cloud.return_value = {"daily": ["BKNG", "AAPL"], "weekly": ["BKNG"]}
        weekly = dict(symbol="BKNG", frame="weekly", bar=self.stamp, checked=time.time(), evidence=self.evidence,
                      entry="103.33", stop="100.00", target="109.99", price="104", gap_pct=0.648,
                      state="selected", detail="Closest eligible entry.", plan_id="f" * 16)
        daily = dict(weekly, frame="daily", evidence=dict(self.evidence, strategy=DAILY),
                     state="deferred", detail="Other plan chosen.")
        self.snapshot.return_value = dict(updated=time.time(), mode="shadow", status="Scan complete",
            plans=[daily, weekly, dict(daily, symbol="AAPL")],
            removed=[dict(daily, symbol="OLD", removed_at=time.time(), detail="Price above threshold <test>")],
            langfuse_trace_id="a" * 32, langfuse_host="jp.cloud.langfuse.com")
        return self.snapshot.return_value

    def test_merged_watchlist_keeps_both_plans_and_charts_the_selected_one(self):
        self.plans()
        with patch("watchlist_dashboard.chart_data") as chart:
            page = scanner_page()
        self.assertEqual(page.count('data-symbol="BKNG"'), 1)
        self.assertIn("Both · Would select", page)
        self.assertIn("Weekly candlesticks", page)
        self.assertNotIn("Daily candlesticks", page)
        self.assertIn("Show daily chart", page)
        chart.assert_not_called()
        self.assertIn("Shadow mode", page)
        self.assertIn("New paper orders are disabled", page)
        self.assertNotIn("Other plan chosen.", page)
        self.assertIn("https://jp.cloud.langfuse.com/trace/" + "a" * 32, page)
        self.assertIn("Trace reference " + "f" * 16, page)
        self.assertNotIn('data-symbol="OLD"', page)
        self.assertIn("Price above threshold &lt;test&gt;", page)
        self.load_watchlist.assert_not_called()

    def test_frame_filter_and_outage_preserve_saved_candles_and_warn_when_stale(self):
        snapshot = self.plans()
        snapshot.update(updated=time.time() - 181, mode="paper", langfuse_host="attacker.invalid")
        with patch("watchlist_dashboard.chart_data", side_effect=OSError("offline")):
            daily = scanner_page("BKNG", "daily")
            weekly = scanner_page("AAPL", "weekly")
        self.assertIn("Daily candlesticks", daily)
        self.assertIn("Show weekly chart", daily)
        self.assertIn('href="/?frame=daily&amp;signal=BKNG" aria-current="true"', daily)
        self.assertIn("Stale snapshot", daily)
        self.assertIn("Paper mode", daily)
        self.assertIn("Only the trade selector can submit daily or weekly plans", daily)
        self.assertNotIn("attacker.invalid", daily)
        self.assertNotIn('data-symbol="AAPL"', weekly)
        self.assertNotIn("Price above threshold", weekly)
        self.assertIn("Showing BKNG.", weekly)

    def test_right_panel_shows_one_escaped_summary_for_the_charted_plan(self):
        snapshot = self.plans()
        weekly = snapshot["plans"][1]
        weekly.update(state="deferred", detail="Waiting: five-symbol portfolio limit reached.",
                      risk=dict(qty=0, notional="0.00", stop_risk="0.00", remaining_trades=0))
        with patch("selector_panel.fallback", return_value="At capacity <five slots>.") as fallback:
            page = scanner_page("BKNG", "weekly")

        fallback.assert_called_once_with(weekly)
        panel = page.split('class="selector-panel"', 1)[1].split("</section>", 1)[0]
        self.assertIn("Setup summary", panel)
        self.assertEqual(panel.count("<p"), 1)
        self.assertIn("At capacity &lt;five slots&gt;.", panel)
        for extra in ("<details", "Show daily chart", "Entry slots", "Other plan chosen.",
                      "Trace reference", "Planned loss", "0.648%", "$103.33"):
            self.assertNotIn(extra, panel)

    def test_risk_panel_separates_model_size_from_paper_order_and_retains_submitted_values(self):
        snapshot = self.plans()
        plan = snapshot["plans"][1]
        account = dict(equity="125000", cash="100000", buying_power="200000")
        risk = RiskAgent(account, [], []).size_position("BKNG", plan["entry"], plan["stop"])
        plan["risk"] = json.loads(json.dumps(risk))
        with patch("risk_agent.RiskAgent.size_position", side_effect=AssertionError("Unexpected reassessment")):
            page = scanner_page("BKNG", "weekly")
        for value in ("Risk Agent", "Risk budget (1R)</dt><dd>$1,000.00", "Risk per share</dt><dd>$3.33",
                      "Model shares</dt><dd>300.3003", "Proposed paper order", "Whole shares</dt><dd>300",
                      "$30,999.00", "−$999.00", "+$1,998.00"):
            self.assertIn(value, page)
        self.assertNotIn("300.300300300", page)
        snapshot["mode"] = "paper"
        plan.update(state="skipped", submitted_risk=dict(risk, submitted_at=123), risk=None)
        page = scanner_page("BKNG", "weekly")
        self.assertIn("Submitted paper order", page)
        self.assertIn("−$999.00", page)
        self.assertNotIn("Proposed paper order", page)
        self.assertNotIn("Portfolio slots at this check", page)
        plan["risk"] = dict(held_count=4, reserved_count=0, free_slots=1)
        page = scanner_page("BKNG", "weekly")
        self.assertIn("4 held · 0 reserved · 1 free", page)
        self.assertIn("Submitted paper order", page)

    def test_deferred_plan_distinguishes_four_holdings_and_a_reserved_slot(self):
        snapshot = self.plans()
        snapshot["mode"] = "paper"
        plan = snapshot["plans"][1]
        positions = [dict(symbol=symbol, qty="1") for symbol in "ABCD"]
        orders = [dict(symbol="A", side="sell"), dict(symbol="E", side="buy", qty="2", limit_price="10")]
        risk = RiskAgent({}, positions, orders).size_position("BKNG", plan["entry"], plan["stop"])
        plan.update(state="deferred", risk=risk, detail=risk["reason"])
        page = scanner_page("BKNG", "weekly")
        self.assertIn("4 held · 1 reserved (E) · 0 free", page)
        self.assertIn("Waiting for a reserved portfolio slot to open", page)
        self.assertIn("checks for a free slot on each pass", page)
        self.assertNotIn("Five-symbol portfolio limit reached", page)
        self.assertNotIn("Proposed paper order", page)
        risk["reserved_symbols"] = ["<LOCAL>"]
        self.assertIn("1 reserved (&lt;LOCAL&gt;)", scanner_page("BKNG", "weekly"))

    def test_portfolio_banner_uses_last_account_check_over_pre_submission_counts(self):
        snapshot = self.plans()
        snapshot["capacity"] = dict(held_count=4, reserved_count=1, reserved_symbols=["BKNG"], free_slots=0)
        snapshot["plans"][1]["risk"] = dict(held_count=4, reserved_count=0, free_slots=1)
        page = scanner_page("BKNG", "weekly")
        self.assertIn("4 held · 1 reserved (BKNG) · 0 free", page)
        self.assertNotIn("4 held · 0 reserved · 1 free", page)

    def test_risk_panel_does_not_present_unfunded_model_shares_as_an_order(self):
        plan = self.plans()["plans"][1]
        account = dict(equity="100000", cash="100", buying_power="200000")
        risk = RiskAgent(account, [], []).size_position("BKNG", plan["entry"], plan["stop"])
        plan.update(state="deferred", risk=risk, detail=risk["reason"])
        page = scanner_page("BKNG", "weekly")
        self.assertIn("Model shares</dt><dd>300.3003", page)
        self.assertIn("insufficient cash or buying power for the full position", page)
        self.assertNotIn("Proposed paper order", page)
        self.assertNotIn("Submitted paper order", page)

    def test_previous_sizing_is_shown_only_for_already_submitted_orders(self):
        plan = self.plans()["plans"][1]
        plan["risk"] = dict(qty=96, notional="9919.68", stop_risk="319.68")
        page = scanner_page("BKNG", "weekly")
        self.assertIn("Waiting for a fresh risk assessment", page)
        self.assertNotIn("$319.68", page)
        plan["submitted_risk"] = plan.pop("risk")
        page = scanner_page("BKNG", "weekly")
        self.assertIn("This order used the earlier sizing rules", page)
        self.assertIn("−$319.68", page)

    def test_cloud_only_names_are_diagnostic_until_locally_confirmed(self):
        stale = self.plans()
        self.cloud.return_value = {"daily": [], "weekly": ["PARR"]}
        for snapshot in (None, dict(stale, plans=[]), stale):
            self.snapshot.return_value = snapshot
            with self.subTest(local_plans=snapshot and len(snapshot["plans"])):
                page = scanner_page()
                self.assertNotIn('data-symbol="PARR"', page)
                self.assertIn('Weekly <span>0</span>', page)
                self.assertNotIn('data-symbol="BKNG"', page)
                self.assertNotIn('data-selector-summary=', page)
                self.assertIn("Awaiting local verification", page)
        self.assertEqual(self.cloud.call_count, 3)
        summary = scanner_page(frame="cloud")
        self.assertIn('PARR · No verified local setup', summary)
        self.assertNotIn('signal=PARR', summary)
        self.assertEqual(watchlist_dashboard.watchlist_symbols("all"), (["PARR"], ""))
        self.load_watchlist.assert_not_called()

    def test_each_frame_needs_its_own_confirmation_and_only_active_cloud_rows_link_to_charts(self):
        snapshot = self.plans()
        snapshot["plans"][1]["checked"] = 0
        page = scanner_page("BKNG")
        self.assertIn('All <span>2</span>', page)
        self.assertIn('Daily <span>2</span>', page)
        self.assertIn('Weekly <span>0</span>', page)
        self.assertIn("Daily · Deferred", page)
        self.assertIn("Daily candlesticks", page)
        self.assertNotIn("Show weekly chart", page)
        self.assertIn("Awaiting local verification", scanner_page("BKNG", "weekly"))
        cloud = scanner_page(frame="cloud")
        self.assertIn('href="/?frame=daily&amp;signal=BKNG"', cloud)
        self.assertNotIn('href="/?frame=weekly&amp;signal=BKNG"', cloud)

    def test_stale_mismatched_removed_or_incomplete_setups_are_not_active(self):
        snapshot = self.plans()
        plan = snapshot["plans"][1]
        evidence = plan["evidence"]
        for change in (dict(checked=0), dict(checked=time.time() - SCAN_INTERVAL - 181),
                       dict(checked=time.time() + 60), dict(state="removed"), dict(bar=self.stamp + 1),
                       dict(evidence=None), dict(evidence=dict(evidence, strategy=DAILY)),
                       dict(evidence=dict(evidence, symbol="AAPL")), dict(evidence=dict(evidence, candles=[])),
                       dict(evidence=dict(evidence, events=[dict(evidence["events"][0], blocked="overlap")])),
                       dict(entry="1.00")):
            with self.subTest(changed=list(change)):
                snapshot["plans"] = [dict(plan, **change)]
                self.assertNotIn('data-symbol="BKNG"', scanner_page(frame="weekly"))
        snapshot["plans"] = [dict(plan, checked=time.time() - SCAN_INTERVAL - 60)]
        self.assertIn("Weekly candlesticks", scanner_page(frame="weekly"))
        snapshot["removed"].append(dict(plan, removed_at=time.time()))
        self.assertNotIn('data-symbol="BKNG"', scanner_page(frame="weekly"))

    def test_verified_candles_show_without_risk_until_a_screened_plan_takes_priority(self):
        snapshot = self.plans()
        plan = snapshot["plans"][1]
        snapshot["plans"] = []
        snapshot["verified"] = [dict(plan, state="verifying", detail="Waiting for market screening.")]
        page = scanner_page("BKNG")
        self.assertIn("Weekly candlesticks", page)
        self.assertIn("Weekly · Awaiting screening", page)
        self.assertNotIn("Risk Agent", page)
        self.cloud.side_effect = AlpacaError("offline")
        offline = scanner_page("BKNG")
        self.assertIn("Showing local scan results.", offline)
        self.assertIn("Weekly candlesticks", offline)
        self.assertEqual(watchlist_dashboard.watchlist_symbols("weekly")[0], [])
        snapshot["plans"] = [plan]
        page = scanner_page("BKNG")
        self.assertIn("Weekly · Would select", page)
        self.assertIn("Risk Agent", page)

    def test_refresh_replaces_cloud_membership_and_invalidates_the_ticker_list(self):
        self.plans()
        self.cloud.return_value = {"daily": [], "weekly": ["BKNG"]}
        first = scanner_page("BKNG", "weekly")
        self.cloud.return_value = {"daily": [], "weekly": ["PARR"]}
        second = scanner_page("BKNG", "weekly")
        self.assertIn("Weekly candlesticks", first)
        self.assertNotIn('data-symbol="BKNG"', second)
        self.assertNotIn('data-symbol="PARR"', second)
        self.assertIn("Awaiting local verification", second)
        revision = lambda page: page.split('id="setup" data-snapshot="')[1].split('"')[0]
        self.assertNotEqual(revision(first), revision(second))

    def test_cloud_view_distinguishes_unpublished_empty_and_unavailable(self):
        with patch("watchlist_dashboard.read_selector_watchlists",
                   side_effect=[{"daily": []}, AlpacaError("offline")]):
            page = scanner_page(frame="cloud")
            self.assertIn("<h2>DR1 Weekly</h2><p>Awaiting first sync.", page)
            self.assertIn("<h2>DR1 Daily</h2><p>No tickers in this watchlist.", page)
            unavailable = scanner_page()
            self.assertIn("Cloud watchlists unavailable. offline", unavailable)
            self.assertNotIn("No tickers in this watchlist", unavailable)

    def test_local_fallback_is_labelled_and_only_used_when_the_broker_read_fails(self):
        self.plans()["plans"][2]["checked"] = 0
        self.cloud.side_effect = [AlpacaError("offline"), {"daily": [], "weekly": []}]
        offline = scanner_page()
        self.assertIn("Cloud watchlists unavailable. offline Showing local scan results.", offline)
        self.assertIn('data-symbol="BKNG"', offline)
        self.assertNotIn('data-symbol="AAPL"', offline)
        empty = scanner_page()
        self.assertNotIn('data-symbol="BKNG"', empty)
        self.assertIn("No active plans in this watchlist", empty)

    def test_empty_selector_and_separate_alpaca_watchlist(self):
        self.plans()["plans"] = []
        self.cloud.return_value = {"daily": [], "weekly": []}
        self.assertIn("No active plans", scanner_page())
        self.load_watchlist.assert_not_called()
        self.load_watchlist.return_value["symbols"] = ["MSFT"]
        with patch("watchlist_dashboard.chart_data", return_value=([], None, None)):
            page = scanner_page(frame="legacy")
        self.assertIn("Open daily and weekly watchlists", page)
        self.assertIn("Membership cannot trigger an order", page)
        self.assertIn('href="/?signal=MSFT&amp;frame=legacy" aria-current="true"', page)

    def test_price_levels_and_signal_snapshot(self):
        self.assertEqual(self.evidence["lp_time"], self.bars[1][0])
        chart = signal_detail("BKNG", self.stamp, self.evidence)
        for value in ("LP 101.00", "Sell stop 100.00", "Pullback buy limit 103.33", "Planned target 109.99",
                      "Bullish Pin", "$102.55 to $105.00", "06 Jan 1970 closed at", "$100.50, below the $101.00 LP"):
            self.assertIn(value, chart)
        self.assertEqual(chart.count("<g><title>"), 7)
        self.assertNotIn("Buy fill", chart)
        self.assertIn("<title>LP retest 04 Jan 1970 at $101.00</title>", chart)
        self.assertIn("LP retest reached $101.00 on 04 Jan 1970", chart)
        self.assertIn("rebounded from LP on 03 Jan 1970", chart)

    def test_chart_without_retest_evidence_does_not_claim_a_second_touch(self):
        evidence = self.evidence.copy()
        for field in ("lp_retest_time", "lp_retest_low", "lp_departure_time"):
            del evidence[field]
        chart = signal_detail("BKNG", self.stamp, evidence)
        self.assertIn("LP 101.00", chart)
        self.assertNotIn("retest", chart)

    def test_previous_weekly_strategy_requires_reevaluation(self):
        evidence = dict(self.evidence, strategy="dr1-weekly-52w-v1")
        chart = signal_detail("BKNG", self.stamp, evidence)
        self.assertIn("Awaiting evaluation under the current DR1 rules", chart)
        self.assertNotIn("Daily candles", chart)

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
                    page = scanner_page(requested, "legacy")
                    self.assertIn('data-symbol="BKNG"', page)
                    self.assertIn('data-symbol="MSFT"', page)
                    self.assertIn(f'href="/?signal={expected}&amp;frame=legacy" aria-current="true"', page)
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
            page = scanner_page("CHEAP", "legacy")
        self.assertIn('data-symbol="CHEAP"', page)
        self.assertIn('data-symbol="OLD"', page)
        self.assertIn("No confirmed setup in the current chart window", page)
        self.assertIn("<h2>CHEAP</h2>", page)
        self.assertIn('<svg class="candles"', page)

    def test_empty_and_missing_watchlists_do_not_invent_sample_tickers(self):
        for exists, message in ((True, "Alpaca DR1 list is empty"), (False, "No DR1 watchlist saved in Alpaca")):
            with self.subTest(exists=exists):
                watchlist_dashboard._watchlist.cache_clear()
                self.load_watchlist.return_value = dict(symbols=[], exists=exists)
                with patch("watchlist_dashboard.chart_data") as chart:
                    page = scanner_page("AAPL", "legacy")
                self.assertIn(message, page)
                self.assertNotIn("monitor.py", page)
                self.assertNotIn('data-symbol="AAPL"', page)
                self.assertNotIn('data-quote-symbol=', page)
                chart.assert_not_called()

    def test_failed_refresh_reports_unavailable_instead_of_an_empty_or_saved_list(self):
        self.load_watchlist.side_effect = [dict(symbols=["BKNG"], exists=True),
                                          AlpacaError("offline <retry>")]
        with (patch("watchlist_dashboard.time.monotonic", return_value=30),
              patch("watchlist_dashboard.chart_data", return_value=(self.bars, self.evidence, None))):
            self.assertIn('data-symbol="BKNG"', scanner_page(frame="legacy"))
        with (patch("watchlist_dashboard.time.monotonic", return_value=60),
              patch("watchlist_dashboard.chart_data") as chart):
            page = scanner_page(frame="legacy")
        self.assertIn("Watchlist unavailable", page)
        self.assertIn("offline &lt;retry&gt;", page)
        self.assertNotIn('data-symbol="BKNG"', page)
        self.assertNotIn("Alpaca DR1 list is empty", page)
        chart.assert_not_called()

    def test_chart_outage_keeps_the_selected_broker_member(self):
        self.load_watchlist.return_value = dict(symbols=["MSFT"], exists=True)
        with patch("watchlist_dashboard.chart_data", side_effect=OSError("offline")):
            page = scanner_page("MSFT", "legacy")
        self.assertIn('href="/?signal=MSFT&amp;frame=legacy" aria-current="true"', page)
        self.assert_workspace(page, "MSFT", "unavailable")
        self.assertIn("remains in the DR1 watchlist", page)

    def test_rows_show_broker_buy_status_or_an_explicit_missing_order(self):
        self.load_watchlist.return_value = dict(symbols=["AAPL", "BKNG", "MSFT"], exists=True)
        self.entry_orders.return_value = {"AAPL": {"status": "accepted"}, "BKNG": {"status": "filled"}}
        with patch("watchlist_dashboard.chart_data", return_value=(self.bars, None, None)):
            page = scanner_page(frame="legacy")
            self.assertIn("2 of 3 tickers", page)
            for status in ("Latest DR1 buy · Accepted", "Latest DR1 buy · Filled", "No DR1 buy order"):
                self.assertIn(status, page)
            self.assertNotIn("monitoring", page.lower())
            self.entry_orders.side_effect = AlpacaError("offline")
            page = scanner_page(frame="legacy")
        self.assertIn("Order status unavailable", page)
        self.assertNotIn("No DR1 buy order", page)
        self.assertIn('data-symbol="AAPL"', page)
