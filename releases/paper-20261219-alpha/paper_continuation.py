"""Paper-only bearish continuation signal and directional diagnostics."""

from math import isfinite

LOOKBACK_HOURS = 24
HOUR = 3600


def breakdown(candles, regime, expected_start):
    """Evaluate a fresh break of rolling support using completed hourly bars."""
    window = candles[-(LOOKBACK_HOURS + 2):]
    if len(window) < LOOKBACK_HOURS + 2 or not expected_start:
        return {"qualified": False, "reason": "Insufficient completed hourly candles"}
    for i, candle in enumerate(window):
        expected = expected_start - (len(window) - 1 - i) * HOUR
        low, close = candle["low"], candle["close"]
        if candle["start"] != expected or not (0 < low <= close and isfinite(close)):
            return {"qualified": False, "reason": "Stale, missing or invalid hourly data"}

    prior_floor = min(c["low"] for c in window[:-2])
    floor = min(c["low"] for c in window[1:-1])
    close = window[-1]["close"]
    fresh_break = window[-2]["close"] >= prior_floor and close < floor
    qualified = regime == "BEARISH" and fresh_break
    if regime != "BEARISH":
        reason = "Requires bearish macro regime"
    elif not fresh_break:
        reason = "No fresh close below 24-hour support"
    else:
        reason = "Fresh close below 24-hour support"
    return dict(qualified=qualified, reason=reason, candle_start=expected_start,
                support=floor, close=close)


def directional_decisions(e, state, sig, macro, funding, candles):
    """Report each core gate independently and evaluate continuation in shadow."""
    data = state["signal_data_quality"]
    risk_state = dict(state, risk=dict(state.get("risk") or {}))
    risk_ok, risk_reason = e.risk_allows_entry(risk_state)
    records = {}
    flat = not (state.get("last_exchange_position") or {}).get("signed_contracts")
    for side, score in (("LONG", sig.long_score), ("SHORT", sig.short_score)):
        macro_ok, macro_reason = e.macro_allows_core_direction(side, macro)
        funding_ok, funding_reason = e.funding_allows(side, funding)
        cooldown = e.cooldown_status(state, "perp_last_" + side.lower() + "_entry_at")
        score_ok = score >= max(e.SIGNAL_ARM_SCORE, e.ENTRY_MIN_SCORE)
        probe_ok = flat and e.SCORE3_PROBE_ENABLED and score == 3 and score >= e.SIGNAL_ARM_SCORE
        gates = {
            key: {"allowed": allowed, "reason": reason}
            for key, allowed, reason in (
                ("risk", risk_ok, risk_reason),
                ("macro", macro_ok, macro_reason),
                ("funding", funding_ok, funding_reason),
                ("cooldown", not cooldown["active"],
                 f"{cooldown['remaining_seconds']}s cooldown"),
                ("score", score_ok or probe_ok, f"Core score {score}/4"),
            )
        }
        blocked = [key for key, gate in gates.items() if not gate["allowed"]]
        if blocked:
            status = "blocked"
            reason = gates[blocked[0]]["reason"]
        elif probe_ok and not score_ok:
            status, reason = "eligible", "Score-3 probe requires confirmation"
        else:
            status, reason = "eligible", "Core score eligible"
        records[side] = dict(score=score, status=status, reason=reason, gates=gates)

    candidate = breakdown(candles, macro.get("state"), data["expected_closed_start"])
    records["SHORT"]["continuation"] = dict(candidate, mode="shadow")
    return records

