import copy
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import paper_continuation_trial as trial


class TrialTests(unittest.TestCase):
    def setUp(self):
        self.state = dict(signal_data_quality={"entries_allowed": True, "expected_closed_start": 3600},
                          last_exchange_position={"signed_contracts": 0},
                          macro_regime={"state": "BEARISH"})
        self.candidate = dict(qualified=True, candle_start=3600, support=62000, reason="Fresh breakdown", atr=100, range_low=59000)
        self.engine = SimpleNamespace(
            risk_allows_entry=lambda state: (True, "OK"),
            funding_allows=lambda side, funding: (True, "OK"),
            adaptive_reentry_allows=lambda state, side, at: (True, "OK"),
            iso_utc=lambda: "2026-11-21T00:00:00+00:00",
            cooldown_status=lambda state, key: {"active": False})
        self.sig = SimpleNamespace(price=61000)

    def test_trial_rejects_consumed_stale_funding_and_recovered_setups(self):
        with patch.dict(trial.SETTINGS, enabled=True):
            self.assertTrue(trial.eligibility(self.engine,self.state,self.sig,0,self.candidate)[0])
            trial.book(self.state)["consumed_start"] = 3600
            self.assertFalse(trial.eligibility(self.engine,self.state,self.sig,0,self.candidate)[0])
            trial.book(self.state).pop("consumed_start")
            self.state["signal_data_quality"]["expected_closed_start"] = 7200
            self.assertFalse(trial.eligibility(self.engine,self.state,self.sig,0,self.candidate)[0])
            self.state["signal_data_quality"]["expected_closed_start"] = 3600
            self.engine.funding_allows = lambda side, rate: (False, "Funding veto")
            self.assertEqual(trial.eligibility(self.engine,self.state,self.sig,0,self.candidate)[1],"Funding veto")
            self.engine.funding_allows = lambda side, rate: (True,"OK")
            self.sig.price = 62100
            self.assertFalse(trial.eligibility(self.engine,self.state,self.sig,0,self.candidate)[0])


    def test_scout_room_threshold_is_separate_from_core_threshold(self):
        from paper_strategy_experiment import reward_gate
        costs={"fee_bps":6,"fee_per_contract":.12,"slippage_bps":1}
        self.candidate.update(atr=1000,range_low=60400)
        with patch.dict(trial.SETTINGS,enabled=True):
            self.assertTrue(trial.eligibility(self.engine,self.state,self.sig,0,self.candidate)[0])
            self.assertFalse(reward_gate(self.sig.price,self.candidate,trial.SETTINGS,costs)["allowed"])

    def test_existing_position_and_active_trade_prevent_entry(self):
        with patch.dict(trial.SETTINGS, enabled=True):
            self.state["last_exchange_position"]["signed_contracts"] = 1
            self.assertFalse(trial.eligibility(self.engine,self.state,self.sig,0,self.candidate)[0])
            self.state["last_exchange_position"]["signed_contracts"] = 0
            trial.book(self.state)["active"] = {"opened_at":"earlier"}
            self.assertFalse(trial.eligibility(self.engine,self.state,self.sig,0,self.candidate)[0])

    def test_signal_and_rejection_count_survive_repeated_observations(self):
        with patch.dict(trial.SETTINGS, enabled=False):
            trial.observe(self.state,copy.deepcopy(self.candidate))
            trial.observe(self.state,copy.deepcopy(self.candidate))
        stats=trial.book(self.state)
        self.assertEqual(stats["signals_detected"],1)
        self.assertEqual(stats["rejections"]["Shadow observation"],1)

    def test_accounting_allocates_fees_funding_and_marked_drawdown_once(self):
        stats=trial.book(self.state)
        stats["active"]={"opened_at":"entry","before":{"gross":-100,"fees":300,"funding":6}}
        account=dict(gross=-100,fees=301,funding=5,signed=-1,mark=61000,average=60000)
        trial.reconcile(self.state,account,"open")
        self.assertEqual(stats["marked_pnl_usd"],-12)
        self.assertEqual(stats["max_drawdown_usd"],12)
        account.update(gross=-80,fees=302,funding=4,signed=0)
        trial.reconcile(self.state,account,"exit")
        self.assertEqual(stats["net_pnl_usd"],16)
        self.assertEqual(stats["closed_trades"],1)
        trial.reconcile(self.state,account,"later")
        self.assertEqual(stats["net_pnl_usd"],16)
        self.assertEqual(stats["closed_trades"],1)

