"""Cockpit home page for the paper dashboard.

``install(d)`` runs after ``dashboard_clarity.install``. It serves ``cockpit.html``
at ``/``, keeps the previous dashboard unchanged at ``/classic``, and adds
``GET /api/cockpit``: one small JSON view of the paper snapshot for the new page.

Nothing here writes. The emergency button uses the existing PIN-checked
``/api/emergency_flatten`` endpoint. Missing values stay ``None`` so the page can
say "no data" instead of showing a made-up number.
"""
from __future__ import annotations

import json
import math
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import dashboard_clarity
from paper_health import assess_snapshot

PAGE_PATH = Path(__file__).with_name("cockpit.html")
CHECKS = ("macro", "breakout", "trend", "momentum", "volume")
CLASSIC_LINK = ('<a href="/" style="display:block;padding:12px;text-align:center;background:#082130;'
                'color:#4fe3ff;font-weight:700;text-decoration:none">Back to the cockpit</a>')
# The engine evaluates the plan on the last closed hour, so its bar start is 1 to
# 2 hours old in normal running. Past this it has stopped updating.
PLAN_STALE_SECONDS = 2 * 3600 + 900


def _num(value) -> Optional[float]:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _epoch(value) -> Optional[float]:
    number = _num(value)
    if number is not None:
        return number
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return None


def leg_stop(leg: Dict[str, Any], side: str) -> Optional[float]:
    """The stop that would trigger first for one leg."""
    levels = [_num(leg.get("firm_stop"))]
    if leg.get("tsl_active"):
        levels.append(_num(leg.get("tsl_stop")))
    levels = [x for x in levels if x]
    if not levels:
        return None
    return max(levels) if side == "LONG" else min(levels)


def open_legs(engine: Dict[str, Any], signed: int) -> List[Dict[str, Any]]:
    """Parts of the open trade that Larry still manages.

    Finished parts stay in the leg book with their old stops, so skip them. If the
    book does not match the position, the engine does not act on these levels.
    """
    book = engine.get("position_legs") or {}
    if not signed or book.get("reconciled") is False:
        return []
    return [leg for leg in book.get("legs") or []
            if leg.get("status", "OPEN") == "OPEN" and _num(leg.get("remaining_contracts", 1))]


def live_trade(account: Dict[str, Any], legs: List[Dict[str, Any]], signed: int, price: Optional[float],
               contract_size: float) -> Optional[Dict[str, Any]]:
    """Everything the live-trade section shows. None when there is no open trade."""
    if not signed:
        return None
    side, direction = ("LONG", 1) if signed > 0 else ("SHORT", -1)
    trip = next((t for t in account["trades"] if t["status"] == "OPEN"), {})
    parts, result_at_stops = [], 0.0
    for leg in legs:
        entry, stop, qty = _num(leg.get("entry_price")), leg_stop(leg, side), _num(leg.get("remaining_contracts"))
        parts.append({"contracts": qty, "entry": entry, "stop": stop, "target": _num(leg.get("tp1_trigger")),
                      "target_done": bool(leg.get("tp1_done")), "trailing": bool(leg.get("tsl_active")),
                      "protected": bool(leg.get("profit_protection_active"))})
        if result_at_stops is not None:
            result_at_stops = (result_at_stops + direction * (stop - entry) * contract_size * qty
                               if entry and stop and qty else None)
    stops = [p["stop"] for p in parts if p["stop"]]
    targets = [p for p in parts if p["target"] and not p["target_done"]]
    stop = (max(stops) if signed > 0 else min(stops)) if stops else None
    target = min(targets, key=lambda p: direction * p["target"]) if targets else None
    qty = target["contracts"] if target else None
    return {
        "stop": stop, "stop_away": direction * (price - stop) if price and stop else None,
        "target": target["target"] if target else None,
        "target_away": direction * (target["target"] - price) if price and target else None,
        # The engine closes half of that part, rounded up.
        "target_closes": math.ceil(qty / 2) if qty else None,
        "targets_done": bool(parts) and all(p["target_done"] for p in parts),
        "trailing": any(p["trailing"] for p in parts),
        "result_at_stops_usd": result_at_stops if parts else None,
        "opened_at": _epoch(trip.get("opened_at")), "hold_hours": trip.get("hold_hours"),
        "net_usd": trip.get("net"), "banked_usd": trip.get("gross"), "fees_usd": trip.get("fees"),
        "funding_usd": trip.get("funding"), "adds": trip.get("adds"), "parts": parts,
    }


def watched_side(plan: Dict[str, Any], signed: int, price: Optional[float]) -> Optional[str]:
    """Which direction the page should talk about."""
    if signed:
        return "LONG" if signed > 0 else "SHORT"
    if plan.get("side") in ("LONG", "SHORT"):
        return plan["side"]
    aligned = {"BULLISH": "LONG", "BEARISH": "SHORT"}.get(str(plan.get("regime") or "").upper())
    if aligned:
        return aligned
    trigger = plan.get("entry_trigger") or {}
    long_, short = _num(trigger.get("LONG")), _num(trigger.get("SHORT"))
    if price and long_ and short:
        return "LONG" if long_ - price < price - short else "SHORT"
    return None


