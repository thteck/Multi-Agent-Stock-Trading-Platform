import json
import sqlite3
import unittest
from contextlib import closing
from decimal import Decimal
from unittest.mock import patch

from dashboard import FIXTURE
from dr1 import STRATEGY
from market_scan import evaluate, scan_market
from monitor import collect
from portfolio import has_table, initialise_account, load_account, record_sessions


def session(day, opening, high, low, close, *, order=False):
    row = dict(time=day*86400, open=opening, high=high, low=low, close=close)
    if order:
        row.update(confirmed_entry="100", confirmed_entry_type="breakout", confirmed_entry_floor="100",
                   confirmed_stop="99.99", confirmed_target="105")
    return row


class SharedAccountTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", DR1_SIGNAL_MODE="rules"))
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))

    def test_simultaneous_buys_use_one_cash_balance_and_next_day_sale_proceeds(self):
        initialise_account(self.db)
        plan = session(1, 100, 101, 99, 100, order=True)
        fill = session(2, 100, 102, 100, 101)
        for symbol in ("ZZZ", "AAA"):
            record_sessions(self.db, symbol, [plan, fill, fill], 0)
        ledger = load_account(self.db)
        self.assertEqual(set(ledger["positions"]), {"AAA"})
        self.assertEqual(ledger["positions"]["AAA"]["qty"], 1000)
        self.assertEqual((ledger["cash"], ledger["equity"]), (0, 101000))

        # A new order placed at yesterday's close cannot use today's proceeds.
        record_sessions(self.db, "MID", [session(2, 100, 101, 99, 100, order=True),
                                         session(3, 100, 102, 100, 101)], 0)
        record_sessions(self.db, "AAA", [session(3, 106, 110, 104, 108)], 0)
        ledger = load_account(self.db)
        self.assertEqual(ledger["positions"], {})
        trade, = ledger["history"]
        self.assertEqual((trade["symbol"], trade["reason"], trade["pnl"]), ("AAA", "gap target", 6000))
        self.assertEqual((ledger["cash"], ledger["equity"]), (106000, 106000))

    def test_missing_prices_keep_a_position_open_until_backfill(self):
        initialise_account(self.db)
        record_sessions(self.db, "ORCL", [session(1, 100, 101, 99, 100, order=True),
                                          session(2, 100, 102, 100, 101),
                                          session(11, 98, 100, 97, 98)], 0)
        self.assertIn("ORCL", load_account(self.db)["positions"])
        record_sessions(self.db, "ORCL", [session(6, 101, 102, 100, 101)], 0)
        trade, = load_account(self.db)["history"]
        self.assertEqual((trade["symbol"], trade["reason"], trade["exit"]), ("ORCL", "gap stop", 98))

    def test_legacy_targets_survive_read_only_replay_migration_and_retry(self):
        initialise_account(self.db)
        planned = dict(session(1, 104, 105, 101, 104), confirmed_entry="103.33", confirmed_stop="100",
                       confirmed_entry_type="pullback", confirmed_entry_floor="102.55", confirmed_target="110")
        fill = session(2, 103, 109.50, 102, 108)
        record_sessions(self.db, "OLD", [planned, fill], 0)
        self.db.execute("ALTER TABLE paper_account_bars DROP COLUMN reward_r")
        self.db.commit()
        before = load_account(self.db)
        self.assertEqual(before["positions"]["OLD"]["target"], 110)
        initialise_account(self.db)
        new_plan = dict(planned, confirmed_reward_r=2, confirmed_target="109.99")
        record_sessions(self.db, "OLD", [new_plan, fill], 0)
        self.assertEqual(load_account(self.db), before)
        record_sessions(self.db, "NEW", [new_plan, fill], 0)
        trade, = load_account(self.db)["history"]
        self.assertEqual((trade["symbol"], trade["stop"], trade["entry"], trade["exit"], trade["realised_r"]),
                         ("NEW", 100, 103, 109, 2))

    def test_current_market_snapshots_migrate_once_and_respect_the_reset(self):
        self.db.execute("CREATE TABLE daily_market_scan(symbol,strategy,state,evidence)")
        self.db.execute("CREATE TABLE paper_account(id,start_at)")
        self.db.execute("INSERT INTO paper_account VALUES (1,'1970-01-10T00:00:00+00:00')")
        for symbol, n, offset, version in (("ORCL", 7, 3, STRATEGY), ("COST", 8, 3, STRATEGY),
                                           ("EARLY", 10, 0, STRATEGY), ("OLD", 7, 3, "dr1-daily-v3")):
            bars = [[(i+offset)*86400,l,h,o,c,100] for i,(o,h,l,c) in enumerate(FIXTURE[:n])]
            _, _, payload = evaluate(bars, 12*86400)
            self.db.execute("INSERT INTO daily_market_scan VALUES (?,?,'match',?)", (symbol, version, payload))
        # A manually collected research feed cannot admit an unscreened order.
        extra = [[(i+3)*86400,l,h,o,c,100] for i,(o,h,l,c) in enumerate(FIXTURE[:7])]
        collect(self.db, "OFFSCREEN", extra, 12*86400)
        self.db.commit()
        before = load_account(self.db)
        self.assertEqual(set(before["pending"]), {"ORCL"})
        self.assertEqual(set(before["positions"]), {"COST"})
        self.assertEqual(before["history"], [])
        self.assertFalse(has_table(self.db, "paper_account_bars"))
        initialise_account(self.db)
        initialise_account(self.db)
        self.db.execute("UPDATE daily_market_scan SET state='clear',evidence=NULL")
        self.assertEqual(load_account(self.db), before)

    def poll_market(self, n, listed=True, *, day=None, screener_error=None):
        quotes = dict(zip(("open", "high", "low", "close"), zip(*FIXTURE[:n])), volume=[100]*n)
        data = dict(meta=dict(symbol="ORCL", instrumentType="EQUITY", currency="USD"),
                    timestamp=[(1+i*7)*86400 for i in range(n)], indicators={"quote": [quotes]})
        with (patch("market_scan.universe", side_effect=screener_error, return_value={"ORCL"} if listed else set()),
              patch("market_scan.stock_fundamentals", return_value={"ORCL": (3e9, 104)} if listed else {}),
              patch("market_scan.read_url", return_value=json.dumps({"chart": {"result": [data]}})),
              patch("market_scan.time.time", return_value=(2+(n-1)*7+(0 if day is None else day-n))*86400), patch("market_scan.time.sleep")):
            self.assertEqual(scan_market(self.db, once=True), 1 if screener_error else 0)
        return load_account(self.db)


    def test_market_worker_tracks_a_trade_after_its_stock_leaves_the_screen(self):
        self.assertEqual(set(self.poll_market(7, True)["pending"]), {"ORCL"})
        self.assertEqual(set(self.poll_market(8, False)["positions"]), {"ORCL"})
        self.assertEqual(set(self.poll_market(9, False)["positions"]), {"ORCL"})
        ledger = self.poll_market(10, False)
        trade, = ledger["history"]
        self.assertEqual((trade["symbol"], trade["entry"], trade["exit"]), ("ORCL", Decimal("103.33"), Decimal("109.99")))
        self.assertEqual(ledger["equity"], 101998)
        self.assertEqual(self.poll_market(10, False), ledger)

    def test_account_poll_preserves_last_screened_match_during_outage(self):
        self.poll_market(7)
        snapshot_sql = "SELECT state,bar,evidence FROM daily_market_scan WHERE symbol='ORCL'"
        original = self.db.execute(snapshot_sql).fetchone()
        self.assertEqual(original[0], "match")
        account = self.poll_market(8, day=11, screener_error=OSError("fundamentals unavailable"))
        self.assertIn("ORCL", account["positions"])
        self.assertEqual(self.db.execute(snapshot_sql).fetchone(), original)
        self.poll_market(9, day=12)
        self.assertEqual(self.db.execute(snapshot_sql).fetchone()[0], "clear")
