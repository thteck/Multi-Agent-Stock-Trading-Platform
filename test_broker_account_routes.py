"""Account navigation must display broker data, even if local replay data exists."""
import unittest
from html import unescape
from io import BytesIO
from unittest.mock import Mock, patch

from alpaca import AlpacaError
from dashboard import Handler


class BrokerAccountRoutesTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict('os.environ', LANGFUSE_TRACING_ENABLED='false'))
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
        self.orders = dict(self.snapshot, orders=self.snapshot['orders'] + self.history['closed_orders'], next_order_token=None)
        self.load_orders = self.enterContext(patch('alpaca_dashboard.load_orders', return_value=self.orders))

    def get(self, path):
        connection = Mock()
        connection.makefile.return_value = BytesIO(f'GET {path} HTTP/1.0\r\nHost: localhost:8765\r\n\r\n'.encode())
        response = bytearray()
        connection.sendall.side_effect = response.extend
        Handler(connection, ('127.0.0.1', 0), unittest.mock.Mock(server_port=8765))
        headers, body = response.decode().split('\r\n\r\n', 1)
        self.assertIn('200 OK', headers)
        self.assertIn('Cache-Control: no-store', headers)
        return body

    def test_account_routes_and_legacy_account_link_show_alpaca_values(self):
        with patch('alpaca_dashboard.load_snapshot', return_value=self.snapshot), \
                patch('alpaca_dashboard.load_history', return_value=self.history):
            for path, expected in (('/trades', 'BROKER-POSITION'),
                                   ('/orders', 'BROKER-ORDER'), ('/history', 'PAPER-ALPACA'),
                                   ('/?source=live', 'BROKER-POSITION')):
                with self.subTest(path=path):
                    body = self.get(path)
                    self.assertIn(expected, body)
                    self.assertIn('Alpaca', body)
                    self.assertNotIn('Starting equity', body)
                    if path != '/history':
                        self.assertNotIn('Win rate', body)
                        self.assertIn('Account balances', body)
                        self.assertIn('BROKER-POSITION', body)
                        self.assertIn('BROKER-ORDER', body)
                        self.assertIn('BROKER-CANCELLED', body)
                        self.assertIn('href="#positions"', body)
                        self.assertIn('href="#orders"', body)
                        self.assertLess(body.index('id="positions"'), body.index('id="orders"'))
                        self.assertIn('href="/orders" aria-current="page"', body)

    def test_broker_outage_never_falls_back_to_simulation(self):
        self.load_orders.side_effect = AlpacaError('broker unavailable')
        with patch('alpaca_dashboard.load_snapshot', side_effect=AlpacaError('broker unavailable')), \
                patch('alpaca_dashboard.load_history', side_effect=AlpacaError('broker unavailable')):
            for path in ('/orders', '/trades', '/history', '/?source=live'):
                with self.subTest(path=path):
                    body = self.get(path)
                    self.assertIn('broker unavailable', body)
                    self.assertNotIn('100,000', body)
                    self.assertNotIn('No open positions.', body)

    def test_orders_include_pending_and_held_records_without_filters_or_identifier_columns(self):
        self.orders['orders'] += [
            dict(symbol='PENDING-BUY', side='buy', status='new', qty='10', filled_qty='0', limit_price='50.00'),
            dict(symbol='HELD-STOP', side='sell', status='held', qty='10', filled_qty='0', stop_price='45.00')]
        body = self.get('/orders')
        self.load_orders.assert_called_with('all', None)
        for symbol in ('BROKER-ORDER', 'BROKER-CANCELLED', 'PENDING-BUY', 'HELD-STOP'):
            self.assertIn(symbol, body)
        for removed in ('Notional', 'Order ID', 'Client order ID', 'aria-label="Order status"', 'status='):
            self.assertNotIn(removed, body)
        self.assertIn('https://app.alpaca.markets/account/orders', body)
        self.assertNotIn('Automatic order submission is not enabled', body)

    def test_legacy_status_links_do_not_hide_pending_orders_and_pagination_has_no_filter(self):
        self.orders['next_order_token'] = 'next-id'
        for status in ('all', 'open', 'closed'):
            with self.subTest(status=status):
                body = unescape(self.get(f'/orders?status={status}&order_token=previous-id'))
                self.load_orders.assert_called_with('all', 'previous-id')
                self.assertIn('BROKER-ORDER', body)
                self.assertIn('BROKER-CANCELLED', body)
                self.assertIn('BROKER-POSITION', body)
                self.assertIn('href="/orders?order_token=next-id#orders"', body)
                self.assertIn('href="/orders#orders">Newest orders', body)
                self.assertNotIn('status=', body)

    def test_empty_older_order_page_preserves_positions_and_link_to_newest(self):
        self.orders['orders'] = []
        body = self.get('/trades?order_token=previous-id')
        self.load_orders.assert_called_with('all', 'previous-id')
        self.assertIn('BROKER-POSITION', body)
        self.assertIn('No older orders on this page.', body)
        self.assertIn('href="/orders#orders">Newest orders', body)

    def test_open_journal_excludes_unmatched_fills_and_cancelled_orders(self):
        with patch('alpaca_dashboard.load_snapshot', return_value=self.snapshot), \
                patch('alpaca_dashboard.load_history', return_value=self.history):
            body = self.get('/history')
        self.assertRegex(body, r'<details\b(?=[^>]*\bid="trade-journal")(?=[^>]*\bopen\b)[^>]*>\s*<summary\b')
        for text in ('Broker activity', 'Historical trade executions', 'Closed orders',
                     'BROKER-FILL', 'BROKER-CANCELLED'):
            self.assertNotIn(text, body)
        self.assertIn('<summary>Trade journal · 0 closed · USD</summary>', body)
        self.assertIn('<summary>Monthly summary · 0 months · USD</summary>', body)
        self.assertIn('No complete stock round trips', body)
        self.assertNotIn('<svg class="journal-plot"', body)

    def test_capacity_uses_current_positions_and_open_orders_on_older_journal_pages(self):
        self.snapshot['orders'].append(dict(self.snapshot['orders'][0], symbol='BROKER-POSITION'))
        with patch('alpaca_dashboard.load_snapshot', return_value=self.snapshot), \
                patch('alpaca_dashboard.load_history', return_value=self.history):
            body = self.get('/history?fill_token=older')
        self.assertIn('id="risk-capacity"', body)
        self.assertIn('Unoccupied portfolio slots · 3 of 5', body)
        self.assertIn('1 held · 1 reserved (BROKER-ORDER)', body)
        self.assertIn('1R = $1,000 (1% of $100,000 starting capital)', body)
        self.load_orders.assert_not_called()

    def test_journal_and_charts_summarise_completed_broker_trades(self):
        # A profitable partial entry, a loss and a flat trade close in the same month.
        events = [('AAA', 'buy', '1', '99.00'), ('AAA', 'buy', '2', '102.00'),
                  ('AAA', 'sell', '3', '105.00'), ('BBB', 'buy', '3', '20.40'),
                  ('BBB', 'sell', '3', '19.50'), ('CCC', 'buy', '1', '31.20'),
                  ('CCC', 'sell', '1', '31.20')]
        fills, orders = [], {}
        for index, (symbol, side, qty, price) in enumerate(events, 1):
            order_id = f'order-{symbol}-{side}'
            fills.append(dict(id=f'fill-{index}', activity_type='FILL', symbol=symbol, side=side,
                              qty=qty, price=price, order_id=order_id,
                              transaction_time=f'2026-11-{index:02d}T15:00:00Z'))
            orders[order_id] = dict(id=order_id, asset_class='us_equity', symbol=symbol, side=side, status='filled')
        history = dict(self.history, fills=fills[::-1], closed_orders=list(orders.values()))
        with patch('alpaca_dashboard.load_snapshot', return_value=self.snapshot), \
                patch('alpaca_dashboard.load_history', return_value=history):
            body = unescape(self.get('/history'))
        for heading in ('Trade journal', 'Monthly summary', 'Statistics', 'Cumulative P&L', 'Monthly realised P&L'):
            self.assertIn(heading, body)
        for value in ('<summary>Trade journal · 3 closed · USD</summary>', '12.00', '-2.70', '9.30',
                      '33.3%', 'Breakeven trades</dt><dd>1</dd>'):
            self.assertIn(value, body)
        self.assertRegex(body, r'<details\b[^>]*id="monthly-summary"[^>]*\bopen\b[^>]*>'
                               r'<summary>Monthly summary · 1 month · USD</summary>')
        monthly = body.split('id="monthly-summary"', 1)[1].split('</details>', 1)[0]
        self.assertIn('<tfoot><tr><th scope="row">Total</th><td>3</td>', monthly)
        self.assertIn('9.30', monthly)
        self.assertIn('Nov 26 · 9.30 USD</title>', body)
        self.assertIn('2026-11-07 · 9.30 USD</title>', body)

    def test_zero_pnl_trade_has_two_finite_charts(self):
        fill = dict(self.history['fills'][0], symbol='AAA', qty='1', price='14.00')
        close = dict(fill, id='fill-2', side='sell', transaction_time='2026-11-28T15:01:00Z')
        history = dict(self.history, fills=[close, fill], closed_orders=[])
        with patch('alpaca_dashboard.load_snapshot', return_value=self.snapshot), \
                patch('alpaca_dashboard.load_history', return_value=history):
            body = self.get('/history')
        self.assertIn('Breakeven trades</dt><dd>1</dd>', body)
        self.assertEqual(body.count('<svg class="journal-plot"'), 2)
        self.assertIn('2026-11-28 · 0.00 USD</title>', body)
        self.assertIn('Nov 26 · 0.00 USD</title>', body)
        self.assertNotRegex(body.lower(), r'(?:x|y|cx|cy|height|points)="[^"]*(?:nan|inf)')

    def test_journal_pages_link_to_older_and_newest_journal(self):
        self.history.update(next_fill_token='next-fill', next_order_token='next-order')
        with patch('alpaca_dashboard.load_snapshot', return_value=self.snapshot), \
                patch('alpaca_dashboard.load_history', return_value=self.history):
            body = unescape(self.get('/history?fill_token=fill-123&order_token=previous-order'))
        journal = body.split('id="trade-journal"', 1)[1].split('</details>', 1)[0]
        self.assertIn('href="/history?fill_token=next-fill#trade-journal"', journal)
        self.assertIn('href="/history#trade-journal"', journal)
        self.assertNotIn('order_token=', journal)
