"""Bounded continuation paper trial, using the existing execution and exit engine."""

import copy
import json
from pathlib import Path

from paper_strategy_experiment import select_candidate, reward_gate, protect_legs

SIGNAL_CLASS = "BEARISH_CONTINUATION"
SETTINGS = json.loads(Path(__file__).with_name("continuation_trial.json").read_text(encoding="utf-8-sig"))
if not isinstance(SETTINGS.get("enabled"), bool) or SETTINGS.get("max_contracts") != 1:
    raise ValueError("Continuation trial requires a boolean mode and a one-contract limit")


def book(state):
    prior = state.get("continuation_trial")
    version = SETTINGS["policy_version"]
    if prior and prior.get("policy_version") != version:
        if prior.get("active"):
            raise RuntimeError("Cannot change continuation policy with an active trial position")
        state.setdefault("continuation_policy_history", []).append(copy.deepcopy(prior))
        state.pop("continuation_trial")
    result = state.setdefault("continuation_trial", {
        "signals_detected": 0, "entries_taken": 0, "closed_trades": 0,
        "gross_usd": 0.0, "fees_usd": 0.0, "funding_usd": 0.0,
        "net_pnl_usd": 0.0, "unrealized_pnl_usd": 0.0,
        "peak_pnl_usd": 0.0, "max_drawdown_usd": 0.0,
        "rejections": {}, "events": [], "active": None,
    })
    result["policy_version"] = SETTINGS["policy_version"]
    result["parameters"] = {k: SETTINGS[k] for k in ("entry_mode", "retest_window_hours", "retest_tolerance_atr", "reward_filter_enabled", "min_net_reward_r", "continuation_min_net_reward_r", "min_reward_cost_multiple", "profit_protection_enabled", "profit_protection_trigger_r")}
    result["mode"] = "paper_trial" if SETTINGS["enabled"] else "shadow"
    result["max_contracts"] = 1
    result["replay"] = SETTINGS.get("replay")
    return result


def event(state, candle, status, reason):
    stats = book(state)
    if reason == "Continuation setup already consumed":
        return
    key = [candle, status, reason]
    if any(row["key"] == key for row in stats["events"][-200:]):
        return
    stats["events"].append(dict(key=key, candle_start=candle, status=status, reason=reason))
    stats["events"] = stats["events"][-200:]
    if status == "rejected":
        stats["rejections"][reason] = stats["rejections"].get(reason, 0) + 1
    stats["last_decision"] = dict(candle_start=candle, status=status, reason=reason)


def observe(state, candidate):
    stats = book(state)
    if candidate["qualified"] and candidate["candle_start"] != stats.get("last_signal_start"):
        stats["signals_detected"] += 1
        stats["last_signal_start"] = candidate["candle_start"]
        event(state, candidate["candle_start"], "detected", candidate["reason"])
    candidate["mode"] = stats["mode"]
    candidate["max_contracts"] = 1
    if candidate["qualified"] and not SETTINGS["enabled"]:
        event(state, candidate["candle_start"], "rejected", "Shadow observation")


def reconcile(state, account, at):
    stats = book(state)
    active = stats.get("active")
    if active:
        delta = {name: account[name] - active["before"][name] for name in ("gross", "fees", "funding")}
        unrealized = account["signed"] * 0.01 * (account["mark"] - account["average"])
        stats["unrealized_pnl_usd"] = unrealized
        live_net = delta["gross"] - delta["fees"] + delta["funding"]
        if not account["signed"]:
            for name in ("gross", "fees", "funding"):
                stats[name + "_usd"] += delta[name]
            stats["net_pnl_usd"] = stats["gross_usd"] - stats["fees_usd"] + stats["funding_usd"]
            stats["closed_trades"] += 1
            stats["active"] = None
            stats["last_closed_trade"] = dict(entry_at=active["opened_at"], exit_at=at,
                                               net_pnl_usd=live_net, **delta)
            live_net = 0.0
        equity = stats["net_pnl_usd"] + live_net + unrealized
    else:
        stats["unrealized_pnl_usd"] = 0.0
        equity = stats["net_pnl_usd"]
    stats["marked_pnl_usd"] = equity
    stats["peak_pnl_usd"] = max(stats["peak_pnl_usd"], equity)
    stats["max_drawdown_usd"] = max(stats["max_drawdown_usd"], stats["peak_pnl_usd"] - equity)


