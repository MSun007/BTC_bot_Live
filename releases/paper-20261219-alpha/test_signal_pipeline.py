import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import patch
from test_adaptive_risk import larry


class SignalPipelineTests(unittest.TestCase):
    def setUp(self):
        larry._CANDLE_CACHE.clear()

    def test_unfinished_bar_excluded_and_completed_volume_cached(self):
        now = 1800000000 // 3600 * 3600
        rows = [dict(start=now-(300-i)*3600, open=100, close=100,
                     low=99, high=101, volume=100) for i in range(300)]
        rows[-1]['volume'] = 150
        rows.append(dict(start=now, open=100, close=10000, low=1, high=10000, volume=.01))
        class Market:
            calls = 0
            def get_candles(self, **kwargs):
                self.calls += 1
                self.end = int(kwargs['end'])
                return {'candles': rows}
        market = Market()
        with patch.object(larry.time, 'time', return_value=now+20):
            bars = larry.get_candles(market, 'BTC-USD')
        self.assertEqual(market.end, now-1)
        self.assertEqual(bars[-1]['start'], now-3600)
        self.assertEqual(larry.calculate_signals(bars).volume_ratio, 1.5)
        with patch.object(larry.time, 'time', return_value=now+3599):
            self.assertEqual(larry.get_candles(market, 'BTC-USD'), bars)
        self.assertEqual(market.calls, 1)
        # At rollover the endpoint must be retried, including when a newly
        # completed candle has not appeared yet.
        with patch.object(larry.time, 'time', return_value=now+7200):
            larry.get_candles(market, 'BTC-USD')
            larry.get_candles(market, 'BTC-USD')
        self.assertEqual(market.calls, 3)

    def test_deadline_is_next_close_plus_grace_at_both_ends_of_hour(self):
        hour = 1800000000 // 3600 * 3600
        for offset in (1, 3599):
            with patch.object(larry.time, 'time', return_value=hour+offset):
                self.assertEqual(datetime.fromisoformat(larry.candle_confirmation_deadline()).timestamp(),
                                 hour+3600+larry.SIGNAL_VALIDITY_MINUTES*60)

    def test_probe_waits_for_new_closed_bar_then_records_shadow_filter(self):
        hour = int(datetime.now(timezone.utc).timestamp()) // 3600 * 3600
        state = larry.default_engine_state()
        state['macro_regime'] = {'state':'NEUTRAL','gate_open':True}
        state['last_exchange_position'] = {'signed_contracts':0}
        sig = larry.SignalSnapshot(100, 25, .1, 101, 105, 110, 2, 1, 3, 0, {}, {})
        bars = [dict(start=hour-7200,close=99),dict(start=hour-3600,close=100)]
        with patch.object(larry,'SCORE3_PROBE_ENABLED',True), patch.object(larry.time,'time',return_value=hour+5):
            self.assertIsNone(larry.update_phantom_state(state,sig,0,bars))
            self.assertEqual(state['phantom']['armed_candle_start'],hour-3600)
            self.assertIsNone(larry.update_phantom_state(state,sig,0,bars))
            self.assertEqual(larry.update_phantom_state(state,sig,0,bars+[dict(start=hour,close=101)]),'LONG')
        self.assertTrue(state['entry_filter_shadow'][-1]['reversal_close'])
        self.assertFalse(state['entry_filter_shadow'][-1]['trend_aligned'])

    def test_stale_candles_block_new_risk(self):
        state=larry.default_engine_state()
        state['signal_data_quality']={'entries_allowed':False}
        allowed, reason=larry.risk_allows_entry(state)
        self.assertFalse(allowed)
        self.assertIn('completed candle',reason)


if __name__ == '__main__':
    unittest.main()
