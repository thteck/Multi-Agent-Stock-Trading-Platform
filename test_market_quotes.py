import io
import json
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from dashboard import latest_quote, scanner_page
from market_scan import scan_market
from monitor import collect, fetch_quote, parse_quote, record_quote


def chart(**changes):
    meta = dict(symbol="AAPL", currency="USD", instrumentType="EQUITY",
                regularMarketPrice=101.125, regularMarketTime=200001)
    meta.update(changes)
    day = dict(low=[95], high=[105], open=[103], close=[100], volume=[75])
    return {"chart": {"result": [{"meta": meta, "timestamp": [172800], "indicators": {"quote": [day]}}]}}


class MarketQuoteTests(unittest.TestCase):
    def test_dashboard_keeps_latest_quote_only_in_memory_without_sqlite(self):
        live = parse_quote(chart(), "AAPL")
        newest = dict(live, quote_time=200002, price=104)
        with (patch("dashboard._quote_memory", {}),
              patch("sqlite3.connect", side_effect=AssertionError("Quote lookup must not open SQLite"))):
            with patch("dashboard._feed_quote", return_value=dict(live, quote_time=200002, price=104)):
                self.assertEqual(latest_quote("AAPL"), dict(newest, source="feed"))
            with patch("dashboard._feed_quote", return_value=live):
                self.assertEqual(latest_quote("AAPL"), dict(newest, source="saved"))
            with patch("dashboard._feed_quote", return_value=None):
                self.assertEqual(latest_quote("AAPL"), dict(newest, source="saved"))
                self.assertEqual(latest_quote("MSFT"), dict(symbol="MSFT", source="unavailable"))
                with self.assertRaises(ValueError):
                    latest_quote("../AAPL")
                with patch("dashboard._quote_memory", {}):
                    self.assertEqual(latest_quote("AAPL"), dict(symbol="AAPL", source="unavailable"))

    def test_empty_watchlist_has_no_sample_quote_fallback(self):
        with (patch("watchlist_dashboard.read_snapshot", return_value=None),
              patch("watchlist_dashboard.alpaca.credentials", return_value=("key", "secret")),
              patch("watchlist_dashboard._watchlist", return_value=dict(symbols=[], exists=True)),
              patch("dashboard._feed_quote") as quote):
            page = scanner_page(frame="legacy")
        self.assertIn("Alpaca DR1 list is empty", page)
        self.assertNotIn('data-quote-symbol=', page)
        quote.assert_not_called()

    def test_valid_quote_uses_feed_price_timestamp_and_currency(self):
        self.assertEqual(parse_quote(chart(), "AAPL"), dict(symbol="AAPL", price=101.125,
                                                              quote_time=200001, currency="USD"))
        for changes in ({"regularMarketPrice": 0}, {"regularMarketPrice": float("nan")},
                        {"regularMarketPrice": float("inf")}, {"regularMarketPrice": True},
                        {"regularMarketTime": 0}, {"regularMarketTime": None}, {"regularMarketTime": 10**12},
                        {"currency": "CAD"}, {"instrumentType": "ETF"}, {"symbol": "ABC"}):
            with self.subTest(changes=changes):
                self.assertIsNone(parse_quote(chart(**changes), "AAPL"))

    def test_cache_only_moves_forward_even_when_daily_bar_is_in_progress(self):
        with closing(sqlite3.connect(":memory:")) as db:
            day = [(172800, 95, 105, 103, 100, 75)]
            quote = parse_quote(chart(), "AAPL")
            status = collect(db, "AAPL", day, 200002, quote)
            self.assertEqual(status["status"], "stale")
            self.assertEqual(db.execute("SELECT count(*) FROM daily_candles").fetchone(), (0,))
            record_quote(db, None)
            record_quote(db, dict(quote, quote_time=200000, price=95))
            self.assertEqual(db.execute("SELECT price,quote_time FROM market_quotes").fetchone(), (101.125, 200001))
            record_quote(db, dict(quote, quote_time=200002, price=102.25))
            self.assertEqual(db.execute("SELECT price,quote_time FROM market_quotes").fetchone(), (102.25, 200002))

    def test_scanner_records_quote_from_existing_request_while_no_signal(self):
        with (closing(sqlite3.connect(":memory:")) as db,
              patch("market_scan.universe", return_value={"AAPL"}),
              patch("market_scan.stock_fundamentals", return_value={"AAPL": (3e9, 100)}),
              patch("market_scan.time.sleep"), patch("market_scan.read_url", return_value=json.dumps(chart())) as fetch):
            self.assertEqual(scan_market(db, once=True), 0)
            fetch.assert_called_once()
            self.assertEqual(db.execute("SELECT symbol,price,currency,quote_time FROM market_quotes").fetchone(),
                             ("AAPL", 101.125, "USD", 200001))

    def test_on_demand_quote_and_invalid_symbol(self):
        raw = json.dumps(chart(symbol="BRK-B")).encode()
        with patch("monitor.urlopen", return_value=io.BytesIO(raw)) as request:
            self.assertIsNone(fetch_quote("../bad"))
            request.assert_not_called()
            self.assertEqual(fetch_quote("BRK-B")["symbol"], "BRK-B")
            self.assertIn("/chart/BRK-B?", request.call_args.args[0].full_url)
        with patch("monitor.urlopen", side_effect=TimeoutError):
            self.assertIsNone(fetch_quote("AAPL"))
