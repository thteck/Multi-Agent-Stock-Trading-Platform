import json
import sqlite3
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from io import BytesIO
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError, URLError

import alpaca
import alpaca_execution as broker
import execution
from entry_policy import entry_invalidation, max_entry_gap_pct
from dashboard import FIXTURE
from weekly import STRATEGY
from market_scan import evaluate
from signal_selection import market_selection


class ExecutionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict('os.environ', DR1_SIGNAL_MODE='rules', DR1_MAX_ENTRY_GAP_PCT='1'))
        stamp = int(datetime(2026, 11, 27, 14, 30, tzinfo=timezone.utc).timestamp())
        bars = [[stamp-(6-i)*86400, lo, hi, op, cl, 200000] for i,(op,hi,lo,cl) in enumerate(FIXTURE[:7])]
        _, _, raw = evaluate(bars, stamp + 86400)
        self.signal = dict(json.loads(raw), strategy=STRATEGY, liquidity_sessions=20, average_dollar_volume=20_000_000)
        self.account = dict(id='paper-account',status='ACTIVE',currency='USD',equity='100000',cash='100000',
                            buying_power='200000',trading_blocked=False,account_blocked=False)
        self.observation = dict(price=Decimal('103'),open=Decimal('103'),low=Decimal('102.90'),high=Decimal('104'))
        self.client_id = execution.identifier(self.account['id'],'TEST',stamp)

    def test_sqlite_pending_and_existing_orders_are_untouched(self):
        db = sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE alpaca_signal_orders (client_id, state)')
        db.execute('INSERT INTO alpaca_signal_orders VALUES (?,?)', (self.client_id, 'accepted'))
        with (patch.object(alpaca, 'credentials') as credentials, patch.object(broker, 'submit') as submit,
              patch.object(broker, 'cancel') as cancel):
            for allow in (False, True):
                with self.assertRaisesRegex(RuntimeError, 'Only the Trade Selector'):
                    execution.execute_pending(db, allow_entries=allow)
            credentials.assert_not_called()
            submit.assert_not_called()
            cancel.assert_not_called()
        self.assertEqual(db.execute('SELECT * FROM alpaca_signal_orders').fetchall(),
                         [(self.client_id, 'accepted')])

    def test_price_capped_bracket_sizing(self):
        payload, _ = execution.order_payload(self.signal, 'TEST', self.client_id, self.account,
                                             [], [], broker_entry=True)
        self.assertEqual((payload['qty'],payload['limit_price'],payload['stop_loss'],payload['take_profit']),
                         ('300','103.33',{'stop_price':'100.00'},{'limit_price':'109.99'}))
        self.assertEqual((payload['type'],payload['order_class'],payload['time_in_force']),('limit','bracket','gtc'))

    def test_cash_liquidity_duplicate_symbol_and_risk_limits(self):
        def plan(signal=None,positions=None,orders=None,observation=None):
            return execution.order_payload(signal or self.signal,'TEST',self.client_id,self.account,
                                           positions or [],orders or [],observation or self.observation)
        self.assertIn('Skipped',plan(dict(self.signal,average_dollar_volume=9_000_000))[1])
        self.assertIn('already has',plan(positions=[dict(symbol='TEST',qty='1')])[1])
        self.assertIn('five-symbol',plan(positions=[dict(symbol=s,qty='1') for s in 'ABCDE'])[1])
        self.account['cash']='150'
        payload,reason=plan()
        self.assertIsNone(payload)
        self.assertIn('full position',reason)
        self.account['cash']='30999.00'
        self.assertEqual(plan()[0]['qty'], '300')
        self.assertIn('insufficient',plan(orders=[dict(symbol='OTHER',side='buy',qty='1',filled_qty='0',limit_price='100')])[1])
        self.assertIn('before submission',plan(observation=dict(self.observation,high=Decimal('110')))[1])
        self.assertIn('entry range',plan(observation=dict(self.observation,open=Decimal('101')))[1])

    def test_rejects_targets_on_either_side_of_exactly_two_r(self):
        for target in ('109.98', '110.00'):
            payload, reason, risk = execution.order_plan(
                dict(self.signal, target=target), 'TEST', self.client_id, self.account, [], [], broker_entry=True)
            self.assertIsNone(payload)
            self.assertIsNone(risk)
            self.assertIn("2R", reason)

    def test_breakout_is_triggered_without_chasing_above_entry(self):
        signal=dict(self.signal,entry_type='breakout')
        def plan(**values):
            return execution.order_payload(signal,'TEST',self.client_id,self.account,[],[],dict(self.observation,**values))
        self.assertIn('trigger',plan(high=Decimal('103.2'))[1])
        self.assertIn('no chasing',plan(price=Decimal('103.5'))[1])
        self.assertIsNotNone(plan(price=Decimal('103.32'))[0])