def eligibility(e, state, sig, funding, candidate):
    """All continuation gates are independent of the mean reversion score."""
    if not SETTINGS["enabled"]:
        return False, "Shadow observation"
    if not candidate.get("qualified"):
        return False, candidate.get("reason", "No continuation setup")
    candle = candidate["candle_start"]
    if (state.get("signal_data_quality") or {}).get("entries_allowed") is not True:
        return False, "Completed candle unavailable"
    if candle != (state.get("signal_data_quality") or {}).get("expected_closed_start"):
        return False, "Continuation setup expired"
    if (book(state).get("consumed_start") == candle or
            candidate.get("setup_id") and candidate.get("setup_id") == book(state).get("consumed_setup_id")):
        return False, "Continuation setup already consumed"
    if (state.get("last_exchange_position") or {}).get("signed_contracts"):
        return False, "Existing position"
    if book(state).get("active"):
        return False, "Continuation position already active"
    if (state.get("macro_regime") or {}).get("state") != "BEARISH":
        return False, "Requires bearish macro regime"
    for allowed, reason in (
        e.risk_allows_entry(state),
        e.funding_allows("SHORT", funding),
        e.adaptive_reentry_allows(state, "SHORT", candidate.get("armed_at") or e.iso_utc()),
    ):
        if not allowed:
            return False, reason
    if e.cooldown_status(state, "perp_last_short_entry_at")["active"]:
        return False, "Short cooldown active"
    if not 0 < sig.price < candidate["support"]:
        return False, "Live futures price has recovered above support"
    if SETTINGS["reward_filter_enabled"]:
        costs = json.loads(Path(__file__).with_name("paper_settings.json").read_text())
        estimate = reward_gate(sig.price, candidate, dict(SETTINGS, min_net_reward_r=SETTINGS["continuation_min_net_reward_r"]), costs)
        candidate["reward_estimate"] = estimate
        if not estimate["allowed"]:
            return False, estimate["reason"]
    return True, "One-contract paper continuation entry"


