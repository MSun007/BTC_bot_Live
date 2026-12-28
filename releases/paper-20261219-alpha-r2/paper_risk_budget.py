"""Prospective paper-entry risk budgeting. Never prevents a reduction or exit."""
import math


def budget_target(state, current, target, price, atr, *, daily_limit,
                  contract_size, atr_multiplier, fee_bps, fee_per_contract,
                  slippage_bps):
    current, target = int(current), int(target)
    same = current * target > 0
    if target == 0 or (same and abs(target) <= abs(current)) or target == current:
        return target, {"allowed": True, "reason": "risk_reducing_or_unchanged"}
    result = {"allowed": False, "requested_target": target, "version": "stop_budget_v1"}
    inputs = (price, atr, daily_limit, contract_size, atr_multiplier, fee_bps,
              fee_per_contract, slippage_bps)
    if any(not math.isfinite(float(v)) for v in inputs) or min(price, atr, daily_limit, contract_size, atr_multiplier) <= 0 or min(fee_bps, fee_per_contract, slippage_bps) < 0:
        return current if same else 0, dict(result, reason="invalid_risk_inputs")
    daily_net = float(state.get("risk", {}).get("daily_net_pnl_usd", 0))
    if not math.isfinite(daily_net):
        return current if same else 0, dict(result, reason="invalid_daily_pnl")
    available = max(0., min(daily_limit, daily_limit + daily_net))
    fee_unit = price * contract_size * fee_bps / 10000 + fee_per_contract
    slip_unit = price * contract_size * slippage_bps / 10000
    reserved = 0.
    if same and current:
        legs = [leg for leg in state.get("position_legs", {}).get("legs", [])
                if leg.get("status") == "OPEN" and int(leg.get("remaining_contracts", 0)) > 0]
        if sum(int(leg['remaining_contracts']) for leg in legs) != abs(current):
            return current, dict(result, reason="unreconciled_open_risk")
        for leg in legs:
            stop = float(leg.get("firm_stop") or 0)
            trailing = float(leg.get("tsl_stop") or 0) if leg.get("tsl_active") else 0
            if not math.isfinite(stop) or stop <= 0 or not math.isfinite(trailing):
                return current, dict(result, reason="invalid_existing_stop")
            if trailing > 0:
                stop = max(stop, trailing) if current > 0 else min(stop, trailing)
            distance = max(0., price - stop if current > 0 else stop - price)
            reserved += int(leg['remaining_contracts']) * (distance * contract_size + fee_unit + slip_unit)
    elif current:
        # Closing the old side of a reversal consumes fees/slippage and any
        # unrecognized loss. Never spend an unrealized profit before its fill.
        average = float(state.get("last_exchange_position", {}).get("avg_entry_price") or price)
        adverse = max(0., average-price if current > 0 else price-average)
        reserved = abs(current) * (adverse * contract_size + fee_unit + slip_unit)
    distance = atr * atr_multiplier
    # Use the higher notional of entry/stop for both fee/slippage estimates.
    conservative_mark = price + distance
    round_trip_cost = 2 * (conservative_mark * contract_size * (fee_bps + slippage_bps) / 10000 + fee_per_contract)
    unit_risk = distance * contract_size + round_trip_cost
    capacity = max(0, math.floor((available-reserved) / unit_risk))
    desired_new = abs(target) - abs(current) if same else abs(target)
    qty = min(desired_new, capacity)
    final = (1 if target > 0 else -1) * ((abs(current) if same else 0) + qty)
    result.update(allowed=qty > 0, reason="within_stop_budget" if qty == desired_new else "resized_to_stop_budget" if qty else "stop_budget_exhausted",
                  daily_net_pnl_usd=daily_net, available_budget_usd=available,
                  existing_risk_reserved_usd=reserved, new_risk_per_contract_usd=unit_risk,
                  estimated_total_risk_usd=reserved + qty * unit_risk, final_target=final,
                  fee_bps=fee_bps, fee_per_contract=fee_per_contract, slippage_bps=slippage_bps)
    return final, result
