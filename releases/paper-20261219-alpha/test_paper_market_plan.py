import copy
import importlib.util
import pathlib
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from paper_market_plan import SETTINGS,evaluate
from paper_plan_risk import allocate
from paper_account import PaperStore,PaperAccount,PaperClient


# The v1 mechanics tests below pin the Nov 26 ladder settings so their
# synthetic 25-bar fixtures keep exercising warnings, exits and 4-contract
# sizing. AlphaSettingsTests covers the shipped v2 alpha settings.
LEGACY_V1 = dict(version="symmetric_trend_plan_v1", breakout_hours=24, plan_warning_exits=True,
                 risk_per_position_usd=0, min_opening_contracts=2)


class LegacySettings:
    def setUp(self):
        patcher = patch.dict(SETTINGS, LEGACY_V1)
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()


def bars(direction=1):
    result=[]
    for i in range(25):
        close=65000+direction*i*100
        result.append(dict(start=(i+1)*3600,open=close-direction*20,close=close,
                           high=close+30,low=close-30,volume=100))
    return result


def decision(direction=1,signed=0,campaign=None):
    return dict(evaluate(bars(direction),"BULLISH" if direction>0 else "BEARISH",90000,
                         signed,campaign or {},atr=100,volume_ratio=1.2,entries_allowed=True),setup_at="2026-11-21T00:00:00+00:00")


class PlanTests(LegacySettings, unittest.TestCase):
    def test_neutral_breakout_trial(self):
        trial = dict(SETTINGS, allow_neutral_breakout_entry=True)
        for direction, side, opposing in ((1, "LONG", "BEARISH"), (-1, "SHORT", "BULLISH")):
            candles = bars(direction)
            def plan(macro, signed=0, volume=1.2, settings=None):
                return evaluate(candles, macro, 90000, signed, {}, atr=100,
                                volume_ratio=volume, entries_allowed=True, settings=settings)

            baseline = plan("NEUTRAL")
            self.assertEqual(baseline["intent"], "WAIT")
            self.assertIn(f"{side.title()} breakout confirmed. Waiting for", baseline["reason"])
            entry = plan("NEUTRAL", settings=trial)
            self.assertEqual((entry["intent"], entry["side"]), ("ENTER", side))
            self.assertTrue(entry["scenarios"][side]["neutral_entry"])
            self.assertEqual(plan(opposing, settings=trial)["intent"], "WAIT")
            self.assertEqual(plan("NEUTRAL", volume=.5, settings=trial)["intent"], "WAIT")
            self.assertEqual(plan("NEUTRAL", signed=direction, settings=trial)["intent"], "HOLD")
            self.assertEqual(plan("NEUTRAL", signed=-direction, settings=trial)["intent"], "EXIT")
            self.assertEqual(plan("NEUTRAL", signed=-direction)["intent"], "EXIT")

    def test_symmetric_entries(self):
        for d in (-1,1):
            p=decision(d)
            self.assertEqual(p["intent"],"ENTER")
            self.assertEqual(p["side"],"LONG" if d>0 else "SHORT")

    def test_stale_gap_invalid_ohlc_volume_block(self):
        for mutate in (lambda c:c[-1].update(start=1),lambda c:c[-2].update(high=1),lambda c:c[-1].update(volume=float("nan"))):
            c=bars();mutate(c)
            self.assertFalse(evaluate(c,"BULLISH",90000,0,{},atr=100,volume_ratio=1.2,entries_allowed=True)["valid"])
        self.assertEqual(evaluate(bars(),"BULLISH",90000,0,{},atr=100,volume_ratio=.5,entries_allowed=True)["intent"],"WAIT")

    def test_add_requires_later_bar_and_progress(self):
        for d in (-1,1):
            close=bars(d)[-1]["close"]
            c=dict(last_increase_bar=86400,last_increase_price=close-d*150)
            self.assertEqual(decision(d,d,c)["intent"],"ADD")
            c["last_increase_bar"]=90000
            self.assertEqual(decision(d,d,c)["intent"],"HOLD")

    def test_opposite_confirmation_exits_instead_of_flipping(self):
        self.assertEqual(decision(-1,1)["intent"],"EXIT")
        self.assertEqual(decision(1,-1)["intent"],"EXIT")

    def test_one_warning_reduces_once(self):
        c=bars();c[-1].update(open=67120,close=67100,high=67130,low=67090)
        # Momentum over three hours is still positive; opposing macro gives one warning.
        p=evaluate(c,"BEARISH",90000,3,{},atr=100,volume_ratio=1.2,entries_allowed=True)
        self.assertEqual(p["intent"],"REDUCE")
        p=evaluate(c,"BEARISH",90000,1,{"warning_reduced":True},atr=100,volume_ratio=1.2,entries_allowed=True)
        self.assertEqual(p["intent"],"HOLD")


