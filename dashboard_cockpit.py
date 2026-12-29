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
    legs = (engine.get("position_legs") or {}).get("legs") or [] if signed else []
    stops = [s for s in (leg_stop(leg, side) for leg in legs) if s]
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
            "stop": (max(stops) if signed > 0 else min(stops)) if stops else None,
        },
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