class TransportAndFeedTests(unittest.TestCase):
    def test_entry_gap_uses_current_price_and_accepts_exactly_one_percent(self):
        with patch.dict('os.environ', DR1_MAX_ENTRY_GAP_PCT='1'):
            for entry in ('99', '100', '101'):
                self.assertIsNone(entry_invalidation(entry, '100'))
            for entry in ('98.9999', '101.0001'):
                self.assertIn('Invalidated', entry_invalidation(entry, '100'))
            for price in ('0', '-1', 'NaN', 'Infinity'):
                with self.subTest(price=price), self.assertRaises(ValueError):
                    entry_invalidation('100', price)
        with patch.dict('os.environ', DR1_MAX_ENTRY_GAP_PCT='2'):
            self.assertIsNone(entry_invalidation('101.5', '100'))
        for value in ('0', '-1', 'NaN', 'Infinity', 'abc', '101'):
            with patch.dict('os.environ', DR1_MAX_ENTRY_GAP_PCT=value), self.assertRaises(ValueError):
                max_entry_gap_pct()

    def test_only_valid_paper_brackets_are_transmitted_and_errors_are_redacted(self):
        payload=dict(symbol='AAPL',qty='1',side='buy',type='limit',time_in_force='gtc',order_class='bracket',
                     limit_price='100.00',stop_loss={'stop_price':'99.00'},take_profit={'limit_price':'102.00'},
                     client_order_id='dr1-'+'a'*40,extended_hours=False)
        opener=MagicMock()
        response=BytesIO(b'{"id":"order"}')
        response.status=200
        opener.open.return_value.__enter__.return_value=response
        with patch('alpaca_execution.build_opener',return_value=opener):
            broker.submit(('key','secret'),payload)
        request=opener.open.call_args.args[0]
        self.assertEqual(request.full_url,'https://paper-api.alpaca.markets/v2/orders')
        self.assertEqual(request.method,'POST')
        with patch('alpaca_execution._request') as post:
            broker.submit(('key','secret'),dict(payload, type='stop_limit', stop_price='100.00'))
            self.assertEqual(post.call_args.kwargs['payload']['limit_price'], '100.00')
        for change in ({'side':'sell'},{'type':'market'},{'qty':'0.5'},{'time_in_force':'day'},
                       {'take_profit':{'limit_price':'101'}},{'take_profit':{'limit_price':'103'}},
                       {'symbol':'https://example.com'},
                       {'type':'stop_limit'},{'type':'stop_limit','stop_price':'99.90'},
                       {'stop_price':'100.00'}):
            with patch('alpaca_execution.build_opener') as build,self.assertRaises(alpaca.AlpacaError):
                broker.submit(('key','secret'),dict(payload,**change))
            build.assert_not_called()
        for error in (URLError('secret'),HTTPError('url',403,'secret',{},BytesIO(b'secret'))):
            opener.open.side_effect=error
            with patch('alpaca_execution.build_opener',return_value=opener),self.assertRaises(alpaca.AlpacaError) as caught:
                broker.submit(('key','secret'),payload)
            self.assertNotIn('secret',str(caught.exception))

    def test_default_selection_no_longer_requires_rl(self):
        with patch.dict('os.environ',{},clear=True):
            self.assertEqual(market_selection().version,STRATEGY)

    def test_intraday_open_is_read_from_bars_and_stale_quotes_are_rejected(self):
        now=1800000000
        meta=dict(symbol='TEST',instrumentType='EQUITY',currency='USD',regularMarketPrice=103,
                  regularMarketTime=now-30,regularMarketDayLow=102,regularMarketDayHigh=104,
                  currentTradingPeriod={'regular':{'start':now-600,'end':now+600}})
        chart=dict(meta=meta,timestamp=[now-600,now-60],indicators={'quote':[dict(
            open=[103,103],high=[104,104],low=[102,102],close=[103,103],volume=[100,100])]})
        def data():return json.dumps({'chart':{'result':[chart]}})
        with patch('market_scan.read_url',side_effect=lambda _:data()),patch('monitor.time.time',return_value=now):
            self.assertEqual(execution.market_observation('TEST',now)['open'],Decimal('103'))
            meta['regularMarketTime']=now-180
            with self.assertRaises(alpaca.AlpacaError):execution.market_observation('TEST',now)
