"""Pure, symmetric decisions from completed candles. Contract sizes live in risk."""
import json
import math
from pathlib import Path

SETTINGS = json.loads(Path(__file__).with_name("market_plan_settings.json").read_text())


# Coinbase's BTC perp skips the hourly candle during its weekly Friday
# maintenance break (22:00 UTC in winter). Without this, one missing bar made
# the 73-bar window invalid for three days every week.
MAX_FILLED_GAP_HOURS = 2


def fill_short_gaps(candles, expected, n, max_gap=MAX_FILLED_GAP_HOURS):
    """The last n hourly bars ending at expected, with short gaps filled.

    A missing hour becomes a flat candle at the previous close with zero
    volume, so it can never create a breakout, trend or momentum signal by
    itself. The newest bar must be real, the oldest bar must be real, and a
    gap longer than max_gap hours is left alone (the window stays invalid).
    """
    if not expected or not candles:
        return list(candles[-n:])
    by_start = {}
    for c in candles:
        try:
            by_start[int(float(c["start"]))] = c
        except (KeyError, TypeError, ValueError):
            return list(candles[-n:])
    first = int(expected) - (n - 1) * 3600
    if int(expected) not in by_start or first not in by_start:
        return list(candles[-n:])
    rows, gap = [], 0
    for i in range(n):
        start = first + i * 3600
        bar = by_start.get(start)
        if bar is None:
            gap += 1
            if gap > max_gap:
                return list(candles[-n:])
            prev = float(rows[-1]["close"])
            bar = dict(start=start, open=prev, high=prev, low=prev, close=prev, volume=0.0, filled=True)
        else:
            gap = 0
        rows.append(bar)
    return rows


