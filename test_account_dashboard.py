import sqlite3
import tempfile
import unittest
from contextlib import closing
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from dashboard import FIXTURE, Handler
from monitor import collect


class AccountDashboardTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", DR1_SIGNAL_MODE="rules", LANGFUSE_TRACING_ENABLED="false"))
        directory = self.enterContext(tempfile.TemporaryDirectory())
        path = Path(directory) / "market.sqlite3"
        self.db = self.enterContext(closing(sqlite3.connect(path)))
        self.enterContext(patch("dashboard.DB", path))
        self.enterContext(patch("dashboard.benchmark_chart", return_value=""))
        self.enterContext(patch.object(Handler, "log_message"))
        for day, candle in enumerate(FIXTURE[:7]):
            self.collect_bar(day, candle)

    def collect_bar(self, day, candle, symbol="AAPL"):
        opening, high, low, close = candle
        collect(self.db, symbol, [(day*86400, low, high, opening, close, 100)], (day+1)*86400)

    def get_page(self, path):
        connection = Mock()
        connection.makefile.return_value = BytesIO(f"GET {path} HTTP/1.0\r\n\r\n".encode())
        response = bytearray()
        connection.sendall.side_effect = response.extend
        Handler(connection, ("127.0.0.1", 0), None)
        headers, body = response.decode().split("\r\n\r\n", 1)
        self.assertIn("200 OK", headers)
        return body

    def check_stage(self, active):
        pages = {}
        for path in ("/simulation/orders", "/simulation/trades", "/simulation/history"):
            pages[path] = self.get_page(path)
            self.assertEqual("<td>AAPL</td>" in pages[path], path == active, path)
            self.assertIn('href="/simulation/orders"', pages[path])
            self.assertIn(f'href="{path}" aria-current="page"', pages[path])
            self.assertNotIn("daily DR1 swing replay", pages[path])
        return pages.get(active)

    def test_pending_order_moves_to_open_trade_then_take_profit(self):
        orders = self.check_stage("/simulation/orders")
        self.assertIn("Pullback buy limit", orders)
        for value in ("1970-01-07", "103.33", "100.00", "109.99"):
            self.assertIn(f"<td>{value}</td>", orders)
        self.collect_bar(7, (103, 105, 102.9, 104))
        trades = self.check_stage("/simulation/trades")
        self.assertIn("<td>103.00</td>", trades)
        self.collect_bar(8, (106, 110, 104, 109))
        history = self.check_stage("/simulation/history")
        self.assertIn("<td>Take profit (TP)</td>", history)
        self.assertIn("<td>109.00</td>", history)
        self.assertEqual(self.get_page("/simulation/history"), history)

    def test_same_session_fill_and_stop(self):
        self.collect_bar(7, (104, 111, 99, 106))
        history = self.check_stage("/simulation/history")
        self.assertIn("<td>Stop loss (SL)</td>", history)
        self.assertIn("<td>100.00</td>", history)

    def test_unfilled_order_cancelled_before_entry(self):
        self.collect_bar(7, (110, 111, 104, 106))
        self.check_stage(None)

    def test_closed_trade_outlives_the_chart_window(self):
        for day, candle in enumerate(FIXTURE[7:], 7):
            self.collect_bar(day, candle)
        bars = [(day*86400, 112, 115, 114, 114, 100) for day in range(len(FIXTURE), 320)]
        collect(self.db, "AAPL", bars, 320*86400)
        history = self.check_stage("/simulation/history")
        self.assertEqual(history.count("<td>AAPL</td>"), 1)

    def test_pages_show_each_symbols_actual_stage_in_the_same_account(self):
        for day, candle in enumerate(FIXTURE[:7]):
            self.collect_bar(day, candle, "ORCL")
        orders = self.get_page("/simulation/orders")
        self.assertIn("<td>AAPL</td>", orders)
        self.assertIn("<td>ORCL</td>", orders)
        self.collect_bar(7, FIXTURE[7])
        self.collect_bar(7, (105, 109, 104, 106), "ORCL")
        self.assertIn("<td>ORCL</td>", self.get_page("/simulation/orders"))
        self.assertNotIn("<td>ORCL</td>", self.get_page("/simulation/trades"))
        self.collect_bar(8, (105, 110, 104, 109))
        self.collect_bar(8, FIXTURE[7], "ORCL")
        self.assertNotIn("<td>ORCL</td>", self.get_page("/simulation/orders"))
        self.assertIn("<td>ORCL</td>", self.get_page("/simulation/trades"))
        self.assertIn("<td>ORCL</td>", self.get_page("/simulation/trades"))
        closed = self.get_page("/simulation/history")
        self.assertIn("<td>AAPL</td>", closed)
        self.assertNotIn("<td>ORCL</td>", closed)
