#!/usr/bin/env python3
"""
backtest.py — historical replay / backtest harness for Larry.

Purpose
-------
Answer the question five months of live tuning could not: does Larry's signal
have a real edge *net of fees*, and do candidate redesigns do better? It does so
by replaying strategy logic over historical BTC candles with the SAME indicator
and macro-regime functions the live engine uses, plus the paper fee model.

Fidelity
--------
- Signals: imports the REAL engine functions from larry_perp_v1.py
  (calculate_signals, calculate_macro_regime_from_candles,
  macro_allows_core_direction). The entry signal is therefore exactly Larry's.
- Costs: uses paper_settings.json (6 bps notional + $0.12/contract + 1 bps slip).
- Exits: models the locked-ATR stop (1.5x ATR), the trailing stop
  (activate +1.5%, trail 0.5%) and a single TP1 take-profit at a configurable
  R-multiple. First-touch wins; if stop and TP are both touched in one bar the
  stop is assumed (conservative).

Deliberate simplifications (documented so results aren't oversold)
------------------------------------------------------------------
- One position at a time, flat->enter->manage->exit. No progressive add-ons,
  phantom extensions, position legs, reversal probes or adaptive defense.
  This is intentional: we are measuring the CORE signal's edge, not the 90-knob
  machinery layered on top of it. Those can be added once the core question is
  answered.
- Entry fills at the NEXT bar's open (no look-ahead). Exits fill at the trigger
  price. Slippage applied to every fill.
- Fixed contract size per trade (edge % is size-independent; size only scales
  the fee-per-contract drag, which we model).

Usage
-----
  python backtest.py --demo                         # synthetic smoke test
  python backtest.py --candles btc_1h.csv           # real data, Larry (score>=3)
  python backtest.py --candles btc_1h.csv --min-score 4
  python backtest.py --candles btc_1h.csv --strategy trend
  python backtest.py --candles btc_1h.csv --strategy larry --compare trend

Candle file format (CSV with header, or JSON list of objects); ascending time:
  start,open,high,low,close,volume
  1700000000,37000,37250,36900,37100,123.4
  ...
`start` may be a unix epoch (s or ms) or ISO-8601; only ordering matters.
"""
from __future__ import annotations

import argparse
import csv as _csv
import json
import math
import random
import sys
import types
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple


