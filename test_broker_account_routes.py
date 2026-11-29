"""Account navigation must display broker data, even if local replay data exists."""
import unittest
from io import BytesIO
from unittest.mock import Mock, patch

from alpaca import AlpacaError
from dashboard import Handler


class BrokerAccountRoutesTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(Handler, 'log_message'))
        self.enterContext(patch('dashboard.sqlite3.connect', side_effect=AssertionError('Local account database read')))
        self.enterContext(patch('dashboard.load_account', side_effect=AssertionError('Simulator read')))
        self.enterContext(patch('dashboard.benchmark_chart', side_effect=AssertionError('Unrelated benchmark read')))
        self.enterContext(patch('dashboard.ibkr_overview', side_effect=AssertionError('IBKR read')))
        self.snapshot = dict(
            account=dict(id='alpaca-account', account_number='PAPER-ALPACA', currency='USD',
                         status='ACTIVE', equity='82341.25', cash='81234.50', buying_power='100000'),
            positions=[dict(symbol='BROKER-POSITION', side='long', qty='0.125', avg_entry_price='100.25',
                            current_price='110.50', market_value='13.8125', unrealized_pl='1.28125')],
            orders=[dict(id='open-order-1', symbol='BROKER-ORDER', side='buy', qty='0.5', filled_qty='0.125',
                         type='limit', time_in_force='day', status='partially_filled', limit_price='105.00',
                         submitted_at='2026-11-27T15:00:00Z')],
            fetched_at='2026-11-29T01:00:00+00:00', orders_truncated=False)
        self.history = dict(
            fills=[dict(id='fill-1', activity_type='FILL', transaction_time='2026-11-27T15:01:00Z',
                        symbol='BROKER-FILL', side='buy', qty='0.125', price='104.50',
                        order_id='closed-1', type='partial_fill', cum_qty='0.125', leaves_qty='0.375')],
            closed_orders=[dict(id='closed-1', symbol='BROKER-CANCELLED', side='buy', qty='0.5',
                                filled_qty='0.125', filled_avg_price='104.50', type='limit',
                                status='canceled', time_in_force='day', submitted_at='2026-11-27T15:00:00Z')],
            next_fill_token=None, next_order_token=None, fetched_at='2026-11-29T01:00:00+00:00')

    def get(self, path):
        connection = Mock()
        connection.makefile.return_value = BytesIO(f'GET {path} HTTP/1.0\r\n\r\n'.encode())
        response = bytearray()
        connection.sendall.side_effect = response.extend
        Handler(connection, ('127.0.0.1', 0), None)
        headers, body = response.decode().split('\r\n\r\n', 1)
        self.assertIn('200 OK', headers)
        self.assertIn('Cache-Control: no-store', headers)
        return body

    def test_account_routes_and_legacy_account_link_show_alpaca_values(self):
        with patch('alpaca_dashboard.load_snapshot', return_value=self.snapshot), \
                patch('alpaca_dashboard.load_history', return_value=self.history):
            for path, expected in (('/alpaca', 'BROKER-POSITION'), ('/trades', 'BROKER-POSITION'),
                                   ('/orders', 'BROKER-ORDER'), ('/history', 'BROKER-FILL'),
                                   ('/?source=live', 'BROKER-POSITION')):
                with self.subTest(path=path):
                    body = self.get(path)
                    self.assertIn(expected, body)
                    self.assertIn('Alpaca', body)
                    self.assertNotIn('Starting equity', body)
                    self.assertNotIn('Win rate', body)

    def test_broker_outage_never_falls_back_to_simulation(self):
        with patch('alpaca_dashboard.load_snapshot', side_effect=AlpacaError('broker unavailable')), \
                patch('alpaca_dashboard.load_history', side_effect=AlpacaError('broker unavailable')):
            for path in ('/alpaca', '/orders', '/trades', '/history', '/?source=live'):
                with self.subTest(path=path):
                    body = self.get(path)
                    self.assertIn('broker unavailable', body)
                    self.assertNotIn('100,000', body)
                    self.assertNotIn('No open positions.', body)

    def test_history_keeps_partial_executions_and_cancellations_distinct(self):
        with patch('alpaca_dashboard.load_snapshot', return_value=self.snapshot), \
                patch('alpaca_dashboard.load_history', return_value=self.history):
            body = self.get('/history')
        self.assertIn('BROKER-FILL', body)
        self.assertIn('BROKER-CANCELLED', body)
        self.assertIn('0.125', body)
        self.assertIn('canceled', body.lower())
        self.assertNotIn('Win rate', body)
        self.assertNotIn('Realised R', body)

    def test_history_passes_independent_pagination_cursors(self):
        with patch('alpaca_dashboard.load_snapshot', return_value=self.snapshot), \
                patch('alpaca_dashboard.load_history', return_value=self.history) as load:
            self.get('/history?fill_token=fill-123&order_token=11111111-1111-1111-1111-111111111111')
        load.assert_called_once_with(fill_token='fill-123', order_token='11111111-1111-1111-1111-111111111111')
