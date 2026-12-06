import json
import os
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import alpaca
from alpaca_dashboard import alpaca_overview


class AlpacaTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.config = Path(folder) / 'alpaca.local.json'
        self.enterContext(patch.object(alpaca, 'CONFIG', self.config))
        self.enterContext(patch.object(alpaca, '_cache', None))
        self.enterContext(patch.object(alpaca, '_history_cache', {}))
        self.enterContext(patch.object(alpaca, '_orders_cache', {}))

    def test_local_and_environment_credentials(self):
        self.config.write_text(json.dumps(dict(key_id='local', secret_key='secret')))
        self.assertEqual(alpaca.credentials(), ('local', 'secret'))
        with patch.dict(os.environ, dict(APCA_API_KEY_ID='env', APCA_API_SECRET_KEY='envsecret')):
            self.assertEqual(alpaca.credentials(), ('env', 'envsecret'))
        with patch.dict(os.environ, dict(APCA_API_KEY_ID='env')):
            with self.assertRaises(alpaca.AlpacaError):
                alpaca.credentials()

    def test_missing_malformed_and_header_injection_credentials(self):
        for raw in ('{}', '[]', '{', '{"key_id":"key\\nInjected: x","secret_key":"secret"}'):
            self.config.write_text(raw)
            with self.subTest(raw=raw), self.assertRaises(alpaca.AlpacaError):
                alpaca.credentials()

    def test_transport_is_get_only_fixed_paper_host_with_auth_headers(self):
        opener = MagicMock()
        opener.open.return_value.__enter__.return_value = BytesIO(b'{"id":"paper"}')
        with patch('alpaca.build_opener', return_value=opener):
            self.assertEqual(alpaca.get('/v2/account', ('key', 'secret')), {'id':'paper'})
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, 'https://paper-api.alpaca.markets/v2/account')
        self.assertEqual(request.method, 'GET')
        self.assertEqual(dict((k.lower(), v) for k,v in request.header_items())['apca-api-secret-key'], 'secret')
        with self.assertRaises(alpaca.AlpacaError):
            alpaca.get('https://api.alpaca.markets/v2/orders', ('key', 'secret'))
        with self.assertRaises(alpaca.AlpacaError):
            alpaca.NoRedirect().redirect_request(request, None, 302, '', {}, 'https://example.com')

    def test_transport_errors_do_not_disclose_remote_body_or_credentials(self):
        for error in (HTTPError('url',401,'secret',{},BytesIO(b'secret')), URLError('secret')):
            opener = Mock()
            opener.open.side_effect = error
            with patch('alpaca.build_opener', return_value=opener), self.assertRaises(alpaca.AlpacaError) as caught:
                alpaca.get('/v2/account', ('key', 'secret'))
            self.assertNotIn('secret', str(caught.exception))

    def test_snapshot_retrieves_all_orders_with_id_pagination_and_no_timestamp_loss(self):
        first = [dict(id=f'order-{i}', submitted_at='2026-11-27T15:00:00Z') for i in range(500)]
        last = [dict(first[-1]), dict(id='order-500', submitted_at='2026-11-27T15:00:00Z')]
        with patch('alpaca.get', side_effect=[{'id':'paper','currency':'USD'}, [], first, last]) as get:
            snapshot = alpaca.fetch_snapshot(('key','secret'))
        self.assertFalse(snapshot['orders_truncated'])
        self.assertEqual(len(snapshot['orders']), 501)
        self.assertEqual(snapshot['orders'][-1]['id'], 'order-500')
        query = parse_qs(urlsplit(get.call_args_list[-1].args[0]).query)
        self.assertEqual(query['before_order_id'], ['order-499'])
        self.assertNotIn('until', query)
        with patch('alpaca.get', side_effect=[{}, [], []]), self.assertRaises(alpaca.AlpacaError):
            alpaca.fetch_snapshot(('key','secret'))

    def test_open_order_pagination_rejects_missing_ids_and_repeated_pages(self):
        first = [dict(id=f'order-{i}') for i in range(500)]
        for pages in ([{}], first):
            with self.subTest(missing_id=pages == [{}]), patch('alpaca.get', return_value=pages), \
                    self.assertRaises(alpaca.AlpacaError):
                alpaca.open_orders(('key', 'secret'))

    def test_watchlist_status_uses_latest_strategy_parent_even_on_older_pages(self):
        parent = dict(side="buy", order_class="bracket", symbol="BRK.B", status="filled",
                      id="entry", client_order_id="dr1-" + "a"*40)
        first = [dict(parent, id=str(i), client_order_id="manual") for i in range(500)]
        first[0] = dict(parent, symbol="AAPL", status="new", id="newest")
        first[1] = dict(parent, symbol="AAPL")
        first[2] = dict(parent, side="sell", status="held")
        with patch('alpaca.get', side_effect=[first, [parent]]) as get:
            entries = alpaca.latest_dr1_entries(("key", "secret"), ["AAPL", "BRK-B", "MISSING"])
        self.assertEqual({s:o["id"] for s,o in entries.items()}, {"AAPL":"newest", "BRK-B":"entry"})
        params = parse_qs(urlsplit(get.call_args.args[0]).query)
        self.assertEqual(params["side"], ["buy"])
        self.assertEqual(params["symbols"], ["AAPL,BRK.B,MISSING"])
        self.assertEqual(params["before_order_id"], ["499"])

    def test_partial_open_order_result_is_not_returned_on_later_page_failure(self):
        first = [dict(id=f'order-{i}') for i in range(500)]
        with patch('alpaca.get', side_effect=[first, alpaca.AlpacaError('offline')]), \
                self.assertRaisesRegex(alpaca.AlpacaError, 'offline'):
            alpaca.open_orders(('key', 'secret'))

    def test_history_uses_distinct_activity_and_order_cursors(self):
        fills = [dict(id=f'activity-{i}', activity_type='FILL', qty='0.125') for i in range(100)]
        orders = [dict(id=f'closed-{i}', status='canceled', filled_qty='0.125') for i in range(100)]
        with patch('alpaca.get', side_effect=[fills, orders]) as get:
            history = alpaca.fetch_history(('key','secret'), 'activity-start', 'order-start')
        self.assertEqual(history['fills'], fills)
        self.assertEqual(history['closed_orders'], orders)
        self.assertEqual(history['next_fill_token'], 'activity-99')
        self.assertEqual(history['next_order_token'], 'closed-99')
        fill_url, order_url = [call.args[0] for call in get.call_args_list]
        self.assertEqual(urlsplit(fill_url).path, '/v2/account/activities/FILL')
        self.assertEqual(parse_qs(urlsplit(fill_url).query)['page_token'], ['activity-start'])
        self.assertEqual(parse_qs(urlsplit(order_url).query)['before_order_id'], ['order-start'])
        self.assertEqual(parse_qs(urlsplit(order_url).query)['status'], ['closed'])

    def test_history_rejects_non_fills_and_nonadvancing_cursor(self):
        with patch('alpaca.get', return_value=[dict(id='activity-1', activity_type='DIV')]), \
                self.assertRaises(alpaca.AlpacaError):
            alpaca.fetch_history(('key', 'secret'))
        fills = [dict(id=f'activity-{i}', activity_type='FILL') for i in range(100)]
        with patch('alpaca.get', side_effect=[fills, []]), self.assertRaises(alpaca.AlpacaError):
            alpaca.fetch_history(('key', 'secret'), fill_token='activity-99')

    def test_cursor_and_request_validation_prevents_query_or_host_injection(self):
        for token in ('x&status=all', 'https://example.com', 'id\nsecret', '<script>', 'x' * 513):
            with self.subTest(token=token), patch('alpaca.get') as get, self.assertRaises(alpaca.AlpacaError):
                alpaca.fetch_history(('key','secret'), fill_token=token)
            get.assert_not_called()
        paths = ('//example.com/v2/account', '/v2/orders?status=open&status=closed',
                 '/v2/orders?status=bogus', '/v2/orders?status=open&limit=501',
                 '/v2/account/activities/FILL?page_size=101',
                 '/v2/account/activities/FILL?page_token=x%26status%3Dall')
        for path in paths:
            with self.subTest(path=path), patch('alpaca.build_opener') as opener, \
                    self.assertRaises(alpaca.AlpacaError):
                alpaca.get(path, ('key', 'secret'))
            opener.assert_not_called()

    def test_order_page_includes_all_broker_statuses_and_paginates_by_id(self):
        orders = [dict(id=f'order-{i}', status=('filled', 'new', 'held', 'canceled')[i % 4]) for i in range(100)]
        positions = [dict(symbol="AAA", qty="1.5")]
        with patch('alpaca.get', side_effect=[dict(id='paper', currency='USD'), positions, orders]) as get:
            result = alpaca.fetch_orders(('key', 'secret'), 'all', 'newer-order')
        self.assertEqual([urlsplit(call.args[0]).path for call in get.call_args_list],
                         ['/v2/account', '/v2/positions', '/v2/orders'])
        self.assertEqual(result['positions'], positions)
        self.assertEqual(result['orders'], orders)
        self.assertEqual(result['next_order_token'], 'order-99')
        query = parse_qs(urlsplit(get.call_args.args[0]).query)
        self.assertEqual(query, dict(status=['all'], limit=['100'], nested=['false'],
                                     direction=['desc'], before_order_id=['newer-order']))
        alpaca.validate_request(get.call_args.args[0])
        with patch('alpaca.get', side_effect=[dict(id='paper', currency='USD'), positions, orders]), self.assertRaises(alpaca.AlpacaError):
            alpaca.fetch_orders(('key', 'secret'), order_token='order-99')

    def test_orders_cache_separates_filters_pages_and_drops_expired_failures(self):
        with (patch('alpaca.credentials', return_value=('key', 'secret')),
              patch('alpaca.fetch_orders', side_effect=[{'orders': []}, {'orders': [{'id': 'open'}]},
                    {'orders': [{'id': 'older'}]}, alpaca.AlpacaError('offline')]) as fetch):
            first = alpaca.load_orders()
            first['orders'].append({'id': 'mutated'})
            self.assertEqual(alpaca.load_orders()['orders'], [])
            self.assertEqual(alpaca.load_orders('open')['orders'][0]['id'], 'open')
            self.assertEqual(alpaca.load_orders('all', 'cursor')['orders'][0]['id'], 'older')
            self.assertEqual(fetch.call_count, 3)
            key = (('key', 'secret'), 'all', None)
            alpaca._orders_cache[key] = (0, {'orders': []})
            with self.assertRaisesRegex(alpaca.AlpacaError, 'offline'):
                alpaca.load_orders()
            self.assertNotIn(key, alpaca._orders_cache)
        with patch('alpaca.credentials') as credentials, self.assertRaises(ValueError):
            alpaca.load_orders('bad')
        credentials.assert_not_called()

    def test_history_cache_is_cursor_scoped_and_drops_expired_page_on_error(self):
        with patch('alpaca.credentials', return_value=('key','secret')), \
                patch('alpaca.fetch_history', side_effect=[{'fills': []}, {'fills': [{'id':'older'}]},
                                                         alpaca.AlpacaError('offline')]) as fetch:
            first = alpaca.load_history()
            first['fills'].append({'id': 'caller-mutation'})
            self.assertEqual(alpaca.load_history()['fills'], [])
            self.assertEqual(alpaca.load_history(fill_token='older')['fills'], [{'id':'older'}])
            self.assertEqual(fetch.call_count, 2)
            key = (('key','secret'), None, None)
            alpaca._history_cache[key] = (0, {'fills': []})
            with self.assertRaisesRegex(alpaca.AlpacaError, 'offline'):
                alpaca.load_history()
            self.assertNotIn(key, alpaca._history_cache)

    def test_expired_snapshot_is_not_returned_after_failure(self):
        with patch('alpaca.credentials', return_value=('key','secret')), \
             patch('alpaca.fetch_snapshot', side_effect=[{'account':{}}, alpaca.AlpacaError('offline')]) as fetch:
            alpaca.load_snapshot()
            alpaca.load_snapshot()
            self.assertEqual(fetch.call_count, 1)
            alpaca._cache = (('key','secret'), 0, {'account':{}})
            with self.assertRaises(alpaca.AlpacaError):
                alpaca.load_snapshot()
            self.assertIsNone(alpaca._cache)

    def test_dashboard_escapes_data_and_reports_disconnection(self):
        snapshot = dict(account={'id':'<script>', 'currency':'USD','equity':'100'},
                        positions=[], orders=[], fetched_at='now')
        with patch('alpaca_dashboard.load_snapshot', return_value=snapshot):
            body = alpaca_overview()
        self.assertNotIn('<script>', body)
        self.assertIn('&lt;script&gt;', body)
        self.assertIn('No open orders', body)
        with patch('alpaca_dashboard.load_snapshot', side_effect=alpaca.AlpacaError('offline')):
            self.assertIn('No current broker snapshot', alpaca_overview())

    def test_http_route_uses_alpaca_without_contacting_ibkr(self):
        from dashboard import Handler
        connection = Mock()
        connection.makefile.return_value = BytesIO(b'GET /trades HTTP/1.0\r\n\r\n')
        response = bytearray()
        connection.sendall.side_effect = response.extend
        with patch('dashboard.alpaca_overview', return_value='Alpaca snapshot'), \
             patch('dashboard.ibkr_overview', side_effect=AssertionError('IBKR called')), \
             patch.object(Handler, 'log_message'):
            Handler(connection, ('127.0.0.1',0), None)
        body = response.decode()
        self.assertIn('200 OK', body)
        self.assertIn('href="/orders" aria-current="page"', body)
        self.assertNotIn('href="/alpaca"', body)
        self.assertNotIn('href="/ibkr"', body)
