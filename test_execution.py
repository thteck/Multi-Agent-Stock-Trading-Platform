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
        self.now = datetime.fromisoformat('2026-11-30T10:00:00-05:00')
        self.enterContext(patch('execution.time.time', return_value=self.now.timestamp()))
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('''CREATE TABLE daily_market_scan
            (symbol,bar,evidence,market_cap,last_price,screened_at,strategy,state,checked)''')
        stamp = int(datetime(2026, 11, 27, 14, 30, tzinfo=timezone.utc).timestamp())
        bars = [[stamp-(6-i)*86400, lo, hi, op, cl, 200000] for i,(op,hi,lo,cl) in enumerate(FIXTURE[:7])]
        _, _, raw = evaluate(bars, stamp + 86400)
        self.signal = dict(json.loads(raw), strategy=STRATEGY, liquidity_sessions=20, average_dollar_volume=20_000_000)
        self.db.execute('INSERT INTO daily_market_scan VALUES (?,?,?,?,?,?,?,?,?)',
                        ('TEST',stamp,json.dumps(self.signal),3e9,104,self.now.timestamp(),STRATEGY,'match',self.now.timestamp()))
        self.db.commit()
        self.account = dict(id='paper-account',status='ACTIVE',currency='USD',equity='100000',cash='100000',
                            buying_power='200000',trading_blocked=False,account_blocked=False)
        self.snapshot = dict(account=self.account,positions=[],orders=[])
        self.observation = dict(price=Decimal('103'),open=Decimal('103'),low=Decimal('102.90'),high=Decimal('104'))
        self.client_id = execution.identifier(self.account['id'],'TEST',stamp)
        self.order = dict(id='00000000-0000-0000-0000-000000000001',client_order_id=self.client_id,
                          status='accepted',filled_qty='0')
        self.enterContext(patch('execution.alpaca.credentials', return_value=('key','secret')))
        self.enterContext(patch('execution.alpaca.fetch_snapshot', return_value=self.snapshot))
        self.clock = self.enterContext(patch('execution.broker.clock', return_value=dict(
            timestamp=self.now.isoformat(),is_open=True,next_close='2026-11-30T16:00:00-05:00')))
        self.enterContext(patch('execution.broker.calendar', return_value=[dict(date='2026-11-27'),dict(date='2026-11-30')]))
        self.enterContext(patch('execution.broker.asset', return_value={'status':'active','tradable':True,'class':'us_equity'}))
        self.lookup = self.enterContext(patch('execution.broker.by_client_id', return_value=None))
        self.quote = self.enterContext(patch('execution.market_observation', return_value=self.observation))
        self.submit = self.enterContext(patch('execution.broker.submit', return_value=self.order))
        self.cancel = self.enterContext(patch('execution.broker.cancel'))

    def test_price_capped_bracket_and_restart_deduplication(self):
        self.assertIn('submitted 1', execution.execute_pending(self.db))
        payload = self.submit.call_args.args[1]
        self.assertEqual((payload['qty'],payload['limit_price'],payload['stop_loss'],payload['take_profit']),
                         ('96','103.33',{'stop_price':'100.00'},{'limit_price':'109.99'}))
        self.assertEqual((payload['type'],payload['order_class'],payload['time_in_force']),('limit','bracket','gtc'))
        self.lookup.return_value = self.order
        execution.execute_pending(self.db)
        self.assertEqual(self.submit.call_count,1)
        self.cancel.assert_not_called()

    def test_pullback_limit_is_submitted_before_price_reaches_entry(self):
        self.observation.update(price=Decimal('104'), open=Decimal('104'), low=Decimal('103.75'), high=Decimal('104.20'))
        self.assertIn('submitted 1', execution.execute_pending(self.db))
        payload = self.submit.call_args.args[1]
        self.assertLess(Decimal(payload['limit_price']), self.observation['low'])
        self.assertEqual(payload['limit_price'], '103.33')
        self.assertEqual(payload['type'], 'limit')
        self.assertEqual(payload['order_class'], 'bracket')
        # A still-unfilled broker limit remains resting on the next check.
        self.lookup.return_value = self.order
        execution.execute_pending(self.db)
        self.submit.assert_called_once()
        self.cancel.assert_not_called()

    def test_legacy_local_pullback_wait_is_rechecked_for_broker_submission(self):
        execution.initialise(self.db)
        execution.record(self.db, self.client_id, self.account['id'], 'TEST', self.signal['time'],
                         'waiting', 'Waiting: price has not reached the pullback entry.')
        execution.initialise(self.db)
        self.assertEqual(self.db.execute('SELECT detail FROM alpaca_signal_orders').fetchone()[0],
                         'Awaiting validation for automatic limit submission.')
        self.observation.update(price=Decimal('104'), high=Decimal('104.20'))
        execution.execute_pending(self.db)
        self.submit.assert_called_once()
        self.assertEqual(self.db.execute('SELECT state FROM alpaca_signal_orders').fetchone()[0], 'accepted')

    def test_ambiguous_submission_never_reposts_and_blocks_new_entries(self):
        self.submit.side_effect = broker.PaperAPIError('timeout')
        self.assertIn('unknown',execution.execute_pending(self.db))
        self.assertIn('unknown',execution.execute_pending(self.db))
        self.assertEqual(self.submit.call_count,1)
        self.lookup.return_value = self.order
        execution.execute_pending(self.db)
        self.assertEqual(self.submit.call_count,1)
        self.assertEqual(self.db.execute('SELECT state FROM alpaca_signal_orders').fetchone()[0],'accepted')

    def test_closed_session_does_not_submit_and_cancels_only_unfilled_entry(self):
        execution.execute_pending(self.db)
        self.lookup.return_value = self.order
        self.clock.return_value['is_open'] = False
        self.assertIn('waiting for',execution.execute_pending(self.db))
        self.cancel.assert_called_once_with(('key','secret'), self.order['id'])
        self.lookup.return_value = dict(self.order,filled_qty='1',status='partially_filled')
        execution.execute_pending(self.db)
        self.assertEqual(self.cancel.call_count,1)
        self.assertEqual(self.submit.call_count,1)

    def test_stale_signal_stale_screen_and_broker_block_do_not_submit(self):
        self.db.execute('UPDATE daily_market_scan SET screened_at=0')
        execution.execute_pending(self.db)
        self.db.execute('UPDATE daily_market_scan SET screened_at=?,bar=0',(self.now.timestamp(),))
        execution.execute_pending(self.db)
        self.account['trading_blocked'] = True
        self.assertIn('not active',execution.execute_pending(self.db))
        self.submit.assert_not_called()

    def test_old_daily_confirmation_cannot_be_submitted_as_a_weekly_setup(self):
        old = dict(self.signal, strategy='dr1-daily-v6')
        self.db.execute('UPDATE daily_market_scan SET evidence=?', (json.dumps(old),))
        execution.execute_pending(self.db)
        self.submit.assert_not_called()

    def test_lost_journal_recovers_existing_broker_order_without_post(self):
        self.lookup.return_value = self.order
        execution.execute_pending(self.db)
        self.submit.assert_not_called()
        self.assertEqual(self.db.execute('SELECT state FROM alpaca_signal_orders').fetchone()[0],'recovered')

    def test_stale_quote_waits_without_claiming_submission(self):
        self.quote.side_effect = alpaca.AlpacaError('stale')
        execution.execute_pending(self.db)
        self.submit.assert_not_called()
        self.assertEqual(self.db.execute('SELECT state FROM alpaca_signal_orders').fetchone()[0],'waiting')

    def test_entry_more_than_one_percent_away_is_permanently_invalidated(self):
        self.observation.update(price=Decimal('105'), high=Decimal('106'))
        execution.execute_pending(self.db)
        state, detail = self.db.execute('SELECT state,detail FROM alpaca_signal_orders').fetchone()
        self.assertEqual(state, 'invalidated')
        self.assertIn('maximum gap is 1%', detail)
        self.observation.update(price=Decimal('103'), high=Decimal('104'))
        execution.execute_pending(self.db)
        self.submit.assert_not_called()
        self.cancel.assert_not_called()

    def test_unfilled_order_drifting_away_is_canceled_without_canceling_partial_protection(self):
        execution.execute_pending(self.db)
        self.lookup.return_value = self.order
        self.observation.update(price=Decimal('105'), high=Decimal('106'))
        execution.execute_pending(self.db)
        self.cancel.assert_called_once()
        self.lookup.return_value = dict(self.order, filled_qty='1', status='partially_filled')
        execution.execute_pending(self.db)
        self.assertEqual(self.cancel.call_count, 1)
        self.assertEqual(self.submit.call_count, 1)

    def test_failed_startup_screen_only_reconciles_existing_orders(self):
        self.assertIn('screen refresh', execution.execute_pending(self.db, allow_entries=False))
        self.submit.assert_not_called()
        execution.execute_pending(self.db)
        self.lookup.return_value = self.order
        self.observation['low'] = Decimal('99')
        execution.execute_pending(self.db, allow_entries=False)
        self.cancel.assert_called_once()
        self.assertEqual(self.submit.call_count, 1)

    def test_invalidated_pending_entry_is_canceled_but_filled_protection_is_left_alone(self):
        execution.execute_pending(self.db)
        self.lookup.return_value = self.order
        self.observation['low'] = Decimal('99')
        execution.execute_pending(self.db)
        self.cancel.assert_called_once()
        self.lookup.return_value = dict(self.order,filled_qty='96',status='filled')
        execution.execute_pending(self.db)
        self.assertEqual(self.cancel.call_count,1)

    def test_cash_liquidity_duplicate_symbol_and_risk_limits(self):
        def plan(signal=None,positions=None,orders=None,observation=None):
            return execution.order_payload(signal or self.signal,'TEST',self.client_id,self.account,
                                           positions or [],orders or [],observation or self.observation)
        self.assertIn('Skipped',plan(dict(self.signal,average_dollar_volume=9_000_000))[1])
        self.assertIn('already has',plan(positions=[dict(symbol='TEST',qty='1')])[1])
        self.assertIn('five-symbol',plan(positions=[dict(symbol=s,qty='1') for s in 'ABCDE'])[1])
        self.account['cash']='150'
        payload,_=plan()
        self.assertEqual(payload['qty'],'1')
        self.assertIn('insufficient',plan(orders=[dict(symbol='OTHER',side='buy',qty='1',filled_qty='0',limit_price='100')])[1])
        self.assertIn('before submission',plan(observation=dict(self.observation,high=Decimal('110')))[1])
        self.assertIn('entry range',plan(observation=dict(self.observation,open=Decimal('101')))[1])

    def test_waiting_writer_cannot_overwrite_an_order_already_claimed(self):
        execution.execute_pending(self.db)
        execution.record(self.db,self.client_id,self.account['id'],'TEST',self.signal['time'],'waiting','retry')
        self.assertEqual(self.db.execute('SELECT state FROM alpaca_signal_orders').fetchone()[0],'accepted')

    def test_second_executor_waits_for_existing_lease(self):
        self.db.execute('CREATE TABLE alpaca_execution_lock (id INTEGER PRIMARY KEY,owner,expires)')
        self.db.execute('INSERT INTO alpaca_execution_lock VALUES (1,?,?)',('other-worker',self.now.timestamp()+300))
        self.db.commit()
        self.assertIn('Another worker',execution.execute_pending(self.db))
        self.submit.assert_not_called()

    def test_close_rechecked_before_transmission(self):
        self.clock.side_effect=[self.clock.return_value,dict(self.clock.return_value,is_open=False)]
        self.assertIn('market closed',execution.execute_pending(self.db))
        self.submit.assert_not_called()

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
                       {'take_profit':{'limit_price':'101'}},{'symbol':'https://example.com'},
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
