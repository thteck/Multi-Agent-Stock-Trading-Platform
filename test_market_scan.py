import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from market_scan import ELIGIBLE, evaluate, migrate_screen, positive_amount, refresh_screen, run_market, screen_params, scanner_lock
from dashboard import FIXTURE
from dr1 import scan
from weekly import STRATEGY
from signal_chart import signal_detail


@patch.dict("os.environ", DR1_SIGNAL_MODE="rules")
class ScanTests(unittest.TestCase):
    def test_fundamental_outage_checks_all_listings_and_keeps_screen_limits(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"market.sqlite3"
            with (patch("market_scan.universe", return_value={"SMALL"}),
                  patch("market_scan.stock_fundamentals", side_effect=OSError("Nasdaq unavailable")),
                  patch("market_scan.yahoo_fundamentals", return_value={"SMALL": (1e9, 100)}) as fallback):
                self.assertEqual(run_market(path, once=True), 0)
                self.assertEqual(fallback.call_args.args[0], {"SMALL"})
            with closing(sqlite3.connect(path)) as db:
                status = dict(db.execute("SELECT name,value FROM worker_status"))
                self.assertEqual(status["listed_count"], "1")
                self.assertEqual(db.execute(f"SELECT count(*) FROM daily_market_scan WHERE {ELIGIBLE}",
                                            screen_params(time.time())).fetchone()[0], 0)
                self.assertEqual(status["execution_status"], "Paper submission disabled.")

    def test_one_pass_checks_every_eligible_stock_across_batches(self):
        from urllib.parse import urlsplit
        symbols = {"STK"+suffix for suffix in "ABCDEFGHI"}
        requested = []
        def feed(url):
            symbol = urlsplit(url).path.rsplit('/', 1)[-1]
            requested.append(symbol)
            quotes = dict(zip(("open", "high", "low", "close"), zip(*FIXTURE[:7])), volume=[1000000]*7)
            chart = dict(meta=dict(symbol=symbol, instrumentType="EQUITY", currency="USD"),
                         timestamp=[(1+i*7)*86400 for i in range(7)], indicators={"quote": [quotes]})
            return json.dumps({"chart": {"result": [chart]}})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"market.sqlite3"
            with (patch("market_scan.universe", return_value=symbols),
                  patch("market_scan.stock_fundamentals", return_value={s:(3e9,104) for s in symbols}),
                  patch("market_scan.read_url", side_effect=feed),
                  patch("market_scan.time.time", return_value=44*86400), patch("market_scan.time.sleep")):
                self.assertEqual(run_market(path, once=True), 0)
            self.assertCountEqual(requested, symbols)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute("SELECT state,count(*) FROM daily_market_scan GROUP BY state").fetchall(),
                                 [("match", 9)])
                self.assertEqual(db.execute("SELECT count(DISTINCT symbol) FROM paper_account_bars").fetchone()[0],9)

    def test_scanner_lock_rejects_duplicate_worker_and_releases_after_error(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"market.sqlite3"
            with self.assertRaisesRegex(ValueError, "worker failed"):
                with scanner_lock(path):
                    with self.assertRaisesRegex(RuntimeError, "already running"):
                        with scanner_lock(path):
                            self.fail("Duplicate worker acquired the database")
                    raise ValueError("worker failed")
            with scanner_lock(path):
                pass

    def test_restart_rescreens_recent_symbols_and_one_pass_executes_new_results(self):
        symbols = {'AAA', 'BBB', 'CCC', 'DDD', 'EEE'}
        snapshots = []
        def execution_check(db, *, allow_entries):
            snapshots.append((allow_entries, db.execute(
                'SELECT count(*) FROM daily_market_scan WHERE checked > 0').fetchone()[0]))
            return 'Paper execution checked.'
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'market.sqlite3'
            with (patch('market_scan.universe', return_value=symbols) as listings,
                  patch('market_scan.stock_fundamentals', return_value={s: (3e9, 100) for s in symbols}),
                  patch('market_scan.inspect_symbol', return_value=('clear', None, None, [], None, False)) as inspect,
                  patch('execution.execute_pending', side_effect=execution_check),
                  patch('market_scan.time.time', return_value=1800000000), patch('market_scan.time.sleep')):
                for _ in range(2):
                    snapshots.clear()
                    self.assertEqual(run_market(path, once=True, submit_paper=True), 0)
                    self.assertEqual(snapshots[0], (True, 0))  # No saved result can execute at startup.
                    self.assertEqual(snapshots[-1], (True, len(symbols)))
                self.assertEqual(listings.call_count, 2)
                self.assertEqual(inspect.call_count, 2 * len(symbols))

    def test_cached_screen_cannot_enable_new_entries_after_refresh_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'market.sqlite3'
            with (patch('market_scan.universe', return_value={'AAA'}),
                  patch('market_scan.stock_fundamentals', return_value={'AAA': (3e9, 100)}),
                  patch('market_scan.inspect_symbol', return_value=('clear', None, None, [], None, False)),
                  patch('market_scan.time.time', return_value=1800000000), patch('market_scan.time.sleep')):
                self.assertEqual(run_market(path, once=True), 0)
                with (patch('market_scan.universe', side_effect=OSError('offline')),
                      patch('execution.execute_pending', return_value='Paused') as execute):
                    self.assertEqual(run_market(path, once=True, submit_paper=True), 1)
                    self.assertTrue(execute.called)
                    self.assertTrue(all(c.kwargs['allow_entries'] is False for c in execute.call_args_list))

    def test_total_feed_failure_is_saved_in_legacy_worker_status(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"market.sqlite3"
            with patch("market_scan.universe", side_effect=OSError("Listings offline")):
                self.assertEqual(run_market(path, once=True), 1)
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(dict(db.execute("SELECT name,value FROM worker_status"))["screen_error"],
                                 "Listings offline")

    @patch.dict("os.environ", DR1_MIN_MARKET_CAP_USD="2000000000", DR1_MIN_SHARE_PRICE_USD="10")
    def test_price_and_cap_are_independent_and_missing_data_expires(self):
        now = 1000000
        cap = 2_000_000_000
        fundamentals = {"EDGE": (cap, 10), "SMALL": (cap-1, 100), "CHEAP": (cap*2, 9.99)}
        symbols = set(fundamentals) | {"UNKNOWN"}
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE daily_market_scan(symbol TEXT PRIMARY KEY)")
            migrate_screen(db)
            refresh_screen(db, symbols, fundamentals, now)
            sql = f"SELECT symbol FROM daily_market_scan WHERE {ELIGIBLE}"
            self.assertEqual(db.execute(sql, screen_params(now)).fetchall(), [("EDGE",)])
            self.assertEqual(db.execute(sql, screen_params(now+172801)).fetchall(), [])
            del fundamentals["EDGE"]
            refresh_screen(db, symbols, fundamentals, now+86400)
            self.assertEqual(db.execute(sql, screen_params(now+86400)).fetchall(), [])
        self.assertEqual(positive_amount("$2,500.50"), 2500.50)
        for value in ("N/A", "NaN", "inf", "", None):
            self.assertIsNone(positive_amount(value))

    def test_latest_completed_match(self):
        bars = [[86400*i, l, h, o, c, 1] for i, (o,h,l,c) in enumerate(FIXTURE[:8])]
        state, stamp, evidence = evaluate(bars, 7*86400)
        self.assertEqual((state, stamp), ("match", 6*86400))
        self.assertEqual(json.loads(evidence)["support"], "101.00")
        self.assertEqual(json.loads(evidence)["candles"][-1][0], stamp)
        self.assertEqual(evaluate(bars[1:], 7*86400)[0], "insufficient")
        self.assertEqual(json.loads(evaluate(bars, 8*86400)[2])["events"][0]["kind"], "buy")

    def test_gap_and_duplicate_cannot_form_an_lp(self):
        bars = [[86400*i, l, h, o, c, 1] for i, (o,h,l,c) in enumerate(FIXTURE[:7])]
        self.assertEqual(evaluate(bars + [bars[-1]], 10**8)[0], "insufficient")
        bars[-1][0] += 9*86400
        self.assertEqual(evaluate(bars, 10**8)[0], "insufficient")

    def test_observed_buy_and_sell_keep_the_confirmation_snapshot(self):
        bars = [[86400*i, l, h, o, c, 1] for i, (o,h,l,c) in enumerate(FIXTURE)]
        snapshot = json.loads(evaluate(bars[:7], 10**8)[2])["candles"]
        for n, kind, value in [(8, "buy", "103.33"), (10, "sell", "109.99")]:
            state, stamp, data = evaluate(bars[:n], 10**8)
            self.assertEqual((state, stamp), ("match", bars[n-1][0]))
            evidence = json.loads(data)
            event, = evidence["events"]
            self.assertEqual((event["kind"], event["price"], event["signal_time"]), (kind, value, bars[6][0]))
            self.assertEqual(evidence["candles"], snapshot)
            self.assertEqual([b[0] for b in evidence["following_candles"]], [b[0] for b in bars[7:n]])
        self.assertEqual(evaluate(bars[:9], 10**8)[0], "clear")
        self.assertEqual(evaluate(bars, 10**8)[0], "clear")

    def test_market_scan_records_both_sides_of_same_bar_round_trip(self):
        bars = [[86400*i, l, h, o, c, 1] for i, (o,h,l,c) in enumerate(FIXTURE[:7])]
        bars.append([7*86400, 99, 116, 104, 106, 1])
        payload = json.loads(evaluate(bars, 10**8)[2])
        self.assertEqual([e["kind"] for e in payload["events"]], ["buy", "sell"])
        self.assertEqual(payload["events"][1]["reason"], "stop")

    def test_chart_marks_actual_gap_exit_and_retains_the_planned_stop(self):
        bars = [[86400*i, l, h, o, c, 1] for i, (o,h,l,c) in enumerate(FIXTURE[:8])]
        bars.append([8*86400, 95, 99, 97, 98, 1])
        state, stamp, payload = evaluate(bars, 10**8)
        self.assertEqual(state, "match")
        chart = signal_detail("TEST", stamp, json.loads(payload))
        self.assertIn("Sell stop 100.00", chart)
        self.assertIn("Sell fill 09 Jan 1970 at $97.00", chart)

    def test_chart_distinguishes_the_filled_pullback_target_from_the_planned_target(self):
        bars = [[86400*i, l, h, o, c, 1] for i, (o,h,l,c) in enumerate(FIXTURE[:7])]
        bars.append([7*86400, 102, 109.25, 103, 108, 1])
        _, stamp, payload = evaluate(bars, 10**8)
        chart = signal_detail("TEST", stamp, json.loads(payload))
        self.assertIn("Planned target 109.99", chart)
        self.assertIn("target at fill $109.00", chart)
        self.assertIn("Sell fill 08 Jan 1970 at $109.00", chart)

    def test_new_setup_on_exit_date_keeps_the_chart_linked_to_the_sold_trade(self):
        bars = [[86400*i, l, h, o, c, 1] for i, (o,h,l,c) in enumerate(FIXTURE[:10])]
        rows = [dict(time=t, low=l, high=h, open=o, close=c) for t,l,h,o,c,_ in bars]
        annotated, matches = scan(rows)
        latest = rows[-1]["time"]
        new = dict(matches[0], time=latest, entry_type="breakout", entry="110.01", entry_floor="107.50",
                   stop="104.99", target="120.05")
        annotated[-1].update(confirmed_entry=new["entry"], confirmed_stop=new["stop"],
                             confirmed_target=new["target"], confirmed_entry_type=new["entry_type"],
                             confirmed_entry_floor=new["entry_floor"])
        with patch("market_scan.scan", return_value=(annotated, [*matches, new])):
            evidence = json.loads(evaluate(bars, 10**8)[2])
        self.assertEqual(evidence["time"], matches[0]["time"])
        self.assertEqual([e["kind"] for e in evidence["events"]], ["sell", "setup"])
        chart = signal_detail("TEST", latest, evidence)
        self.assertIn("Sell fill 10 Jan 1970 at $109.99", chart)
        self.assertIn("Buy trigger $110.01", chart)

    def test_below_floor_confirmation_never_creates_later_buy_or_sell(self):
        bars = [[86400*i, l, h, o, c, 1] for i, (o,h,l,c) in enumerate(FIXTURE)]
        self.assertEqual(evaluate(bars[:7], 10**8, price_floor=104)[0], "below_price")
        self.assertEqual(evaluate(bars[:9], 10**8, price_floor=104)[0], "clear")
        self.assertEqual(evaluate(bars, 10**8, price_floor=104)[0], "clear")

    def test_worker_rechecks_old_results_and_publishes_the_actual_exit(self):
        bars = FIXTURE[:10]  # The last completed session is the new target fill.
        columns = list(zip(*bars))
        quotes = dict(zip(("open","high","low","close"), columns), volume=[100] * len(bars))
        chart = dict(meta=dict(symbol="AAPL", instrumentType="EQUITY", currency="USD"),
                     timestamp=[(1+i*7)*86400 for i in range(len(bars))], indicators={"quote": [quotes]})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"market.sqlite3"
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("""CREATE TABLE daily_market_scan(symbol TEXT PRIMARY KEY, checked INTEGER,
                    state TEXT, bar INTEGER, evidence TEXT, market_cap REAL, last_price REAL, screened_at INTEGER)""")
                db.execute("""INSERT INTO daily_market_scan VALUES ('AAPL',0,'match',1,'{"close":"99"}',3e9,100,0)""")
            with (patch("market_scan.universe", return_value={"AAPL"}),
                  patch("market_scan.stock_fundamentals", return_value={"AAPL": (3e9, 114)}),
                  patch("market_scan.read_url", return_value=json.dumps({"chart":{"result":[chart]}})),
                  patch("market_scan.time.time", return_value=65*86400), patch("market_scan.time.sleep")):
                self.assertEqual(run_market(path, once=True), 0)
            with closing(sqlite3.connect(path)) as db:
                state, strategy, bar, raw = db.execute("SELECT state,strategy,bar,evidence FROM daily_market_scan").fetchone()
                self.assertEqual((state, strategy), ("match", STRATEGY))
                evidence = json.loads(raw)
                event, = evidence["events"]
                self.assertEqual((event["kind"], event["reason"], event["entry"], event["price"]),
                                 ("sell", "target", "103.33", "109.99"))
                chart = signal_detail("AAPL", bar, evidence)
                self.assertIn("Buy fill 20 Feb 1970 at $103.33", chart)
                self.assertIn("Sell fill 06 Mar 1970 at $109.99", chart)