def evaluate(candles, macro, expected, signed, campaign, *, atr, volume_ratio, entries_allowed, settings=None):
    p = settings or SETTINGS
    n = max(p["breakout_hours"], p["trend_hours"], p["momentum_hours"]) + 1
    rows = fill_short_gaps(candles, expected, n)
    result = dict(version=p["version"], bar_start=expected, regime=macro,
                  intent="WAIT", side=None, phase="WAITING", actual_signed=signed,
                  valid=False, reason="Completed hourly data unavailable", scenarios={})
    if len(rows) != n or not expected or not entries_allowed:
        return result
    try:
        for i, c in enumerate(rows):
            if c["start"] != expected - (n-1-i)*3600:
                raise ValueError("Nonconsecutive hourly candles")
            o,h,l,cl,v = [float(c[k]) for k in ("open","high","low","close","volume")]
            if not all(math.isfinite(x) for x in (o,h,l,cl,v)) or not (0 < l <= min(o,cl) <= max(o,cl) <= h) or v < 0:
                raise ValueError("Invalid OHLCV")
        if not all(math.isfinite(float(x)) and float(x)>0 for x in (atr,)) or not math.isfinite(float(volume_ratio)):
            raise ValueError("Invalid signal measurements")
    except (KeyError, TypeError, ValueError):
        result["reason"] = "Stale, missing or invalid hourly data"
        return result
    close = float(rows[-1]["close"])
    mean = sum(float(c["close"]) for c in rows[-p["trend_hours"]:])/p["trend_hours"]
    momentum = close-float(rows[-1-p["momentum_hours"]]["close"])
    high = max(float(c["high"]) for c in rows[-1-p["breakout_hours"]:-1])
    low = min(float(c["low"]) for c in rows[-1-p["breakout_hours"]:-1])
    recent = rows[-1-p["momentum_hours"]:-1]
    result.update(valid=True, close=close, atr=atr, trend_mean=mean, momentum=momentum,
                  volume_ratio=volume_ratio, entry_trigger=dict(LONG=high, SHORT=low),
                  add_trigger="Aligned directional macro, later hourly breakout, >=0.5 ATR progress, net profit and protected existing legs",
                  reduce_if="One deterioration warning; reduce once until alignment returns",
                  exit_if="Two warnings, campaign invalidation or a confirmed opposite entry",
                  protective_exits="Existing per-leg ATR, profit protection, TP1 and trailing exits remain first priority")
    for side, direction, required, level in (("LONG",1,"BULLISH",high),("SHORT",-1,"BEARISH",low)):
        checks = dict(macro=macro==required, breakout=direction*(close-level)>0,
                      trend=direction*(close-mean)>0, momentum=direction*momentum>0,
                      volume=volume_ratio>=p["minimum_volume_ratio"])
        macro_only = not checks["macro"] and all(value for key, value in checks.items() if key != "macro")
        neutral_entry = not signed and macro == "NEUTRAL" and macro_only and p.get("allow_neutral_breakout_entry", False)
        qualified = all(checks.values()) or neutral_entry
        reason = "Waiting for " + ", ".join(key for key, value in checks.items() if not value)
        if neutral_entry:
            reason = f"{side.title()} breakout confirmed in neutral macro. One-contract entry subject to risk checks."
        elif qualified:
            reason = "Confirmed hourly trend breakout"
        elif macro_only:
            reason = f"{side.title()} breakout confirmed. Waiting for {required.lower()} macro."
        result["scenarios"][side] = dict(qualified=qualified, neutral_entry=neutral_entry, macro_only=macro_only, checks=checks,
            trigger=level, invalidation=min(c["low"] for c in recent) if direction>0 else max(c["high"] for c in recent),
            reason=reason)
    if not signed:
        side = next((s for s,r in result["scenarios"].items() if r["qualified"]),None)
        result.update(intent="ENTER" if side else "WAIT", phase="READY" if side else "WAITING", side=side,
                      reason=result["scenarios"][side]["reason"] if side else next(
                          (row["reason"] for row in result["scenarios"].values() if row["macro_only"]),
                          "Neither directional plan is confirmed"))
        if side:
            result["invalidation_price"] = result["scenarios"][side]["invalidation"]
    else:
        side, direction = ("LONG",1) if signed>0 else ("SHORT",-1)
        other = "SHORT" if signed>0 else "LONG"
        warnings = []
        if direction*momentum<0: warnings.append("opposing momentum")
        if direction*(close-mean)<0: warnings.append("close crossed trend mean")
        if macro == ("BEARISH" if signed>0 else "BULLISH"): warnings.append("opposing macro")
        invalidation = campaign.get("invalidation_price")
        invalidated = bool(invalidation and direction*(close-invalidation)<=0)
        result.update(side=side, intent="HOLD", phase="OPEN", reason="Trend position held", warnings=warnings,
                      invalidation_price=invalidation)
        warning_exits = p.get("plan_warning_exits", True)
        if not warning_exits:
            # 2026-12 alpha: deterioration warnings, invalidation and opposite
            # entries are reported only. Per-leg stops and ATR trails own exits.
            result["warning_exits"] = False
        if warning_exits and (invalidated or len(warnings)>=2 or result["scenarios"][other]["qualified"]):
            result.update(intent="EXIT",phase="EXIT", reason="Campaign invalidation" if invalidated else "; ".join(warnings) or "Opposite entry confirmed")
        elif warning_exits and warnings and not campaign.get("warning_reduced"):
            result.update(intent="REDUCE",phase="REDUCE",reason="; ".join(warnings))
        elif not warnings or not warning_exits:
            extreme = max(c["high"] for c in recent) if signed>0 else min(c["low"] for c in recent)
            aligned = macro == ("BULLISH" if signed>0 else "BEARISH") and volume_ratio>=p["minimum_volume_ratio"]
            later = expected != campaign.get("last_increase_bar")
            progress = direction*(close-float(campaign.get("last_increase_price") or close)) >= p["add_progress_atr"]*atr
            if aligned and later and progress and direction*(close-extreme)>0:
                result.update(intent="ADD",phase="PRESS",reason="Fresh momentum confirmation after profitable progression")
    result["action_id"] = f'{p["version"]}:{expected}:{result["side"]}:{result["intent"]}'
    return result
