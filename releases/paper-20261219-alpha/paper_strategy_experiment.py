"""Completed-hour failed retests, entry economics, and fee-aware profit protection."""

import copy
from datetime import datetime, timezone
from math import isfinite

HOUR = 3600


def select_candidate(state, candles, regime, expected_start, raw, settings):
    if settings["entry_mode"] == "breakdown":
        result = dict(raw)
        result["atr"] = settings.get("current_atr")
        result["range_low"] = min(c["low"] for c in candles[-72:]) if candles else None
        return result
    previous = state.get("failed_bounce_evaluation") or {}
    if previous.get("candle_start") == expected_start:
        return copy.deepcopy(previous["candidate"])
    result = dict(qualified=False, candle_start=expected_start,
                  reason="Waiting for a fresh breakdown and failed bounce")
    recent = candles[-26:]
    valid = len(recent) == 26 and all(
        c["start"] == expected_start - (25 - i) * HOUR
        and all(isfinite(c.get(k, float("nan"))) and c.get(k, 0) > 0
                for k in ("low", "high", "open", "close"))
        and c["low"] <= min(c["open"], c["close"]) <= max(c["open"], c["close"]) <= c["high"]
        for i, c in enumerate(recent)
    )
    pending = state.get("failed_bounce_pending")
    atr = settings.get("current_atr")
    if not valid or not atr or not isfinite(atr) or atr <= 0:
        pending = None
        result["reason"] = "Invalid or incomplete retest data"
    elif regime != "BEARISH":
        pending = None
        result["reason"] = "Requires bearish macro regime"
    else:
        if pending and (expected_start > pending["expires_start"]
                        or pending.get("confirmed_start", expected_start) < expected_start):
            pending = None
        if pending and expected_start > pending["break_start"]:
            bar = candles[-1]
            touched = bar["high"] >= pending["support"] - settings["retest_tolerance_atr"] * atr
            rejected = bar["close"] < pending["support"] and bar["close"] < bar["open"]
            if touched and rejected:
                pending["confirmed_start"] = expected_start
                result.update(
                    qualified=True, reason="Completed-hour bounce rejected broken support",
                    support=pending["support"], atr=atr,
                    range_low=min(c["low"] for c in candles[-24:-1]),
                    setup_id=pending["setup_id"], armed_at=pending["armed_at"])
        if pending is None and raw.get("qualified"):
            pending = dict(break_start=expected_start, support=raw["support"],
                           expires_start=expected_start + settings["retest_window_hours"] * HOUR,
                           setup_id="retest-" + str(int(expected_start)),
                           armed_at=datetime.fromtimestamp(expected_start + HOUR, timezone.utc).isoformat())
        if pending and not result["qualified"]:
            result.update(reason="Waiting for failed bounce toward broken support",
                          support=pending["support"], expires_start=pending["expires_start"])
    state["failed_bounce_pending"] = pending
    state["failed_bounce_evaluation"] = dict(candle_start=expected_start, candidate=copy.deepcopy(result))
    return result


def reward_gate(price, candidate, settings, costs, contract_size=0.01, atr_multiplier=1.5, direction="SHORT"):
    floor = candidate.get("range_low" if direction == "SHORT" else "range_high")
    atr = candidate.get("atr")
    if not all(isinstance(x, (int, float)) and isfinite(x) and x > 0 for x in (price, floor, atr)):
        return dict(allowed=False, reason="Entry reward estimate unavailable")
    gross_reward = ((price - floor) if direction == "SHORT" else (floor - price)) * contract_size
    stop_risk = atr * atr_multiplier * contract_size
    execution_cost = price * contract_size * 2 * (costs["fee_bps"] + costs["slippage_bps"]) / 10000 + 2 * costs["fee_per_contract"]
    net_reward = gross_reward - execution_cost
    ratio = net_reward / stop_risk
    allowed = ratio >= settings["min_net_reward_r"] and gross_reward >= settings["min_reward_cost_multiple"] * execution_cost
    return dict(allowed=allowed, reason="Reward and cost hurdle passed" if allowed else "Insufficient room to recent range boundary after costs",
                range_boundary=floor, direction=direction, gross_reward_usd=gross_reward, estimated_cost_usd=execution_cost,
                net_reward_usd=net_reward, stop_risk_usd=stop_risk, net_reward_r=ratio)


def protect_legs(state, price, settings, costs, contract_size=0.01, atr_multiplier=1.5):
    if not settings["profit_protection_enabled"]:
        return
    fee = costs["fee_bps"] / 10000
    slip = costs["slippage_bps"] / 10000
    for leg in (state.get("position_legs") or {}).get("legs") or []:
        if leg.get("status") != "OPEN" or leg.get("profit_protection_active"):
            continue
        entry = leg.get("entry_price", 0)
        risk = leg.get("atr_at_entry", 0) * atr_multiplier
        qty = leg.get("original_contracts", 0)
        side = leg.get("side")
        if side not in ("LONG", "SHORT") or not all(isfinite(x) and x > 0 for x in (price, entry, risk, qty)):
            continue
        direction = 1 if side == "LONG" else -1
        if direction * (price - entry) < settings["profit_protection_trigger_r"] * risk:
            continue
        entry_fee = leg.get("allocated_fees_usd", 0) / qty
        fee_price = (entry_fee + costs["fee_per_contract"]) / contract_size
        protected_stop = ((entry + fee_price) / ((1 - slip) * (1 - fee))
                          if side == "LONG" else (entry - fee_price) / ((1 + slip) * (1 + fee)))
        # A tiny-ATR move must first clear execution costs.
        if direction * (price - protected_stop) <= 0:
            continue
        old_stop = leg["firm_stop"]
        leg["firm_stop"] = max(old_stop, protected_stop) if side == "LONG" else min(old_stop, protected_stop)
        leg["profit_protection_active"] = True
        leg["profit_protection_trigger_r"] = settings["profit_protection_trigger_r"]
        leg["cost_stop_price"] = protected_stop

