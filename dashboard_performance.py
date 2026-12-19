"""Performance analytics for the Larry dashboard, computed from one paper account.

Everything here is a pure function of the paper account state
(``paper_account.json``), the trade ledger, funding events and BTC candles, so
every number on the Performance panel comes from the same account and the same
start date. Nothing reads the network.

Definitions used on the dashboard:

* A *trade* is a round trip: the position goes from flat to open and back to
  flat (or flips side). TP1 partials, trailing exits and adds are fills inside
  one trade, not separate trades.
* Fees are charged to the trade whose fill paid them. On a reversal fill the
  fee is split by contracts closed versus contracts opened.
* Funding paid or received while a trade is open belongs to that trade.
* R is the trade's net P&L divided by the release's planned risk per position
  (``risk_per_position_usd``). Runs without a fixed risk budget show no R.
* Equity is marked to market: realized P&L, fees and funding as they happen,
  plus open P&L at each candle close. Drawdown is measured on that curve.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from statistics import median
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

R_BUCKETS: Tuple[Tuple[float, float, str], ...] = (
    (-math.inf, -1.0, "< -1R"),
    (-1.0, -0.5, "-1R to -0.5R"),
    (-0.5, 0.0, "-0.5R to 0"),
    (0.0, 0.5, "0 to 0.5R"),
    (0.5, 1.0, "0.5R to 1R"),
    (1.0, 2.0, "1R to 2R"),
    (2.0, 3.0, "2R to 3R"),
    (3.0, math.inf, "> 3R"),
)
MIN_SHARPE_DAYS = 30


def _ts(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return float(value)
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _iso(ts: Optional[float]) -> Optional[str]:
    return None if ts is None else datetime.fromtimestamp(ts, timezone.utc).isoformat()


def _f(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _mean(values: Sequence[float]) -> Optional[float]:
    return sum(values) / len(values) if values else None


def _median(values: Sequence[float]) -> Optional[float]:
    return median(values) if values else None


def normalize_fills(account: Dict[str, Any]) -> List[Dict[str, Any]]:
    fills = []
    for raw in account.get("fills") or []:
        t = _ts(raw.get("trade_time"))
        qty = abs(int(_f(raw.get("size"))))
        if t is None or qty <= 0:
            continue
        fills.append({
            "t": t, "side": str(raw.get("side") or "").upper(), "qty": qty,
            "price": _f(raw.get("price")), "fee": _f(raw.get("commission")),
            "gross": _f(raw.get("gross")), "before": int(_f(raw.get("before_signed"))),
            "after": int(_f(raw.get("after_signed"))),
            "client_order_id": raw.get("client_order_id"),
        })
    fills.sort(key=lambda f: f["t"])
    return fills


def normalize_funding(account: Dict[str, Any]) -> List[Tuple[float, float]]:
    events = []
    for boundary, event in (account.get("funding_events") or {}).items():
        amount = _f((event or {}).get("amount")) if isinstance(event, dict) else _f(event)
        if amount:
            events.append((_f(boundary), amount))
    events.sort()
    return events


def _new_trip(fill: Dict[str, Any], signed: int, release: Optional[str], reasons: Dict[str, str]) -> Dict[str, Any]:
    return {
        "side": "LONG" if signed > 0 else "SHORT", "opened_ts": fill["t"], "closed_ts": None,
        "entry_price": fill["price"], "exit_price": None, "max_contracts": abs(signed),
        "adds": 0, "fills": 0, "gross": 0.0, "fees": 0.0, "funding": 0.0,
        "open_reason": reasons.get(fill.get("client_order_id") or "", ""), "exit_reason": "",
        "release": release,
    }


def release_at(ts: float, releases: Sequence[Dict[str, Any]]) -> Optional[str]:
    current = None
    for rel in releases:
        at = _ts(rel.get("deployed_at"))
        if at is not None and at <= ts:
            current = rel.get("release")
    return current


def round_trips(fills: Sequence[Dict[str, Any]], funding: Sequence[Tuple[float, float]],
                reasons: Optional[Dict[str, str]] = None,
                releases: Sequence[Dict[str, Any]] = ()) -> Tuple[List[Dict[str, Any]], float]:
    """Group fills into trades. Returns (trades, funding received while flat)."""
    reasons = reasons or {}
    trips: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    for f in fills:
        before, after, qty = f["before"], f["after"], f["qty"]
        reason = reasons.get(f.get("client_order_id") or "", "")
        if before == 0:
            if after != 0:
                cur = _new_trip(f, after, release_at(f["t"], releases), reasons)
                cur["fees"] += f["fee"]
                cur["fills"] += 1
            continue
        if cur is None:  # account began with a position: adopt it as a trade
            cur = _new_trip(f, before, release_at(f["t"], releases), reasons)
            cur["entry_price"] = None
        flips = before * after < 0
        close_share = min(1.0, abs(before) / qty) if flips else 1.0
        cur["fees"] += f["fee"] * close_share
        cur["gross"] += f["gross"]
        cur["fills"] += 1
        if abs(after) > abs(before) and before * after > 0:
            cur["adds"] += 1
        cur["max_contracts"] = max(cur["max_contracts"], abs(after) if before * after > 0 else abs(before))
        if after == 0 or flips:
            cur.update(closed_ts=f["t"], exit_price=f["price"], exit_reason=reason)
            trips.append(cur)
            cur = None
            if flips:
                cur = _new_trip(f, after, release_at(f["t"], releases), reasons)
                cur["fees"] += f["fee"] * (1 - close_share)
                cur["fills"] += 1
    if cur is not None:
        trips.append(cur)
    flat_funding = 0.0
    for at, amount in funding:
        owner = None
        for trip in trips:
            end = trip["closed_ts"] if trip["closed_ts"] is not None else math.inf
            if trip["opened_ts"] < at <= end:
                owner = trip
                break
        if owner is None:
            flat_funding += amount
        else:
            owner["funding"] += amount
    return trips, flat_funding


def finish_trips(trips: List[Dict[str, Any]], risk_usd: Optional[float], now_ts: float,
                 open_upl: float = 0.0) -> List[Dict[str, Any]]:
    for trip in trips:
        is_open = trip["closed_ts"] is None
        end = now_ts if is_open else trip["closed_ts"]
        trip["status"] = "OPEN" if is_open else "CLOSED"
        trip["hold_hours"] = max(0.0, (end - trip["opened_ts"]) / 3600.0)
        trip["open_pnl"] = open_upl if is_open else 0.0
        trip["net"] = trip["gross"] - trip["fees"] + trip["funding"] + trip["open_pnl"]
        trip["r"] = (trip["net"] / risk_usd) if risk_usd else None
        trip["opened_at"] = _iso(trip["opened_ts"])
        trip["closed_at"] = _iso(trip["closed_ts"])
    return trips


def trade_stats(trips: Sequence[Dict[str, Any]], risk_usd: Optional[float]) -> Dict[str, Any]:
    closed = [t for t in trips if t["status"] == "CLOSED"]
    nets = [t["net"] for t in closed]
    wins = [t for t in closed if t["net"] > 0]
    losses = [t for t in closed if t["net"] < 0]
    win_sum = sum(t["net"] for t in wins)
    loss_sum = -sum(t["net"] for t in losses)
    avg_win = _mean([t["net"] for t in wins])
    avg_loss = _mean([t["net"] for t in losses])
    breakeven = None
    if avg_win is not None and avg_loss is not None and (avg_win - avg_loss) > 0:
        breakeven = -avg_loss / (avg_win - avg_loss) * 100.0
    gross = sum(t["gross"] for t in closed)
    fees = sum(t["fees"] for t in closed)
    funding = sum(t["funding"] for t in closed)

    def in_r(value):
        return None if value is None or not risk_usd else value / risk_usd

    hist = []
    if risk_usd:
        for lo, hi, label in R_BUCKETS:
            hist.append({"label": label, "count": sum(1 for t in closed if lo <= t["r"] < hi)})
    return {
        "closed_trades": len(closed),
        "open_trades": len(trips) - len(closed),
        "wins": len(wins), "losses": len(losses),
        "win_rate_pct": (len(wins) / len(closed) * 100.0) if closed else None,
        "breakeven_win_rate_pct": breakeven,
        "profit_factor": (win_sum / loss_sum) if loss_sum else None,
        "expectancy_usd": _mean(nets),
        "expectancy_r": in_r(_mean(nets)),
        "median_r": in_r(_median(nets)),
        "avg_win_usd": avg_win, "avg_loss_usd": avg_loss,
        "avg_win_r": in_r(avg_win), "avg_loss_r": in_r(avg_loss),
        "best_r": in_r(max(nets)) if nets else None,
        "worst_r": in_r(min(nets)) if nets else None,
        "gross_per_trade_usd": (gross / len(closed)) if closed else None,
        "cost_per_trade_usd": ((fees - funding) / len(closed)) if closed else None,
        "gross_per_trade_r": in_r(gross / len(closed)) if closed else None,
        "cost_per_trade_r": in_r((fees - funding) / len(closed)) if closed else None,
        "median_hold_hours": _median([t["hold_hours"] for t in closed]),
        "median_hold_win_hours": _median([t["hold_hours"] for t in wins]),
        "median_hold_loss_hours": _median([t["hold_hours"] for t in losses]),
        "avg_fills_per_trade": _mean([t["fills"] for t in closed]),
        "r_histogram": hist,
        "risk_per_trade_usd": risk_usd,
    }


def marked_equity(account: Dict[str, Any], fills: Sequence[Dict[str, Any]],
                  funding: Sequence[Tuple[float, float]], candles: Iterable[Tuple[float, float]],
                  contract_size: float, now_ts: float) -> List[Dict[str, Any]]:
    """Equity at every fill, funding payment and candle close since the account started."""
    start_ts = _ts(account.get("started_at")) or (fills[0]["t"] if fills else now_ts)
    start = _f(account.get("starting_equity"))
    events: List[Tuple[float, int, Any]] = [(start_ts, 0, None)]
    events += [(f["t"], 1, f) for f in fills]
    events += [(at, 2, amount) for at, amount in funding]
    events += [(t, 3, px) for t, px in candles if start_ts < t < now_ts and px > 0]
    events.sort(key=lambda e: (e[0], e[1]))
    signed, avg, cash, last_px = 0, 0.0, 0.0, None
    series = []
    for t, kind, payload in events:
        if kind == 1:
            f = payload
            cash += f["gross"] - f["fee"]
            before, after = f["before"], f["after"]
            if after == 0:
                avg = 0.0
            elif before == 0 or before * after < 0:
                avg = f["price"]
            elif abs(after) > abs(before):
                avg = (abs(before) * avg + f["qty"] * f["price"]) / abs(after)
            signed, last_px = after, f["price"]
        elif kind == 2:
            cash += payload
        elif kind == 3:
            last_px = payload
        upl = signed * contract_size * (last_px - avg) if signed and last_px else 0.0
        series.append({"t": t, "equity": start + cash + upl})
    mark = _f(account.get("mark"))
    upl_now = signed * contract_size * (mark - avg) if signed and mark else 0.0
    series.append({"t": now_ts, "equity": start + cash + upl_now})
    return series


def risk_stats(series: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    peak, max_dd_usd, max_dd_pct, peak_t, trough_t = None, 0.0, 0.0, None, None
    cur_peak_t = None
    for p in series:
        if peak is None or p["equity"] > peak:
            peak, cur_peak_t = p["equity"], p["t"]
        dd = peak - p["equity"]
        if peak > 0 and dd / peak * 100.0 > max_dd_pct:
            max_dd_usd, max_dd_pct, peak_t, trough_t = dd, dd / peak * 100.0, cur_peak_t, p["t"]
    current = series[-1]["equity"] if series else None
    by_day: Dict[str, float] = {}
    for p in series:
        by_day[datetime.fromtimestamp(p["t"], timezone.utc).strftime("%Y-%m-%d")] = p["equity"]
    daily = list(by_day.values())
    rets = [daily[i] / daily[i - 1] - 1 for i in range(1, len(daily)) if daily[i - 1] > 0]
    sharpe = None
    if len(daily) >= MIN_SHARPE_DAYS and len(rets) >= 2:
        mu = sum(rets) / len(rets)
        sd = math.sqrt(sum((r - mu) ** 2 for r in rets) / (len(rets) - 1))
        sharpe = mu / sd * math.sqrt(365) if sd > 0 else None
    return {
        "peak_equity": peak, "current_equity": current,
        "max_drawdown_usd": max_dd_usd, "max_drawdown_pct": max_dd_pct,
        "max_drawdown_peak_at": _iso(peak_t), "max_drawdown_trough_at": _iso(trough_t),
        "current_drawdown_usd": (peak - current) if peak is not None and current is not None else None,
        "current_drawdown_pct": ((peak - current) / peak * 100.0) if peak and current is not None else None,
        "days_of_data": len(daily), "sharpe": sharpe, "sharpe_min_days": MIN_SHARPE_DAYS,
    }


def exposure(fills: Sequence[Dict[str, Any]], start_ts: float, now_ts: float) -> Dict[str, Optional[float]]:
    secs = {"long": 0.0, "short": 0.0, "flat": 0.0}
    pos, cursor = 0, start_ts
    for f in fills:
        if f["t"] > cursor:
            secs["long" if pos > 0 else "short" if pos < 0 else "flat"] += f["t"] - cursor
            cursor = f["t"]
        pos = f["after"]
    if now_ts > cursor:
        secs["long" if pos > 0 else "short" if pos < 0 else "flat"] += now_ts - cursor
    total = sum(secs.values())
    return {k: (v / total * 100.0 if total else None) for k, v in secs.items()}


def benchmark(account: Dict[str, Any], candles: Sequence[Tuple[float, float]], now_ts: float) -> Dict[str, Any]:
    start_ts = _ts(account.get("started_at"))
    mark = _f(account.get("mark"))
    start_px = None
    if start_ts is not None:
        before = [px for t, px in candles if t <= start_ts and px > 0]
        after = [px for t, px in candles if t > start_ts and px > 0]
        start_px = before[-1] if before else (after[0] if after else None)
    later = [px for t, px in candles if t <= now_ts and px > 0]
    end_px = later[-1] if later else mark  # same price source at both ends when candles exist
    ret = ((end_px / start_px - 1) * 100.0) if start_px and end_px else None
    return {"btc_start_price": start_px, "btc_price": end_px or None, "btc_return_pct": ret}


def by_release(trips: Sequence[Dict[str, Any]], releases: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows: Dict[str, Dict[str, Any]] = {}
    order = [r.get("release") for r in releases]
    for trip in trips:
        key = trip.get("release") or "before first recorded release"
        row = rows.setdefault(key, {"release": key, "trades": 0, "closed": 0, "wins": 0,
                                    "gross": 0.0, "fees": 0.0, "funding": 0.0, "net": 0.0})
        row["trades"] += 1
        row["gross"] += trip["gross"]
        row["fees"] += trip["fees"]
        row["funding"] += trip["funding"]
        row["net"] += trip["net"]
        if trip["status"] == "CLOSED":
            row["closed"] += 1
            row["wins"] += trip["net"] > 0
    meta = {r.get("release"): r for r in releases}
    out = []
    for key, row in rows.items():
        rel = meta.get(key) or {}
        row["deployed_at"] = rel.get("deployed_at")
        row["config_version"] = rel.get("config_version")
        out.append(row)
    out.sort(key=lambda r: order.index(r["release"]) if r["release"] in order else -1)
    return out


def analyze(account: Dict[str, Any], *, reasons: Optional[Dict[str, str]] = None,
            releases: Sequence[Dict[str, Any]] = (), candles: Sequence[Tuple[float, float]] = (),
            risk_usd: Optional[float] = None, contract_size: float = 0.01,
            now_ts: Optional[float] = None, expected: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    now_ts = now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp()
    start_ts = _ts(account.get("started_at")) or now_ts
    starting = _f(account.get("starting_equity"))
    signed = int(_f(account.get("signed")))
    mark, avg = _f(account.get("mark")), _f(account.get("average"))
    upl = signed * contract_size * (mark - avg) if signed and mark else 0.0
    gross, fees, funding = _f(account.get("gross")), _f(account.get("fees")), _f(account.get("funding"))
    net = gross - fees + funding + upl
    releases = sorted([r for r in releases if _ts(r.get("deployed_at")) is not None],
                      key=lambda r: _ts(r.get("deployed_at")))
    fills = normalize_fills(account)
    fund = normalize_funding(account)
    trips, flat_funding = round_trips(fills, fund, reasons, releases)
    finish_trips(trips, risk_usd, now_ts, upl)
    candles = sorted((float(t), float(px)) for t, px in candles)
    series = marked_equity(account, fills, fund, candles, contract_size, now_ts)
    bench = benchmark(account, candles, now_ts)
    ret = (net / starting * 100.0) if starting else None
    waterfall = {
        "gross_realized_usd": gross, "fees_usd": fees, "funding_usd": funding,
        "open_pnl_usd": upl, "net_usd": net,
        "fees_pct_of_gross": (fees / gross * 100.0) if gross > 0 else None,
        "gross_minus_fees_usd": gross - fees,
    }
    # Releases live during this run: the one active when it started, then any later.
    active = [r for r in releases if (_ts(r.get("deployed_at")) or 0) <= start_ts][-1:]
    later = [r for r in releases if (_ts(r.get("deployed_at")) or 0) > start_ts]
    shown_releases = [dict(release=r.get("release"), deployed_at=r.get("deployed_at"),
                           config_version=r.get("config_version"), note=r.get("note"))
                      for r in active + later]
    return {
        "ok": True,
        "started_at": account.get("started_at"),
        "starting_equity": starting,
        "equity": starting + net,
        "return_pct": ret,
        "days_running": max(0.0, (now_ts - start_ts) / 86400.0),
        "waterfall": waterfall,
        "flat_funding_usd": flat_funding,
        "position": {"signed_contracts": signed, "average": avg or None, "mark": mark or None, "open_pnl_usd": upl},
        "trade_stats": trade_stats(trips, risk_usd),
        "trades": [{k: v for k, v in t.items() if not k.endswith("_ts")} for t in reversed(trips)],
        "risk": risk_stats(series),
        "equity_curve": [{"t": _iso(p["t"]), "equity": round(p["equity"], 4)} for p in series],
        "exposure_pct": exposure(fills, start_ts, now_ts),
        "benchmark": {**bench, "larry_return_pct": ret,
                      "difference_pct": (ret - bench["btc_return_pct"]) if ret is not None and bench["btc_return_pct"] is not None else None},
        "releases": shown_releases,
        "by_release": by_release(trips, releases),
        "expected": expected,
    }
