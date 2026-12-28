"""Paper-only market-plan lifecycle using the existing atomic execution ledger."""
import copy
import json
from datetime import datetime, timezone
from pathlib import Path
from paper_market_plan import SETTINGS, evaluate
from paper_plan_risk import allocate

RELEASE="paper-20261219-alpha-r2"


def reconcile(state, account, at):
    if not SETTINGS["enabled"]:
        from paper_continuation_trial import reconcile as legacy
        return legacy(state,account,at)
    marked=account["gross"]-account["fees"]+account["funding"]+account["signed"]*.01*(account["mark"]-account["average"])
    stats=state.setdefault("market_plan_stats",dict(started_at=at,baseline_marked_pnl_usd=marked,
        baseline_fill_count=len(account["fills"]),peak_pnl_usd=0.,max_drawdown_usd=0.))
    net=marked-stats["baseline_marked_pnl_usd"]
    stats.update(marked_pnl_usd=net, fills_since_activation=len(account["fills"])-stats["baseline_fill_count"],updated_at=at)
    stats["peak_pnl_usd"]=max(stats["peak_pnl_usd"],net)
    stats["max_drawdown_usd"]=max(stats["max_drawdown_usd"],stats["peak_pnl_usd"]-net)


def install(e, base_execute, base_diagnostics):
    legacy_execute=e.execute_target
    legacy_diagnostics=e.paper_entry_diagnostics
    original_load=e.load_engine_state
    costs=json.loads(Path(__file__).with_name("paper_settings.json").read_text())
    state_ref=None
    authorization=None

    def load(store):
        nonlocal state_ref
        state_ref=original_load(store)
        return state_ref
    e.load_engine_state=load
    e.paper_plan_active=lambda: SETTINGS["enabled"]
    original_dashboard=e.build_dashboard_engine_state
    def dashboard(*args,**kwargs):
        result=original_dashboard(*args,**kwargs)
        if SETTINGS["enabled"]:
            result.update(version=SETTINGS["version"],max_position_contracts=SETTINGS["max_contracts"],
                          max_conviction_contracts=SETTINGS["max_contracts"],fixed_contracts_per_trade=SETTINGS["initial_contracts"],
                          entry_authority="MARKET_PLAN",plan_parameters=dict(SETTINGS))
        return result
    e.build_dashboard_engine_state=dashboard

    def campaign(state,signed,price,bar):
        saved=state.get("market_plan_campaign") or {}
        if not signed:
            state["market_plan_campaign"]={}
        elif saved.get("side") != ("LONG" if signed>0 else "SHORT"):
            state["market_plan_campaign"]=dict(side="LONG" if signed>0 else "SHORT",adds=0,
                last_increase_bar=bar,last_increase_price=price,setup_at=e.iso_utc(),
                carried_position=True,warning_reduced=False)
        return state["market_plan_campaign"]

    def diagnostics(state,sig,macro,funding,candles,diag):
        nonlocal state_ref
        state_ref=state
        if not SETTINGS["enabled"]:
            return legacy_diagnostics(state,sig,macro,funding,candles,diag)
        if hasattr(e,"_plan_account"):
            reconcile(state,e._plan_account.state(),e.iso_utc())
        base_diagnostics(state,sig,macro,funding,candles,diag)
        state["paper_release"]=RELEASE
        if "continuation_trial" in state:
            state["continuation_trial"]["mode"]="retired"
        data=state.get("signal_data_quality") or {}
        signed=int((state.get("last_exchange_position") or {}).get("signed_contracts") or 0)
        c=campaign(state,signed,float((state.get("last_exchange_position") or {}).get("avg_entry_price") or sig.price),data.get("expected_closed_start"))
        plan=evaluate(candles,macro.get("state"),data.get("expected_closed_start"),signed,c,
                      atr=sig.atr,volume_ratio=sig.volume_ratio,entries_allowed=data.get("entries_allowed"))
        if plan.get("valid") and not plan.get("warnings"):
            c["warning_reduced"]=False
        setup_at=datetime.fromtimestamp((data.get("expected_closed_start") or 0)+3600,timezone.utc).isoformat()
        plan.update(generated_at=e.iso_utc(),setup_at=setup_at,parameters=dict(SETTINGS),execution_mode="PAPER")
        state["market_plan"]=plan
        diag["order_authority"]="MARKET_PLAN"
        diag["next_action"]=plan["intent"]
        state["phantom"]=e.default_engine_state()["phantom"]
    e.paper_entry_diagnostics=diagnostics

    def audit(state,plan,risk,result=None):
        event=dict(at=e.iso_utc(),action_id=plan.get("action_id"),intent=plan.get("intent"),
                   approved=risk.get("allowed"),reason=risk.get("reason"),
                   actual_signed=risk.get("actual_signed"),target=risk.get("approved_target"))
        if result:
            event.update(ok=result.get("ok"),order_id=(result.get("order") or {}).get("client_order_id"),
                         after_signed=(result.get("after") or {}).get("signed_contracts"))
        events=state.setdefault("market_plan_events",[])
        if not events or any(events[-1].get(k)!=event.get(k) for k in ("action_id","approved","reason","actual_signed","target","order_id")):
            events.append(event)
            del events[:-300]

    def execute(cb,store,target,reason,signal_class=None):
        nonlocal authorization
        if not SETTINGS["enabled"]:
            return legacy_execute(cb,store,target,reason,signal_class=signal_class)
        state=state_ref
        current=e.get_live_net_position(cb)
        signed=int(current.get("signed_contracts") or 0)
        increasing=bool(target and (signed*target<=0 or abs(target)>abs(signed)))
        if increasing:
            if state is None or authorization is None or authorization.get("target")!=target:
                return dict(ok=False,reason="New exposure requires a current market-plan authorization",before=current,after=current,plan=e.safe_target_order_plan(signed,signed))
            plan=state["market_plan"]
            product=e.obj_to_dict(cb.get_product(e.PERP_PRODUCT_ID))
            fresh=allocate(e,cb,state,plan,signed,float(current.get("current_price") or 0),
                           float((state.get("last_signal") or {}).get("atr") or 0),e.get_funding_rate(product),costs)
            state["market_plan_risk"]=fresh
            if not fresh["allowed"] or fresh["approved_target"]!=target:
                authorization=None
                return dict(ok=False,reason=fresh["reason"],before=current,after=current,plan=e.safe_target_order_plan(signed,signed))
        authorization=None
        # Base execution includes the second independent stop-budget check.
        result=base_execute(cb,store,target,reason,signal_class=signal_class)
        if state is not None and result.get("ok"):
            after=int((result.get("after") or {}).get("signed_contracts") or 0)
            if after!=signed:
                plan=state.get("market_plan") or {}
                c=state.setdefault("market_plan_campaign",{})
                if increasing:
                    prior_adds=c.get("adds",0)
                    c.update(side="LONG" if after>0 else "SHORT",adds=prior_adds+1 if signed else 0,
                        last_increase_bar=plan.get("bar_start"),last_increase_price=(result.get("fills") or {}).get("avg_price") or current["current_price"],
                        setup_at=plan.get("setup_at"),invalidation_price=c.get("invalidation_price") or plan.get("invalidation_price"),warning_reduced=False)
                elif reason.startswith("MARKET_PLAN_REDUCE"):
                    c["warning_reduced"]=True
                if reason.startswith("MARKET_PLAN_"):
                    consumed=state.setdefault("market_plan_consumed",[])
                    consumed.append(plan.get("action_id"));del consumed[:-200]
                state["market_plan_last_execution"]=dict(at=e.iso_utc(),reason=reason,before_signed=signed,after_signed=after,
                    order_id=(result.get("order") or {}).get("client_order_id"))
                if not after:
                    state["market_plan_campaign"]={}
        return result
    e.execute_target=execute

    def action(cb,store,state,sig,product,candles,live_pos):
        nonlocal state_ref,authorization
        state_ref=state
        e._plan_account=cb.account
        # Record activation before the first new-policy fill, never reset the account.
        reconcile(state,cb.account.state(),e.iso_utc())
        plan=state["market_plan"]
        signed=int(live_pos.get("signed_contracts") or 0)
        risk=allocate(e,cb,state,plan,signed,sig.price,sig.atr,e.get_funding_rate(product),costs)
        state["market_plan_risk"]=risk
        if not risk["allowed"]:
            audit(state,plan,risk)
            return None
        target=risk["approved_target"]
        reason="MARKET_PLAN_"+plan["intent"]+"_"+str(plan["side"])
        sizing=dict(signal_class=reason,target_abs_contracts=abs(target),final_contracts=abs(target),
                    score=None,confidence_pct=None,risk_budget=risk.get("stop_budget"),authority="MARKET_PLAN")
        state["last_core_sizing_decision"]=sizing
        e._CYCLE_CONTEXT["decision_context"].update(signal_class=reason,sizing_decision=sizing,market_plan=copy.deepcopy(plan))
        authorization=dict(target=target)
        try:
            result=e.execute_target(cb,store,target,reason,signal_class=reason)
        finally:
            authorization=None
        if result.get("ok"):
            state["last_completed_trade"]=result
            state["last_reported_trade_pnl_summary"]=result.get("running_pnl_summary")
            if result.get("is_exit_trade"): state["last_realized_trade"]=result
            if plan["intent"] in ("ENTER","ADD"):
                e.mark_cooldown(state,"perp_last_entry_at")
                e.mark_cooldown(state,"perp_last_"+plan["side"].lower()+"_entry_at")
            e.sync_bot_managed_position_after_trade(state,result,reason)
            e.record_trade_risk_result(state,result,reason)
            e.record_position_leg_execution(store,state,result,reason,sig,sizing)
            if plan["intent"]=="ENTER":
                e.resolve_adaptive_reentry_guard(state,plan["side"],plan.get("action_id"))
        audit(state,plan,state["market_plan_risk"],result)
        return result
    e.paper_plan_action=action

    def finalize(cb,store,state,sig,product,candles,live_pos,result):
        if not SETTINGS["enabled"]: return
        plan=state.get("market_plan") or {}
        actual=int(live_pos.get("signed_contracts") or 0)
        plan.update(actual_signed=actual,last_execution=state.get("market_plan_last_execution"))
        if state.get("kill_switch",{}).get("halt"):
            state["market_plan_risk"]=dict(allowed=False,reason="Kill switch active",actual_signed=actual,
                requested_target=actual,approved_target=actual,max_contracts=SETTINGS["max_contracts"],parameters=dict(SETTINGS))
        elif result and result.get("ok") and not str(result.get("reason") or (state.get("market_plan_last_execution") or {}).get("reason") or "").startswith("MARKET_PLAN_"):
            state["market_plan_risk"]=dict(allowed=False,reason="Protective or operator execution took priority; reassess next cycle",
                actual_signed=actual,requested_target=actual,approved_target=actual,max_contracts=SETTINGS["max_contracts"],parameters=dict(SETTINGS))
        state.setdefault("market_plan_risk",{})["actual_signed_after_cycle"]=actual
        state["market_plan_risk"]["new_orders_next_cycle_only"]=bool(result and result.get("ok"))
        reconcile(state,cb.account.state(),e.iso_utc())
    e.paper_plan_finalize=finalize