# ----------------------------------------------------------------------------
# Import the real engine behind a paper_runtime stub.
# larry_perp_v1.py ends with `from paper_runtime import install_engine;
# install_engine(...)` at module scope, so we neutralise that side effect
# before importing. All other engine imports are stdlib.
# ----------------------------------------------------------------------------
def _load_engine():
    stub = types.ModuleType("paper_runtime")
    stub.install_engine = lambda *a, **k: None  # no-op
    sys.modules.setdefault("paper_runtime", stub)
    import importlib.util
    import pathlib
    path = pathlib.Path(__file__).with_name("larry_perp_v1.py")
    spec = importlib.util.spec_from_file_location("larry_engine", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["larry_engine"] = mod
    spec.loader.exec_module(mod)
    return mod


ENGINE = _load_engine()


def load_costs(path: str = "paper_settings.json") -> Dict[str, float]:
    try:
        with open(path) as fh:
            d = json.load(fh)
        return {
            "slippage_bps": float(d.get("slippage_bps", 1.0)),
            "fee_bps": float(d.get("fee_bps", 6.0)),
            "fee_per_contract": float(d.get("fee_per_contract", 0.12)),
        }
    except Exception:
        return {"slippage_bps": 1.0, "fee_bps": 6.0, "fee_per_contract": 0.12}


# ----------------------------------------------------------------------------
# Candle loading
# ----------------------------------------------------------------------------
def _f(x) -> float:
    try:
        return float(x)
    except Exception:
        return 0.0


def load_candles(path: str) -> List[Dict[str, float]]:
    with open(path) as fh:
        head = fh.read(1)
        fh.seek(0)
        if head == "[":
            rows = json.load(fh)
        else:
            rows = list(_csv.DictReader(fh))
    out = []
    for r in rows:
        out.append({
            "start": r.get("start") or r.get("time") or r.get("timestamp") or 0,
            "open": _f(r.get("open")),
            "high": _f(r.get("high")),
            "low": _f(r.get("low")),
            "close": _f(r.get("close")),
            "volume": _f(r.get("volume") if r.get("volume") is not None else r.get("vol")),
        })
    # ascending by start where comparable; else keep file order
    try:
        out.sort(key=lambda c: float(c["start"]))
    except Exception:
        pass
    return [c for c in out if c["close"] > 0]


def synthetic_candles(n: int = 4000, seed: int = 7) -> List[Dict[str, float]]:
    """Regime-switching geometric walk: alternating trend and chop, so both
    mean-reversion and trend strategies get fair terrain. For smoke-testing
    the harness only — NOT a market."""
    rng = random.Random(seed)
    price = 40000.0
    out = []
    drift = 0.0
    for i in range(n):
        if i % 400 == 0:
            drift = rng.choice([0.0006, -0.0006, 0.0, 0.0, 0.0003, -0.0003])  # trend vs chop
        ret = rng.gauss(drift, 0.006)
        close = max(1000.0, price * (1 + ret))
        hi = max(price, close) * (1 + abs(rng.gauss(0, 0.003)))
        lo = min(price, close) * (1 - abs(rng.gauss(0, 0.003)))
        vol = max(1.0, rng.gauss(100, 30))
        out.append({"start": 1700000000 + i * 3600, "open": price,
                    "high": hi, "low": lo, "close": close, "volume": vol})
        price = close
    return out


# ----------------------------------------------------------------------------
# Strategies: (candles[:i+1]) -> "LONG" | "SHORT" | None
# ----------------------------------------------------------------------------
def larry_strategy(min_score: int = 3) -> Callable[[List[Dict[str, float]]], Optional[str]]:
    """Larry's actual signal: engine.calculate_signals + macro directional gate."""
    def f(window: List[Dict[str, float]]) -> Optional[str]:
        sig = ENGINE.calculate_signals(window)
        macro = ENGINE.calculate_macro_regime_from_candles(window)
        if sig.long_score >= min_score and ENGINE.macro_allows_core_direction("LONG", macro)[0]:
            return "LONG"
        if sig.short_score >= min_score and ENGINE.macro_allows_core_direction("SHORT", macro)[0]:
            return "SHORT"
        return None
    return f


def trend_breakout_strategy(lookback: int = 20) -> Callable[[List[Dict[str, float]]], Optional[str]]:
    """Candidate redesign: trade WITH the trend on a breakout, not against it.
    Long when macro is BULLISH and price makes a new `lookback`-bar high;
    short when BEARISH and a new lookback-bar low. Pure illustration of the
    A/B mechanism — itself unvalidated until this harness scores it."""
    def f(window: List[Dict[str, float]]) -> Optional[str]:
        if len(window) < lookback + 1:
            return None
        macro = ENGINE.calculate_macro_regime_from_candles(window)
        state = str(macro.get("state", "NEUTRAL"))
        close = window[-1]["close"]
        prior_high = max(c["high"] for c in window[-lookback - 1:-1])
        prior_low = min(c["low"] for c in window[-lookback - 1:-1])
        if state == "BULLISH" and close >= prior_high:
            return "LONG"
        if state == "BEARISH" and close <= prior_low:
            return "SHORT"
        return None
    return f


# ----------------------------------------------------------------------------
# Backtest engine
# ----------------------------------------------------------------------------
@dataclass
class Fill:
    reason: str
    side: str          # BUY / SELL
    contracts: int
    price: float
    gross: float       # realized gross on this fill (0 for entries)
    fees: float


@dataclass
class Params:
    contracts: int = 4
    atr_mult: float = None          # defaults to engine ATR_MULTIPLIER
    tp1_r: float = None             # defaults to engine LEG_TP1_R_MULTIPLE (1.0)
    tsl_activation_pct: float = None
    tsl_trail_pct: float = None
    warmup: int = None              # defaults to MACRO_SLOW_SMA
    cooldown_bars: int = 1


def _fee(contracts: int, price: float, costs: Dict[str, float]) -> float:
    return contracts * (price * ENGINE.CONTRACT_SIZE_BTC * costs["fee_bps"] / 10000.0
                        + costs["fee_per_contract"])


def backtest(candles: List[Dict[str, float]],
             strategy: Callable[[List[Dict[str, float]]], Optional[str]],
             params: Params,
             costs: Dict[str, float]) -> Dict[str, Any]:
    atr_mult = params.atr_mult if params.atr_mult is not None else ENGINE.ATR_MULTIPLIER
    tp1_r = params.tp1_r if params.tp1_r is not None else ENGINE.LEG_TP1_R_MULTIPLE
    tsl_act = params.tsl_activation_pct if params.tsl_activation_pct is not None else ENGINE.TSL_ACTIVATION_PCT
    tsl_trail = params.tsl_trail_pct if params.tsl_trail_pct is not None else ENGINE.TSL_TRAIL_PCT
    warmup = params.warmup if params.warmup is not None else ENGINE.MACRO_SLOW_SMA
    qty = params.contracts
    cs = ENGINE.CONTRACT_SIZE_BTC
    slip = costs["slippage_bps"] / 10000.0

    fills: List[Fill] = []
    equity = 0.0
    equity_curve: List[float] = []
    peak = 0.0
    max_dd = 0.0

    pos = None  # dict: dir(+1/-1), entry, atr, stop, best, tsl_active, tp1, entry_contracts
    pending: Optional[str] = None  # direction to enter at next bar open
    cooldown = 0

    n = len(candles)
    for i in range(n):
        bar = candles[i]

        # 1) fill a pending entry at THIS bar's open
        if pending and pos is None:
            direction = 1 if pending == "LONG" else -1
            fill_px = bar["open"] * (1 + direction * slip)
            window = candles[:i + 1]
            a = ENGINE.atr(window, ENGINE.ATR_PERIOD) or 0.0
            if a > 0:
                stop = fill_px - direction * atr_mult * a
                tp1 = fill_px + direction * tp1_r * atr_mult * a
                pos = {"dir": direction, "entry": fill_px, "atr": a, "stop": stop,
                       "best": fill_px, "tsl_active": False, "tp1": tp1, "qty": qty}
                fee = _fee(qty, fill_px, costs)
                equity -= fee
                fills.append(Fill("ENTRY_" + pending, "BUY" if direction > 0 else "SELL",
                                  qty, fill_px, 0.0, fee))
            pending = None

        # 2) manage an open position against THIS bar's range
        if pos is not None:
            d = pos["dir"]
            exit_px = None
            reason = None
            # update best + maybe activate trailing stop
            if d > 0:
                pos["best"] = max(pos["best"], bar["high"])
                if not pos["tsl_active"] and bar["high"] >= pos["entry"] * (1 + tsl_act):
                    pos["tsl_active"] = True
                tsl_stop = pos["best"] * (1 - tsl_trail) if pos["tsl_active"] else None
                # first-touch priority: hard stop, then trailing, then TP (conservative)
                if bar["low"] <= pos["stop"]:
                    exit_px, reason = pos["stop"], "ATR_STOP"
                elif tsl_stop is not None and bar["low"] <= tsl_stop:
                    exit_px, reason = tsl_stop, "TSL_STOP"
                elif bar["high"] >= pos["tp1"]:
                    exit_px, reason = pos["tp1"], "TP1"
            else:
                pos["best"] = min(pos["best"], bar["low"])
                if not pos["tsl_active"] and bar["low"] <= pos["entry"] * (1 - tsl_act):
                    pos["tsl_active"] = True
                tsl_stop = pos["best"] * (1 + tsl_trail) if pos["tsl_active"] else None
                if bar["high"] >= pos["stop"]:
                    exit_px, reason = pos["stop"], "ATR_STOP"
                elif tsl_stop is not None and bar["high"] >= tsl_stop:
                    exit_px, reason = tsl_stop, "TSL_STOP"
                elif bar["low"] <= pos["tp1"]:
                    exit_px, reason = pos["tp1"], "TP1"

            if exit_px is not None:
                fill_px = exit_px * (1 - d * slip)  # adverse slip on exit
                gross = d * (fill_px - pos["entry"]) * cs * pos["qty"]
                fee = _fee(pos["qty"], fill_px, costs)
                equity += gross - fee
                fills.append(Fill(reason + ("_LONG" if d > 0 else "_SHORT"),
                                  "SELL" if d > 0 else "BUY", pos["qty"], fill_px, gross, fee))
                pos = None
                cooldown = params.cooldown_bars

        # 3) look for a new entry (only when flat, warmed up, off cooldown)
        if pos is None and pending is None and i >= warmup and i < n - 1:
            if cooldown > 0:
                cooldown -= 1
            else:
                sig = strategy(candles[:i + 1])
                if sig:
                    pending = sig

        equity_curve.append(equity)
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)

    return _report(fills, equity, max_dd, candles)


