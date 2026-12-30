import unittest
from unittest.mock import Mock, patch

from market_fundamentals import BATCH_SIZE, yahoo_fundamentals


def quote(symbol, **fields):
    return dict(dict(symbol=symbol,quoteType="EQUITY",currency="USD",marketCap=3e9,regularMarketPrice=100),**fields)


class FundamentalsTests(unittest.TestCase):
    def test_every_requested_listing_is_fetched_beyond_the_first_page(self):
        symbols = {f"STOCK{i:04d}" for i in range(BATCH_SIZE * 2 + 7)}
        requested = []
        def fetch(batch):
            requested.extend(batch)
            self.assertLessEqual(len(batch),BATCH_SIZE)
            return [quote(symbol) for symbol in batch]
        progress = Mock()
        with patch("market_fundamentals.YahooQuotes") as session:
            session.return_value.quotes.side_effect = fetch
            result = yahoo_fundamentals(symbols, progress)
        self.assertEqual(set(result),symbols)
        self.assertCountEqual(requested,symbols)
        progress.assert_called_with(len(symbols),len(symbols))

    def test_only_supported_equities_with_complete_fundamentals_are_eligible(self):
        rows = [quote("AAPL"),quote("SPY",quoteType="ETF"),quote("FOREX",currency="EUR"),
                quote("UNKNOWN",marketCap=None),quote("BAD",regularMarketPrice=float("nan")),quote("BRK.B")]
        with patch("market_fundamentals.YahooQuotes") as session:
            session.return_value.quotes.return_value = rows
            result = yahoo_fundamentals({"AAPL","SPY","FOREX","UNKNOWN","BAD","BRK-B","MISSING"})
        self.assertEqual(result,{"AAPL":(3e9,100),"BRK-B":(3e9,100)})

    def test_failed_later_batch_never_returns_a_partial_market_screen(self):
        with patch("market_fundamentals.YahooQuotes") as session:
            session.return_value.quotes.side_effect = [[quote("A")],OSError("offline")]
            with self.assertRaisesRegex(OSError,"offline"):
                yahoo_fundamentals({"A"} | {f"B{i:04d}" for i in range(BATCH_SIZE)})

    def test_unrequested_identity_and_empty_response_are_rejected(self):
        for rows in ([quote("OTHER")],[]):
            with self.subTest(rows=rows),patch("market_fundamentals.YahooQuotes") as session:
                session.return_value.quotes.return_value = rows
                with self.assertRaises(ValueError):yahoo_fundamentals({"AAPL"})
