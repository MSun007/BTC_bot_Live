"""Approve exposure independently of the market-plan decision."""
import math
from paper_market_plan import SETTINGS
from paper_risk_budget import budget_target


MIN_OPENING_CONTRACTS = 2  # default when market_plan_settings omits min_opening_contracts


def opening_size_blocked(minimum):
    return f"Risk checks approved fewer than {minimum} contract{'s' if minimum != 1 else ''} for a new position"


OPENING_SIZE_BLOCKED = opening_size_blocked(MIN_OPENING_CONTRACTS)


def risk_sized_contracts(p, price, atr, atr_multiplier, contract_size, costs):
    """Contracts whose stop loss plus round-trip costs fits risk_per_position_usd."""
    risk = float(p.get("risk_per_position_usd") or 0)
    if risk <= 0:
        return min(p["max_contracts"], p["initial_contracts"])
    distance = atr * atr_multiplier
    round_trip = 2 * ((price + distance) * contract_size * (costs["fee_bps"] + costs["slippage_bps"]) / 10000 + costs["fee_per_contract"])
    unit = distance * contract_size + round_trip
    return max(0, min(p["max_contracts"], math.floor(risk / unit)))


def allocate(e, cb, state, plan, current, price, atr, funding, costs):
    p=SETTINGS
    ladder=p["position_size_ladder"]
    intent=plan.get("intent")
    side=plan.get("side")
    direction=1 if side=="LONG" else -1
    campaign=state.get("market_plan_campaign") or {}
    report=dict(allowed=False, reason=plan.get("reason"), intent=intent, actual_signed=current,
                requested_target=current, approved_target=current, max_contracts=p["max_contracts"],
                max_adds=p["max_adds"], daily_loss_limit_usd=e.DAILY_NET_LOSS_LIMIT_USD,
                sizing_ladder=list(ladder),
                parameters=dict(p), checked_at=e.iso_utc())
    report["daily_budget_remaining_usd"]=max(0.,min(e.DAILY_NET_LOSS_LIMIT_USD,e.DAILY_NET_LOSS_LIMIT_USD+float((state.get("risk") or {}).get("daily_net_pnl_usd") or 0)))
    report["maximum_leverage"]=e.MAX_EFFECTIVE_LEVERAGE
    report["minimum_equity_usd"]=e.MIN_FUTURES_EQUITY_BUFFER_USD
    scenario=(plan.get("scenarios") or {}).get(side,{})
    if intent=="ENTER":
        initial_contracts=min(p["max_contracts"], p["initial_contracts"])
        if p.get("risk_per_position_usd") and all(math.isfinite(float(x)) and float(x)>0 for x in (price,atr)):
            initial_contracts=risk_sized_contracts(p,float(price),float(atr),e.ATR_MULTIPLIER,e.CONTRACT_SIZE_BTC,costs)
            report["risk_per_position_usd"]=p["risk_per_position_usd"]
        report["requested_target"]=direction*initial_contracts
    elif intent=="ADD":
        next_rung=next((size for size in ladder if abs(current)<size<=p["max_contracts"]),abs(current))
        report["requested_target"]=direction*next_rung
    def reject(reason):
        report.update(allowed=False, reason=reason, approved_target=current)
        return report
    if intent not in ("ENTER","ADD","REDUCE","EXIT"):
        return reject(plan.get("reason","No action"))
    if not e.live_position_management_status(state, e.get_live_net_position(cb))["allow_bot_to_trade_position"]:
        return reject("External position is monitor-only")
    if state.get("kill_switch",{}).get("halt") or e._CYCLE_CONTEXT.get("order_attempted"):
        return reject("Halted or an order was already attempted this cycle")
    if intent in ("REDUCE","EXIT"):
        target=0 if intent=="EXIT" else (1 if current>0 else -1)*(abs(current)//2)
        report.update(allowed=bool(current),requested_target=target,approved_target=target,reason="Risk-reducing action")
        return report
    if not plan.get("valid") or (state.get("signal_data_quality") or {}).get("entries_allowed") is not True or plan.get("bar_start") != (state.get("signal_data_quality") or {}).get("expected_closed_start"):
        return reject("Completed candle is stale or invalid")
    if plan.get("action_id") in state.get("market_plan_consumed",[]):
        return reject("This hourly action has already filled")
    if not all(math.isfinite(float(x)) and float(x)>0 for x in (price,atr)):
        return reject("Invalid mark or ATR")
    if intent=="ENTER" and current:
        return reject("Entry requires flat; reversals must exit first")
    min_opening=max(1,int(p.get("min_opening_contracts",MIN_OPENING_CONTRACTS)))
    if intent=="ENTER" and abs(report["requested_target"]) < min_opening:
        return reject(opening_size_blocked(min_opening))
    if intent=="ADD":
        if current*direction<=0 or abs(current)>=p["max_contracts"] or campaign.get("adds",0)>=p["max_adds"]:
            return reject("Campaign size or add limit reached")
        if campaign.get("last_increase_bar")==plan.get("bar_start"):
            return reject("Adds require a later completed hour")
        legs=[l for l in (state.get("position_legs") or {}).get("legs",[]) if l.get("status")=="OPEN" and l.get("remaining_contracts",0)>0]
        if not (state.get("position_legs") or {}).get("reconciled") or sum(l["remaining_contracts"] for l in legs)!=abs(current):
            return reject("Existing legs are not reconciled")
        net=0.
        for leg in legs:
            entry=float(leg["entry_price"])
            stop=float(leg.get("firm_stop") or 0)
            if leg.get("tsl_active") and leg.get("tsl_stop"):
                stop=max(stop,leg["tsl_stop"]) if current>0 else min(stop,leg["tsl_stop"])
            entry_fee=float(leg.get("allocated_fees_usd") or 0)/max(1,int(leg.get("original_contracts") or leg["remaining_contracts"]))
            stop_fill=stop*(1-direction*costs["slippage_bps"]/10000)
            stop_net=direction*(stop_fill-entry)*e.CONTRACT_SIZE_BTC-entry_fee-stop_fill*e.CONTRACT_SIZE_BTC*costs["fee_bps"]/10000-costs["fee_per_contract"]
            if not math.isfinite(stop) or stop<=0 or stop_net < -0.000001:
                return reject("Existing exposure is not protected after estimated costs")
            mark_fill=price*(1-direction*costs["slippage_bps"]/10000)
            net+=leg["remaining_contracts"]*(direction*(mark_fill-entry)*e.CONTRACT_SIZE_BTC-entry_fee-mark_fill*e.CONTRACT_SIZE_BTC*costs["fee_bps"]/10000-costs["fee_per_contract"])
        if net<=0:
            return reject("Adds require an existing net-profitable position")
        if direction*(price-float(campaign.get("last_increase_price") or price))<p["add_progress_atr"]*atr:
            return reject("Live mark has not retained the required progress")
    trigger=scenario.get("trigger") if intent=="ENTER" else plan.get("close")
    if intent=="ENTER" and (not scenario.get("qualified") or direction*(price-float(trigger or price))<=0):
        return reject("Live mark no longer confirms the breakout")
    for ok, reason in (e.risk_allows_entry(state),e.funding_allows(side,funding),
                       e.macro_allows_core_direction(side,state.get("macro_regime") or {}),
                       e.adaptive_reentry_allows(state,side,campaign.get("setup_at") or plan["setup_at"])):
        if not ok: return reject(reason)
    if e.cooldown_status(state,"perp_last_"+side.lower()+"_entry_at")["active"]:
        return reject(side+" cooldown active")
    # TP1 is the actual engine's one-R first objective, not a hypothetical distant target.
    gross=atr*e.ATR_MULTIPLIER*e.CONTRACT_SIZE_BTC*p["profit_objective_r"]
    total_cost=2*((price+atr*e.ATR_MULTIPLIER)*e.CONTRACT_SIZE_BTC*(costs["fee_bps"]+costs["slippage_bps"])/10000+costs["fee_per_contract"])
    net_r=(gross-total_cost)/(atr*e.ATR_MULTIPLIER*e.CONTRACT_SIZE_BTC)
    minimum=p["min_add_net_reward_r"] if intent=="ADD" else p["min_entry_net_reward_r"]
    report["reward_estimate"]=dict(gross_reward_usd=gross,cost_usd=total_cost,net_reward_r=net_r,minimum_net_reward_r=minimum,objective_r=p["profit_objective_r"])
    if net_r<minimum or gross<p["min_reward_cost_multiple"]*total_cost:
        return reject("First profit objective does not clear the reward-after-costs hurdle")
    target=report["requested_target"]
    target,ok,reason,guard=e.portfolio_guard_resize_target(cb,target,current,price)
    report["portfolio_guard"]=guard
    if not ok: return reject(reason)
    equity=(guard.get("balance") or {}).get("total_usd_balance")
    if not equity or not math.isfinite(float(equity)) or float(equity)<=0:
        return reject("Verified positive paper equity is required")
    target,budget=budget_target(state,current,target,price,atr,daily_limit=e.DAILY_NET_LOSS_LIMIT_USD,
        contract_size=e.CONTRACT_SIZE_BTC,atr_multiplier=e.ATR_MULTIPLIER,fee_bps=costs["fee_bps"],
        fee_per_contract=costs["fee_per_contract"],slippage_bps=costs["slippage_bps"])
    report["stop_budget"]=budget
    if intent=="ENTER" and 0 < abs(target) < min_opening:
        return reject(opening_size_blocked(min_opening))
    report.update(allowed=target!=current,approved_target=target,reason=budget["reason"])
    return report