def install(e):
    original_update = e.update_phantom_state
    original_execute = e.execute_target
    original_diagnostics = e.paper_entry_diagnostics
    state_ref = None
    original_load = e.load_engine_state

    def load_state(store):
        nonlocal state_ref
        state_ref = original_load(store)
        return state_ref

    e.load_engine_state = load_state
    costs = json.loads(Path(__file__).with_name("paper_settings.json").read_text())
    original_leg_controls = e.update_position_leg_controls

    def leg_controls(state, live_pos, sig):
        result = original_leg_controls(state, live_pos, sig)
        protect_legs(state, sig.price, SETTINGS, costs, e.CONTRACT_SIZE_BTC, e.ATR_MULTIPLIER)
        return result

    e.update_position_leg_controls = leg_controls

    def diagnostics(state, sig, macro, funding, candles, diag):
        nonlocal state_ref
        state_ref = state
        state["paper_release"] = "paper-20261121-retest"
        original_diagnostics(state, sig, macro, funding, candles, diag)
        raw = diag["directions"]["SHORT"]["continuation"]
        parameters = dict(SETTINGS, current_atr=sig.atr)
        candidate = select_candidate(state, candles, macro.get("state"),
                                     state["signal_data_quality"]["expected_closed_start"], raw, parameters)
        diag["directions"]["SHORT"]["continuation"] = candidate
        context = dict(atr=sig.atr,
                       range_low=min(c["low"] for c in candles[-24:]) if candles else None,
                       range_high=max(c["high"] for c in candles[-24:]) if candles else None)
        state["entry_reward_context"] = context
        if SETTINGS["reward_filter_enabled"]:
            for side, row in diag["directions"].items():
                estimate = reward_gate(sig.price, context, SETTINGS, costs, direction=side)
                row["gates"]["reward"] = dict(allowed=estimate["allowed"], reason=estimate["reason"])
                row["reward_estimate"] = estimate
                if row["status"] == "eligible" and not estimate["allowed"]:
                    row.update(status="blocked", reason=estimate["reason"])
        prior_count = book(state)["signals_detected"]
        observe(state, candidate)
        if book(state)["signals_detected"] != prior_count:
            e.log.info("Paper continuation setup: %s", json.dumps(candidate, sort_keys=True))
        book(state).setdefault("started_at", e.iso_utc())
        if candidate.get("qualified") and SETTINGS["enabled"]:
            allowed, reason = eligibility(e, state, sig, funding, candidate)
            candidate["entry_allowed"] = allowed
            candidate["entry_reason"] = reason
            if allowed and not any(row.get("status") == "eligible" for row in diag["directions"].values()):
                diag["next_action"] = "CONTINUATION_ENTRY_CAN_ARM"
            if not allowed:
                event(state, candidate["candle_start"], "rejected", reason)

    e.paper_entry_diagnostics = diagnostics

    def update(state, sig, funding, candles):
        confirmed = original_update(state, sig, funding, candles)
        candidate = ((state.get("entry_diagnostics") or {}).get("directions") or {}).get("SHORT", {}).get("continuation", {})
        if not candidate.get("qualified"):
            return confirmed
        if confirmed or state["phantom"]["state"] != "MONITORING":
            event(state, candidate["candle_start"], "rejected", "Existing core setup has priority")
            return confirmed
        allowed, reason = eligibility(e, state, sig, funding, candidate)
        if not allowed:
            event(state, candidate["candle_start"], "rejected", reason)
            return None
        state["continuation_approval"] = dict(candidate)
        state["phantom"].update(
            state="COMMITTED_ENTRY", direction="SHORT", signal_class=SIGNAL_CLASS,
            armed_at=candidate.get("armed_at") or e.iso_utc(), committed_at=e.iso_utc(),
            expires_at=e._iso_plus_minutes(1), locked_target_contracts=1,
            locked_score=sig.short_score, locked_confidence_pct=0,
            reason=reason, armed_candle_start=candidate["candle_start"],
        )
        return "SHORT"

    e.update_phantom_state = update

    def execute(cb, store, target, reason, signal_class=None):
        state = state_ref
        current = e.get_live_net_position(cb)
        signed = int(current.get("signed_contracts") or 0)
        if target == signed:
            return original_execute(cb, store, target, reason, signal_class=signal_class)
        increasing = bool(target and (signed * target <= 0 or abs(target) > abs(signed)))
        continuation = SIGNAL_CLASS in (signal_class or reason or "")
        before = cb.account.state()
        if continuation and increasing and state is None:
            return dict(ok=False, reason="Continuation state unavailable",
                        before=current, after=current, plan=e.safe_target_order_plan(signed, signed))
        if increasing and state is not None:
            stats = book(state)
            if stats.get("active") and not continuation:
                return dict(ok=False, reason="Continuation position cannot be added to or reversed",
                            before=current, after=current, plan=e.safe_target_order_plan(signed, signed))
            if not continuation and SETTINGS["reward_filter_enabled"]:
                estimate = reward_gate(float(current.get("current_price") or 0),
                                       state.get("entry_reward_context") or {},
                                       SETTINGS, costs, direction="LONG" if target > 0 else "SHORT")
                state["last_entry_reward_estimate"] = estimate
                if not estimate["allowed"]:
                    if signed and signed * target < 0:
                        target = 0
                    else:
                        return dict(ok=False, reason=estimate["reason"], before=current, after=current,
                                    plan=e.safe_target_order_plan(signed, signed))
            if continuation:
                approval = state.get("continuation_approval") or {}
                # Re-read mark, risk, funding and position at the execution boundary.
                from types import SimpleNamespace
                sig = SimpleNamespace(price=float(current.get("current_price") or 0))
                product = e.obj_to_dict(cb.get_product(e.PERP_PRODUCT_ID))
                state["last_exchange_position"] = current
                allowed, gate_reason = eligibility(e, state, sig, e.get_funding_rate(product), approval)
                if not allowed or signed or target != -1:
                    gate_reason = gate_reason if not allowed else "Continuation requires flat to short one contract"
                    event(state, approval.get("candle_start"), "rejected", gate_reason)
                    return dict(ok=False, reason=gate_reason, before=current, after=current,
                                plan=e.safe_target_order_plan(signed, signed))
        result = original_execute(cb, store, target, reason, signal_class=signal_class)
        if continuation and increasing and state is not None:
            stats = book(state)
            if result.get("ok") and cb.account.state()["signed"] == -1:
                stats["entries_taken"] += 1
                stats["consumed_start"] = state["continuation_approval"]["candle_start"]
                stats["consumed_setup_id"] = state["continuation_approval"].get("setup_id")
                stats["active"] = dict(opened_at=e.iso_utc(),
                    before={name: before[name] for name in ("gross", "fees", "funding")})
                event(state, stats["consumed_start"], "entered", reason)
            else:
                event(state, state.get("continuation_approval", {}).get("candle_start"), "rejected",
                      result.get("reason", "Execution rejected"))
        if state is not None:
            reconcile(state, cb.account.state(), e.iso_utc())
        return result

    e.execute_target = execute