def _report(fills: List[Fill], equity: float, max_dd: float,
            candles: List[Dict[str, float]]) -> Dict[str, Any]:
    exits = [f for f in fills if f.gross != 0.0 or "STOP" in f.reason or "TP" in f.reason]
    exits = [f for f in fills if not f.reason.startswith("ENTRY_")]
    wins = [f for f in exits if f.gross > 0]
    losses = [f for f in exits if f.gross <= 0]
    gross = sum(f.gross for f in exits)
    fees = sum(f.fees for f in fills)                 # ALL fills, entries included
    net = gross - fees
    by = {}
    for f in exits:
        b = by.setdefault(f.reason, {"n": 0, "gross": 0.0, "fees": 0.0})
        b["n"] += 1
        b["gross"] += f.gross
        b["fees"] += f.fees
    # entry fees folded per reason for completeness
    for f in fills:
        if f.reason.startswith("ENTRY_"):
            b = by.setdefault(f.reason, {"n": 0, "gross": 0.0, "fees": 0.0})
            b["n"] += 1
            b["fees"] += f.fees
    return {
        "bars": len(candles),
        "round_trips": len(exits),
        "win_rate": (len(wins) / len(exits) * 100.0) if exits else 0.0,
        "gross": gross,
        "fees": fees,
        "net": net,
        "fee_to_gross_pct": (fees / gross * 100.0) if gross > 0 else float("inf"),
        "avg_win": (sum(f.gross for f in wins) / len(wins)) if wins else 0.0,
        "avg_loss": (sum(f.gross for f in losses) / len(losses)) if losses else 0.0,
        "max_drawdown": max_dd,
        "by_reason": by,
    }