class RiskTests(LegacySettings, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.e=SimpleNamespace(DAILY_NET_LOSS_LIMIT_USD=125,MAX_EFFECTIVE_LEVERAGE=3,
          MIN_FUTURES_EQUITY_BUFFER_USD=2500,CONTRACT_SIZE_BTC=.01,ATR_MULTIPLIER=1.5,
          iso_utc=lambda:"now",_CYCLE_CONTEXT={},get_live_net_position=lambda cb:{},
          live_position_management_status=lambda s,p:{"allow_bot_to_trade_position":True},
          risk_allows_entry=lambda s:(True,"ok"),funding_allows=lambda s,f:(True,"ok"),
          macro_allows_core_direction=lambda s,m:(True,"ok"),adaptive_reentry_allows=lambda *a:(True,"ok"),
          cooldown_status=lambda *a:{"active":False},
          portfolio_guard_resize_target=lambda cb,t,c,p:(t,True,"ok",{"balance":{"total_usd_balance":10000}}))
        self.state=dict(signal_data_quality={"entries_allowed":True,"expected_closed_start":90000},risk={})
        self.costs=dict(fee_bps=6,slippage_bps=1,fee_per_contract=.12)

    def allocation(self,p,current=0,price=None,atr=500):
        return allocate(self.e,None,self.state,p,current,price or p.get("close",67400),atr,0,self.costs)

    def test_entry_and_daily_budget(self):
        p=decision()
        self.assertEqual(self.allocation(p,price=67410)["approved_target"],4)
        self.state["risk"]["daily_net_pnl_usd"]=-114
        result=self.allocation(p,price=67410)
        self.assertEqual(result["stop_budget"]["final_target"],1)
        self.assertFalse(result["allowed"])
        self.assertEqual(result["approved_target"],0)
        self.state["risk"]["daily_net_pnl_usd"]=-124
        self.assertFalse(self.allocation(p,price=67410)["allowed"])

    def test_costs_consumption_staleness_and_cycle_guard(self):
        p=decision()
        self.assertFalse(self.allocation(p,price=67410,atr=5)["allowed"])
        self.state["market_plan_consumed"]=[p["action_id"]]
        self.assertFalse(self.allocation(p,price=67410)["allowed"])
        self.state.pop("market_plan_consumed")
        self.state["signal_data_quality"]["entries_allowed"]=False
        self.assertFalse(self.allocation(p,price=67410)["allowed"])
        self.e._CYCLE_CONTEXT["order_attempted"]=True
        self.assertFalse(self.allocation(dict(p,intent="EXIT"),current=1)["allowed"])

    def test_reduction_bypasses_exhausted_entry_budget(self):
        self.state["risk"]["daily_net_pnl_usd"]=-125
        self.state["signal_data_quality"]["entries_allowed"]=False
        self.assertEqual(self.allocation(dict(decision(),intent="REDUCE"),current=3)["approved_target"],1)
        self.assertEqual(self.allocation(dict(decision(),intent="EXIT"),current=-3)["approved_target"],0)

    def test_adds_require_protection_profit_and_cap_for_both_sides(self):
        for d in (-1,1):
            price=bars(d)[-1]["close"]
            c=dict(last_increase_bar=86400,last_increase_price=price-d*600,adds=0)
            self.state["market_plan_campaign"]=c
            leg=dict(status="OPEN",remaining_contracts=1,original_contracts=1,entry_price=price-d*600,
                     firm_stop=price-d*400,side="LONG" if d>0 else "SHORT",allocated_fees_usd=.52)
            self.state["position_legs"]=dict(reconciled=True,legs=[leg])
            p=decision(d,d,c)
            a=self.allocation(p,current=d,price=price)
            self.assertTrue(a["allowed"],a)
            self.assertEqual(a["approved_target"],4*d)
            leg["firm_stop"]=price-d*800
            self.assertFalse(self.allocation(p,current=d,price=price)["allowed"])
            self.assertFalse(self.allocation(p,current=20*d,price=price)["allowed"])


class ActivePipelineTests(LegacySettings, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root=pathlib.Path(__file__).parent
        spec=importlib.util.spec_from_file_location("plan_pipeline",root/"larry_perp_v1.py")
        cls.e=importlib.util.module_from_spec(spec);sys.modules[spec.name]=cls.e
        spec.loader.exec_module(cls.e)

    def test_normal_active_action_fill_bookkeeping_idempotence_and_exit(self):
        e=self.e
        with tempfile.TemporaryDirectory() as temp,patch.dict(SETTINGS,enabled=True):
            store=PaperStore(pathlib.Path(temp)/"test.sqlite3")
            try:
                account=PaperAccount(store,e.PERP_PRODUCT_ID,fee_bps=6,fee_per_contract=.12,leverage=3,starting_equity=10000)
                account.observe(67410,0)
                cb=PaperClient(SimpleNamespace(get_product=lambda p:{"price":"67410","future_product_details":{"funding_rate":0}}),account)
                state=e.default_engine_state()
                state.update(signal_data_quality={"entries_allowed":True,"expected_closed_start":90000},
                             macro_regime={"state":"BULLISH"},last_signal={"atr":500},market_plan=decision())
                state["market_plan"]["setup_at"]=e.iso_utc()
                store.write_json(e.ENGINE_STATE_BLOB,state)
                state=e.load_engine_state(store)
                e._CYCLE_CONTEXT.update(order_attempted=False,decision_context={})
                sig=e.SignalSnapshot(67410,50,.5,64000,65000,66000,500,1.2,0,0,{}, {})
                with patch.object(e.time,"sleep"),patch.object(e,"send_trade_telegram"),patch.object(e,"send_trade_email"),patch.object(e,"ledger_running_totals",return_value={}),patch.object(e,"risk_allows_entry",return_value=(True,"ok")),patch.object(e,"DAILY_NET_LOSS_LIMIT_USD",125):
                    unauthorized=e.execute_target(cb,store,3,"UNAUTHORIZED")
                    self.assertFalse(unauthorized["ok"])
                    with patch("paper_risk_budget.budget_target", return_value=(1, {"reason":"resized_to_stop_budget"})):
                        store.begin()
                        blocked=e.paper_plan_action(cb,store,state,sig,cb.get_product(e.PERP_PRODUCT_ID),bars(),e.get_live_net_position(cb))
                        store.commit()
                    self.assertFalse(blocked["ok"])
                    self.assertEqual(account.state()["signed"],0)
                    self.assertEqual(account.state()["fills"],[])
                    store.begin()
                    result=e.paper_plan_action(cb,store,state,sig,cb.get_product(e.PERP_PRODUCT_ID),bars(),e.get_live_net_position(cb))
                    store.write_json(e.ENGINE_STATE_BLOB,state);store.commit()
                    self.assertTrue(result["ok"],result)
                    self.assertEqual(account.state()["signed"],4)
                    self.assertEqual(len(state["position_legs"]["legs"]),1)
                    self.assertEqual(state["market_plan_campaign"]["adds"],0)
                    self.assertTrue(state["bot_managed_position"])
                    reloaded=e.load_engine_state(store)
                    e._CYCLE_CONTEXT.update(order_attempted=False,decision_context={})
                    retry=e.paper_plan_action(cb,store,reloaded,sig,cb.get_product(e.PERP_PRODUCT_ID),bars(),e.get_live_net_position(cb))
                    self.assertIsNone(retry)
                    self.assertEqual(len(account.state()["fills"]),1)
                    reloaded["market_plan"]=dict(reloaded["market_plan"],intent="EXIT",action_id="exit-test")
                    store.begin()
                    exited=e.paper_plan_action(cb,store,reloaded,sig,cb.get_product(e.PERP_PRODUCT_ID),bars(),e.get_live_net_position(cb))
                    store.commit()
                    self.assertTrue(exited["ok"])
                    self.assertEqual(account.state()["signed"],0)
                    self.assertEqual(reloaded["position_legs"]["legs"][0]["status"],"CLOSED")
                    self.assertEqual(reloaded["market_plan_campaign"],{})
            finally: store.db.close()

    def test_actual_execution_builds_to_twenty_for_long_and_short(self):
        e=self.e
        from paper_strategy_experiment import protect_legs
        import paper_continuation_trial as trial
        costs=dict(fee_bps=6,slippage_bps=1,fee_per_contract=.12)
        for direction in (-1,1):
            with self.subTest(direction=direction),tempfile.TemporaryDirectory() as temp,patch.dict(SETTINGS,enabled=True):
                store=PaperStore(pathlib.Path(temp)/"test.sqlite3")
                try:
                    account=PaperAccount(store,e.PERP_PRODUCT_ID,fee_bps=6,fee_per_contract=.12,leverage=3,starting_equity=10000)
                    price=bars(direction)[-1]["close"]+direction*10
                    account.observe(price,0)
                    cb=PaperClient(SimpleNamespace(get_product=lambda p:{"price":str(account.state()["mark"]),"future_product_details":{"funding_rate":0}}),account)
                    state=e.default_engine_state()
                    state.update(signal_data_quality={"entries_allowed":True,"expected_closed_start":90000},macro_regime={"state":"BULLISH" if direction>0 else "BEARISH"},last_signal={"atr":500},market_plan=decision(direction))
                    store.write_json(e.ENGINE_STATE_BLOB,state);state=e.load_engine_state(store)
                    sig=e.SignalSnapshot(price,50,.5,64000,65000,66000,500,1.2,0,0,{}, {})
                    with patch.object(e.time,"sleep"),patch.object(e,"send_trade_telegram"),patch.object(e,"send_trade_email"),patch.object(e,"ledger_running_totals",return_value={}),patch.object(e,"risk_allows_entry",return_value=(True,"ok")),patch.object(e,"cooldown_status",return_value={"active":False}),patch.object(e,"DAILY_NET_LOSS_LIMIT_USD",125),patch.object(e,"MAX_CONVICTION_CONTRACTS",20):
                        for index,size in enumerate((4,6,10,15,20)):
                            bar=90000+index*3600
                            if index:
                                price+=direction*650
                                account.observe(price,0);sig.price=price
                                e.ensure_position_legs(state,e.get_live_net_position(cb),sig)
                                protect_legs(state,price,trial.SETTINGS,costs)
                                for leg in state["position_legs"]["legs"]:
                                    leg.update(tsl_active=True,tsl_stop=price-direction*100)
                                state["market_plan"].update(intent="ADD",phase="PRESS",bar_start=bar,action_id=f'add-{bar}-{direction}')
                                state["signal_data_quality"]["expected_closed_start"]=bar
                            e._CYCLE_CONTEXT.update(order_attempted=False,decision_context={})
                            store.begin()
                            result=e.paper_plan_action(cb,store,state,sig,cb.get_product(e.PERP_PRODUCT_ID),bars(direction),e.get_live_net_position(cb))
                            store.commit()
                            self.assertIsNotNone(result,state.get("market_plan_risk"))
                            self.assertTrue(result["ok"],result)
                            self.assertEqual(account.state()["signed"],direction*size)
                            self.assertEqual(len(state["position_legs"]["legs"]),index+1)
                        self.assertEqual(state["market_plan_campaign"]["adds"],4)
                        e._CYCLE_CONTEXT.update(order_attempted=False,decision_context={})
                        self.assertIsNone(e.paper_plan_action(cb,store,state,sig,cb.get_product(e.PERP_PRODUCT_ID),bars(direction),e.get_live_net_position(cb)))
                        self.assertEqual(len(account.state()["fills"]),5)
                finally:store.db.close()


if __name__=="__main__": unittest.main()
