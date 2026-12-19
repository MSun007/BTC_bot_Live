import copy
import json
import unittest
from datetime import datetime, timezone, timedelta
from unittest.mock import patch
from paper_risk_budget import budget_target
from test_adaptive_risk import larry


class RiskBudgetTests(unittest.TestCase):
    def budget(self, state=None, current=0, target=20, price=79295, atr=636.512857):
        return budget_target(state or {'risk': {'daily_net_pnl_usd': 0}}, current, target, price, atr,
            daily_limit=125, contract_size=.01, atr_multiplier=1.5,
            fee_bps=6, fee_per_contract=.12, slippage_bps=1)

    def test_observed_twenty_contract_entry_is_resized_under_daily_budget(self):
        target, detail = self.budget()
        self.assertEqual(target, 11)
        self.assertLessEqual(detail['estimated_total_risk_usd'], 125)
        self.assertGreater((target+1)*detail['new_risk_per_contract_usd'], 125)

    def test_almost_exhausted_day_does_not_open_full_position(self):
        target, detail = self.budget({'risk': {'daily_net_pnl_usd': -114.66}})
        self.assertEqual(target, 0)
        self.assertFalse(detail['allowed'])

    def test_bad_data_cannot_block_exit_or_reduction(self):
        for target in (0, 5):
            self.assertEqual(self.budget(current=10, target=target, atr=float('nan'))[0], target)
        self.assertEqual(self.budget(atr=float('nan'))[0], 0)

    def test_add_reserves_existing_stop_risk(self):
        state = {'risk': {'daily_net_pnl_usd': -20}, 'position_legs': {'legs': [
            {'status': 'OPEN', 'remaining_contracts': 10, 'firm_stop': 79000, 'tsl_active': False}]}}
        target, detail = self.budget(state, current=10, target=30, price=79295, atr=636.512857)
        self.assertGreater(detail['existing_risk_reserved_usd'], 29.5)
        self.assertLess(target, 20)
        self.assertLessEqual(detail['estimated_total_risk_usd'], 105)

    def test_flip_keeps_close_when_new_side_has_no_budget(self):
        state = {'risk': {'daily_net_pnl_usd': -125}, 'last_exchange_position': {'avg_entry_price': 80000}}
        self.assertEqual(self.budget(state, current=-10, target=37)[0], 0)

    def test_no_pyramiding_with_unreconciled_open_risk(self):
        self.assertEqual(self.budget(current=10, target=20)[0], 10)

    def test_profit_does_not_expand_single_entry_budget(self):
        _, detail = self.budget({'risk': {'daily_net_pnl_usd': 500}})
        self.assertEqual(detail['available_budget_usd'], 125)


class CooldownPersistenceTests(unittest.TestCase):
    def test_legacy_daily_flag_is_reconciled_without_waiting_another_day(self):
        state = {'risk': {'daily_stop_date': larry.now_utc().date().isoformat(),
                          'daily_net_pnl_usd': 0, 'daily_stop_hits': 0,
                          'entries_halted': True, 'halt_reason': 'daily_net_loss_limit'}}
        self.assertTrue(larry.risk_allows_entry(state)[0])
        self.assertFalse(state['risk']['entries_halted'])

    def test_saved_state_survives_two_cycles_with_directional_cooldown(self):
        now = datetime(2026, 11, 4, 15, tzinfo=timezone.utc)
        state = larry.default_engine_state()
        state['cooldowns']['min_seconds'] = 900
        sig = larry.SignalSnapshot(80000, 50, .5, 79000, 80000, 81000, 600, 1, 0, 0, {}, {})
        with patch.object(larry, 'now_utc', return_value=now), patch.object(larry, 'risk_allows_entry', return_value=(True, 'OK')):
            larry.mark_cooldown(state, 'perp_last_short_entry_at')
            larry.mark_cooldown(state, 'perp_last_entry_at')
            for _ in range(2):
                state = json.loads(json.dumps(larry.build_dashboard_engine_state(state, sig, {}, {}, None)))
        with patch.object(larry, 'now_utc', return_value=now+timedelta(minutes=1)):
            self.assertEqual(larry.cooldown_status(state, 'perp_last_short_entry_at')['remaining_seconds'], 840)

    def test_legacy_state_recovers_latest_reduction_from_ledger_without_rebasing(self):
        state = {'cooldowns': {'perp': {}}, 'risk': {'daily_net_pnl_usd': -42}, 'account_marker': 'keep'}
        class Store:
            def read_text(self, *args, **kwargs):
                return 'timestamp,ok,before_signed,after_signed\n2026-11-04T15:00:00+00:00,True,0,-20\n2026-11-04T15:08:00+00:00,True,-20,0\n'
        larry.restore_persisted_cooldowns(state, Store())
        self.assertEqual(state['cooldowns']['perp_last_short_entry_at'], '2026-11-04T15:08:00+00:00')
        self.assertEqual(state['risk']['daily_net_pnl_usd'], -42)
        self.assertEqual(state['account_marker'], 'keep')

    def test_next_utc_day_clears_only_daily_halt_reason(self):
        state = {'risk': {'daily_stop_date': '2026-11-04', 'daily_net_pnl_usd': -200,
                          'entries_halted': True, 'halt_reason': 'daily_net_loss_limit'}}
        with patch.object(larry, 'now_utc', return_value=datetime(2026, 11, 5, tzinfo=timezone.utc)):
            larry.reset_daily_risk_if_needed(state)
        self.assertFalse(state['risk']['entries_halted'])
        state['risk']['daily_stop_date'] = '2026-11-04'
        state['risk'].update(entries_halted=True, halt_reason='operator_halt')
        larry.reset_daily_risk_if_needed(state)
        self.assertTrue(state['risk']['entries_halted'])


if __name__ == '__main__':
    unittest.main()