def print_report(name: str, rep: Dict[str, Any]) -> None:
    print(f"\n===== {name} =====")
    print(f"bars={rep['bars']}  round_trips={rep['round_trips']}  win_rate={rep['win_rate']:.1f}%")
    fg = rep["fee_to_gross_pct"]
    fg_s = "inf (gross<=0)" if fg == float("inf") else f"{fg:.0f}%"
    print(f"gross=${rep['gross']:.2f}  fees=${rep['fees']:.2f}  NET=${rep['net']:.2f}  fees/gross={fg_s}")
    print(f"avg_win=${rep['avg_win']:.2f}  avg_loss=${rep['avg_loss']:.2f}  max_dd=${rep['max_drawdown']:.2f}")
    print("  reason                     count     gross      fees")
    for k, b in sorted(rep["by_reason"].items(), key=lambda kv: -kv[1]["n"]):
        print(f"  {k:24s} {b['n']:5d}  {b['gross']:9.2f} {b['fees']:9.2f}")


STRATEGIES = {
    "larry": lambda a: larry_strategy(min_score=a.min_score),
    "trend": lambda a: trend_breakout_strategy(lookback=a.lookback),
}


def main() -> None:
    ap = argparse.ArgumentParser(description="Larry backtest harness")
    ap.add_argument("--candles", help="CSV/JSON candle file (ascending time)")
    ap.add_argument("--demo", action="store_true", help="run on synthetic candles")
    ap.add_argument("--strategy", choices=list(STRATEGIES), default="larry")
    ap.add_argument("--compare", choices=list(STRATEGIES), help="also run this strategy")
    ap.add_argument("--min-score", type=int, default=3, dest="min_score",
                    help="Larry entry score threshold (3=probe, 4=full)")
    ap.add_argument("--lookback", type=int, default=20, help="trend breakout lookback bars")
    ap.add_argument("--contracts", type=int, default=4)
    ap.add_argument("--tp1-r", type=float, default=None, dest="tp1_r")
    args = ap.parse_args()

    if args.demo or not args.candles:
        print("[demo] synthetic regime-switching candles (smoke test only; not a market)")
        candles = synthetic_candles()
    else:
        candles = load_candles(args.candles)
        print(f"[data] loaded {len(candles)} candles from {args.candles}")

    costs = load_costs()
    params = Params(contracts=args.contracts, tp1_r=args.tp1_r)
    print(f"[costs] fee_bps={costs['fee_bps']} fee_per_contract=${costs['fee_per_contract']} "
          f"slippage_bps={costs['slippage_bps']}  contract={ENGINE.CONTRACT_SIZE_BTC} BTC")
    print(f"[exits] atr_mult={ENGINE.ATR_MULTIPLIER} tp1_r={params.tp1_r or ENGINE.LEG_TP1_R_MULTIPLE} "
          f"tsl_act={ENGINE.TSL_ACTIVATION_PCT} tsl_trail={ENGINE.TSL_TRAIL_PCT}")

    names = [args.strategy] + ([args.compare] if args.compare else [])
    for nm in names:
        strat = STRATEGIES[nm](args)
        label = nm + (f"(min_score={args.min_score})" if nm == "larry" else f"(lookback={args.lookback})")
        rep = backtest(candles, strat, params, costs)
        print_report(label, rep)


if __name__ == "__main__":
    main()
