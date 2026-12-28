import copy
import json
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from paper_strategy_experiment import select_candidate, reward_gate, protect_legs
import paper_continuation_trial as trial

COSTS = {"fee_bps": 6, "fee_per_contract": .12, "slippage_bps": 1}
PARAMS = dict(trial.SETTINGS, current_atr=200)


def candles():
    return [dict(start=i*3600, low=60000, high=60400, open=60200, close=60200) for i in range(1,27)]


class StrategyExperimentTests(unittest.TestCase):
    def test_breakdown_requires_a_later_failed_bounce_and_survives_reload(self):
        bars=candles()
        bars[-1].update(low=59600,close=59800,open=60200)
        state={}
        first=bars[-1]["start"]
        candidate=select_candidate(state,bars,"BEARISH",first,dict(qualified=True,support=60000),PARAMS)
        self.assertFalse(candidate["qualified"])
        restored=json.loads(json.dumps(state))
        bars.append(dict(start=first+3600,open=60020,high=60080,low=59700,close=59850))
        candidate=select_candidate(restored,bars,"BEARISH",first+3600,dict(qualified=False),PARAMS)
        self.assertTrue(candidate["qualified"])
        self.assertEqual(candidate["support"],60000)
        self.assertEqual(candidate["range_low"],59600)
        self.assertEqual(select_candidate(restored,bars,"BEARISH",first+3600,{},PARAMS),candidate)

    def test_retest_expires_and_rejects_bad_data_or_regime(self):
        for reason in ("expired","gap","bullish"):
            bars=candles();state={}
            start=bars[-1]["start"]
            select_candidate(state,bars,"BEARISH",start,dict(qualified=True,support=60000),PARAMS)
            for i in range(1,8):
                bars.append(dict(start=start+i*3600,open=59900,high=59910,low=59600,close=59800))
            if reason=="gap":
                bars[-2]["start"]-=60
            regime="BULLISH" if reason=="bullish" else "BEARISH"
            result=select_candidate(state,bars,regime,bars[-1]["start"],dict(qualified=False),PARAMS)
            self.assertFalse(result["qualified"])
            self.assertIsNone(state["failed_bounce_pending"])

    def test_reward_gate_requires_room_after_costs(self):
        good=reward_gate(61000,dict(range_low=59000,atr=800),PARAMS,COSTS)
        self.assertTrue(good["allowed"])
        small=reward_gate(61000,dict(range_low=60990,atr=800),PARAMS,COSTS)
        self.assertFalse(small["allowed"])
        self.assertTrue(reward_gate(59000,dict(range_high=61000,atr=800),PARAMS,COSTS,direction="LONG")["allowed"])
        self.assertFalse(reward_gate(61000,dict(range_low=59000,atr=float("nan")),PARAMS,COSTS)["allowed"])

    def test_profit_protection_covers_modeled_fees_and_slippage_both_sides(self):
        for side,direction in (("LONG",1),("SHORT",-1)):
            leg=dict(status="OPEN",side=side,entry_price=60000,atr_at_entry=1000,
                     original_contracts=1,allocated_fees_usd=.48,firm_stop=60000-direction*1500)
            state={"position_legs":{"legs":[leg]}}
            protect_legs(state,60000+direction*1124,PARAMS,COSTS)
            self.assertFalse(leg.get("profit_protection_active",False))
            protect_legs(state,60000+direction*1125,PARAMS,COSTS)
            self.assertTrue(leg["profit_protection_active"])
            stop=leg["firm_stop"]
            exit_price=stop*(1-direction*.0001)
            net=direction*(exit_price-60000)*.01-.48-(exit_price*.01*.0006+.12)
            self.assertAlmostEqual(net,0,places=8)
            stored=json.loads(json.dumps(state))
            protect_legs(stored,60000+direction*1300,PARAMS,COSTS)
            self.assertEqual(stored["position_legs"]["legs"][0]["firm_stop"],stop)

    def test_prior_policy_counters_are_archived_without_account_changes(self):
        state={"continuation_trial":{"mode":"shadow","signals_detected":6,"active":None},
               "account_marker":{"fills":39}}
        result=trial.book(state)
        self.assertEqual(result["signals_detected"],0)
        self.assertEqual(state["continuation_policy_history"][0]["signals_detected"],6)
        self.assertEqual(state["account_marker"]["fills"],39)