def build(snapshot: Dict[str, Any], prices: Sequence[Tuple[float, float]] = (),
          now: Optional[float] = None) -> Dict[str, Any]:
    now = time.time() if now is None else now
    objects = snapshot.get("objects") or {}
    health = assess_snapshot(snapshot, now)
    account = dashboard_clarity.analyze_objects(objects, [], {}, now)
    if not account.get("ok"):
        return {"ok": False, "error": account.get("error") or "Paper account unavailable"}
    engine = json.loads(objects.get("perp_engine_state.json") or "{}")
    plan = engine.get("market_plan") or {}
    params = plan.get("parameters") or {}
    position = account["position"]
    signed = position["signed_contracts"]

    prices = [(t, p) for t, p in prices if t >= now - 72 * 3600]
    # Triggers come from BTC-USD spot, so compare them with the spot price and not
    # with the futures mark.
    if prices and now - prices[-1][0] <= 2 * 3600:
        price, source = prices[-1][1], "live"
    else:
        price, source = _num(plan.get("close")), "last_close"

    side = watched_side(plan, signed, price)
    scenario = (plan.get("scenarios") or {}).get(side) or {}
    checks = scenario.get("checks") or {}
    bar = _epoch(plan.get("bar_start"))
    size = _num(json.loads(objects.get("strategy_config.json") or "{}").get("CONTRACT_SIZE_BTC")) or 0.01
    trade = live_trade(account, open_legs(engine, signed), signed, price, size)
    trigger = plan.get("entry_trigger") or {}
    kill = engine.get("kill_switch") or {}
    last = engine.get("emergency_flatten_last") or {}
    return {
        "ok": True,
        "now": now,
        "health": {"healthy": bool(health.get("healthy")), "reason": health.get("reason")},
        "account": {
            "equity": account["equity"], "starting_equity": account["starting_equity"],
            "days_running": account["days_running"], "net_usd": account["waterfall"]["net_usd"],
            "fees_usd": account["waterfall"]["fees_usd"],
            "closed_trades": account["trade_stats"]["closed_trades"],
        },
        "position": {
            "side": side if signed else None, "contracts": abs(signed),
            "average": position["average"], "mark": position["mark"],
            "open_pnl_usd": position["open_pnl_usd"],
            # The stop price reaches first.
            "stop": trade["stop"] if trade else None,
        },
        "trade": trade,
        "plan": {
            "valid": plan.get("valid") is True,
            "stale": bar is None or now - bar > PLAN_STALE_SECONDS,
            "checked_at": bar + 3600 if bar is not None else None,
            "regime": plan.get("regime"), "side": side, "intent": plan.get("intent"),
            "triggers": {s: _num(trigger.get(s)) for s in ("LONG", "SHORT")},
            "checks": {k: checks[k] is True if k in checks else None for k in CHECKS},
            "hours": {k: params.get(k + "_hours") for k in ("breakout", "trend", "momentum")},
        },
        "price": {"value": price, "source": source,
                  "series": [[int(t), round(p, 2)] for t, p in prices]},
        "halt": {"on": bool(kill.get("halt")), "reason": str(kill.get("reason") or "")},
        "flatten": {
            "status": last.get("status"),
            "request_id": last.get("request_id") or (last.get("request") or {}).get("request_id"),
        },
        "release": engine.get("paper_release"),
    }


def install(d) -> None:
    from flask import Response, jsonify, render_template_string

    if getattr(d, "_cockpit_installed", False):
        return
    page = PAGE_PATH.read_text(encoding="utf-8")
    d._cockpit_installed = True
    cache: Dict[str, Any] = {"at": 0.0, "prices": []}

    def hourly_prices() -> List[Tuple[float, float]]:
        if time.time() - cache["at"] >= 30:
            try:
                df = d.candles_df("BTC-USD", "ONE_HOUR", 74)
                if df is not None and len(df):
                    cache["prices"] = [(float(t), float(p)) for t, p in zip(df["start"], df["close"]) if float(p) > 0]
            except Exception as exc:
                d.app.logger.warning("Cockpit prices unavailable: %s", type(exc).__name__)
            cache["at"] = time.time()
        return cache["prices"]

    def cockpit():
        response = Response(page, mimetype="text/html")
        response.headers["Cache-Control"] = "no-store"
        return response

    def classic():
        return render_template_string(d.HTML.replace("<body>", "<body>" + CLASSIC_LINK, 1))

    def api_cockpit():
        try:
            result = build(d.paper_snapshot(), hourly_prices())
            return jsonify(result), 200 if result["ok"] else 503
        except Exception:
            d.app.logger.exception("api_cockpit failed")
            return jsonify({"ok": False, "error": "Larry's data could not be read"}), 503

    d.app.view_functions["index"] = cockpit
    d.app.add_url_rule("/classic", "classic", classic)
    d.app.add_url_rule("/api/cockpit", "api_cockpit", api_cockpit)
