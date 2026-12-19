"""Performance-first layout for the paper dashboard.

``install(d)`` is called by ``paper_dashboard.install_dashboard`` after the paper
adapters are in place. It adds:

* ``GET /api/performance?period=current|previous``: trades, R multiples,
  holding time, the gross/fees/funding/net waterfall, marked-to-market equity
  and drawdown, release markers and the backtest expectation, all from one
  paper account (the current run, or the archived Sept. 26 run).
* Four panels at the top of the page (Performance, Trade quality, Equity and
  drawdown, Trades) and a layout pass that removes the panels they replace and
  moves engine internals into Advanced Diagnostics. The layout pass matches
  panels by title, so panels it does not know stay where they are.
* Macro card values taken from the engine's own regime calculation, so the
  card shows the SMA periods the engine trades on.
"""
from __future__ import annotations

import csv
import io
import json
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import dashboard_performance as perf

ARCHIVE_PREFIX = "archive/paper-10k-20260926-final/"
EXPECTATIONS_PATH = Path(__file__).with_name("dashboard_expectations.json")

# Releases before deployment_history.json existed, from LARRY_PAPER/DEPLOYMENT_RECORD.md.
STATIC_RELEASES: Tuple[Dict[str, str], ...] = (
    {"release": "paper-20261018", "deployed_at": "2026-10-18T13:59:29+00:00", "note": "Signal pipeline fixes"},
    {"release": "paper-20261106-r2", "deployed_at": "2026-11-07T00:20:57+00:00", "note": "Continuity and cost repair"},
    {"release": "paper-20261107", "deployed_at": "2026-11-07T23:06:41+00:00", "note": "Recovery-entry experiment"},
    {"release": "paper-20261106-r2 (rollback)", "deployed_at": "2026-11-15T07:49:56+00:00", "note": "Recovery-entry rollback"},
    {"release": "paper-20261115-shadow", "deployed_at": "2026-11-15T08:01:40+00:00", "note": "Bearish continuation shadow"},
    {"release": "paper-20261121-continuation", "deployed_at": "2026-11-21T09:24:55+00:00", "note": "Continuation reporting"},
    {"release": "paper-20261121-retest", "deployed_at": "2026-11-21T12:17:18+00:00", "note": "Failed-bounce trial"},
    {"release": "paper-20261121-plans", "deployed_at": "2026-11-21T19:36:31+00:00", "note": "Market plans"},
)

REMOVED_PANELS = ["Mission Control", "Performance vs BTC", "Larry Equity Curve"]
ADVANCED_PANELS = ["Larry Trade P&L Tape", "BTC Perp Strategy Transparency", "Entry Lifecycle",
                   "BTC Trigger Map", "Attribution / Risk Intelligence", "Perp Focus"]
PRIMARY_ORDER = ["Position Risk Card", "Larry Decision Pipeline", "Position Authority",
                 "Why Larry Is Not Trading", "*", "Trade Map", "Macro Regime", "Operator Kill Switch"]


def load_expectations() -> Dict[str, Any]:
    try:
        return json.loads(EXPECTATIONS_PATH.read_text())
    except (OSError, ValueError):
        return {}


def ledger_reasons(text: str) -> Dict[str, str]:
    """client_order_id -> the most specific reason the ledger records."""
    out: Dict[str, str] = {}
    if not text or not text.strip():
        return out
    rows = list(csv.reader(io.StringIO(text)))
    header = rows[0] if rows and rows[0] and rows[0][0].lower() == "timestamp" else None
    names = header or ["timestamp", "reason", "signal_class", "action", "contracts", "before_signed",
                       "target_signed", "after_signed", "mark_at_send", "fill_price", "slippage_bps",
                       "gross_realized_pnl_usd", "fees_usd", "net_realized_pnl_usd", "ok", "client_order_id",
                       "trade_intent", "execution_reason", "signal_reason"]
    for vals in rows[1 if header else 0:]:
        rec = {names[i]: vals[i] for i in range(min(len(names), len(vals)))}
        cid = rec.get("client_order_id")
        if cid:
            out[cid] = rec.get("execution_reason") or rec.get("signal_reason") or rec.get("reason") or ""
    return out


def releases_from(history: Any) -> List[Dict[str, Any]]:
    merged: Dict[str, Dict[str, Any]] = {}
    for rel in STATIC_RELEASES:
        merged[rel["deployed_at"]] = dict(rel)
    for rec in history if isinstance(history, list) else []:
        if isinstance(rec, dict) and rec.get("deployed_at"):
            merged[str(rec["deployed_at"])] = {
                "release": rec.get("release"), "deployed_at": str(rec["deployed_at"]),
                "config_version": rec.get("config_version"),
                "note": "Account reset" if rec.get("performance_reset") else None,
            }
    return sorted(merged.values(), key=lambda r: perf._ts(r["deployed_at"]) or 0)


def analyze_objects(objects: Dict[str, str], candles, expectations: Dict[str, Any],
                    now_ts: Optional[float] = None) -> Dict[str, Any]:
    def obj(name, default):
        raw = objects.get(name)
        if not raw:
            return default
        try:
            return json.loads(raw)
        except ValueError:
            return default

    account = obj("paper_account.json", {})
    if not account:
        return {"ok": False, "error": "Paper account not found in snapshot"}
    engine = obj("perp_engine_state.json", {})
    cfg = obj("strategy_config.json", {})
    plan = engine.get("market_plan") or {}
    params = plan.get("parameters") or {}
    version = plan.get("version") or params.get("version")
    risk = perf._f(params.get("risk_per_position_usd")) or None
    result = perf.analyze(
        account,
        reasons=ledger_reasons(objects.get("perp_trades_ledger_v47.csv", "")),
        releases=releases_from(obj("deployment_history.json", [])),
        candles=candles,
        risk_usd=risk,
        contract_size=perf._f(cfg.get("CONTRACT_SIZE_BTC"), 0.01) or 0.01,
        now_ts=now_ts,
        expected=expectations.get(version) if version else None,
    )
    result.update(policy_version=version, release=engine.get("paper_release"),
                  config_version=cfg.get("CONFIG_VERSION"))
    return result


def install(d) -> None:
    from flask import jsonify, request

    # install_dashboard can run more than once (module import, then tests or a
    # custom snapshot loader). Everything below reads d.* at call time, so the
    # first install keeps working with whichever adapters were installed last.
    if getattr(d, "_clarity_installed", False):
        return
    d._clarity_installed = True

    lock = threading.Lock()
    cache: Dict[str, Any] = {}
    expectations = load_expectations()

    def candles() -> List[Tuple[float, float]]:
        with lock:
            hit = cache.get("candles")
            if hit and time.time() - hit[0] < 300:
                return hit[1]
        points: Dict[float, float] = {}
        for granularity in ("ONE_DAY", "ONE_HOUR"):  # hourly overwrites daily where both exist
            try:
                df = d.candles_df("BTC-USD", granularity, 300)
            except Exception:
                df = None
            if df is None or df.empty:
                continue
            step = 86400 if granularity == "ONE_DAY" else 3600
            for _, row in df.iterrows():
                start = perf._f(row.get("start"))
                close = perf._f(row.get("close"))
                if start and close:
                    points[start + step] = close  # the close is known at the end of the candle
        out = sorted(points.items())
        with lock:
            cache["candles"] = (time.time(), out)
        return out

    def archived_objects() -> Dict[str, str]:
        with lock:
            hit = cache.get("archive")
            if hit and (hit[1] or time.time() - hit[0] < 300):
                return hit[1]
        objects: Dict[str, str] = {}
        try:
            from paper_runtime import CloudMirror
            bucket = d.BUCKET_PREFIX.removeprefix("gs://").rstrip("/")
            value, _ = CloudMirror(bucket).read(ARCHIVE_PREFIX + "paper_snapshot.json")
            objects = (value or {}).get("objects") or {}
        except Exception as exc:
            d.app.logger.warning("Archived paper snapshot unavailable: %s", type(exc).__name__)
        with lock:
            cache["archive"] = (time.time(), objects)
        return objects

    def current_objects() -> Dict[str, str]:
        names = ["paper_account.json", "perp_engine_state.json", "strategy_config.json",
                 "deployment_history.json", "perp_trades_ledger_v47.csv"]
        return {n: d.read_text_gcs(n) for n in names if d.gcs_exists(n)}

    def api_performance():
        period = request.args.get("period", "current")
        try:
            objects = archived_objects() if period == "previous" else current_objects()
            if not objects:
                return jsonify({"ok": False, "period": period, "error": "That run's snapshot is not available"}), 404
            result = analyze_objects(objects, candles(), expectations)
            result["period"] = period
            return jsonify(result), 200 if result.get("ok") else 404
        except Exception as exc:
            d.app.logger.exception("api_performance failed")
            return jsonify({"ok": False, "period": period, "error": str(exc)}), 500

    d.app.add_url_rule("/api/performance", "api_performance", api_performance)

    original_macro = d.macro_snapshot

    def macro_snapshot(df):
        out = original_macro(df)
        try:
            eng = (d.read_json(d.GCS_PERP_STATE, {}) or {}).get("macro_regime") or {}
        except Exception:
            eng = {}
        price, fast, slow = (perf._f(eng.get(k)) for k in ("price", "fast_sma", "slow_sma"))
        if not (price and fast and slow):
            return out
        state = str(eng.get("state") or "").upper()
        regime = {"BULLISH": "BULL", "BEARISH": "BEAR"}.get(state, "MIXED")
        failed = [label for ok, label in ((price > fast, "Price ≤ Fast SMA"), (price > slow, "Price ≤ Slow SMA"),
                                          (fast > slow, "Fast SMA ≤ Slow SMA")) if not ok]
        out.update(
            regime=regime, gate_open=bool(eng.get("gate_open")),
            gate_text="OPEN" if eng.get("gate_open") else "BLOCKED",
            blocked_reason=None if regime == "BULL" else (eng.get("reason") or ", ".join(failed)),
            price=price, sma_fast=fast, sma_slow=slow,
            above_fast=price > fast, above_slow=price > slow, fast_above_slow=fast > slow,
            price_vs_fast_pct=(price / fast - 1) * 100, price_vs_slow_pct=(price / slow - 1) * 100,
            fast_vs_slow_pct=(fast / slow - 1) * 100,
            fast_period=eng.get("fast_period"), slow_period=eng.get("slow_period"),
            source="engine macro_regime (hourly SMAs the engine trades on)",
        )
        return out

    d.macro_snapshot = macro_snapshot

    html = d.HTML
    html = html.replace("50h / 200h SMA regime filter", "hourly SMA regime filter · engine values")
    html = html.replace("</style>", CLARITY_CSS + "</style>", 1)
    html = html.replace('<main class="grid">', '<main class="grid">' + CLARITY_HTML, 1)
    layout = json.dumps({"removed": REMOVED_PANELS, "advanced": ADVANCED_PANELS, "primary": PRIMARY_ORDER})
    html = html.replace("</body>", "<script>window.__LARRY_LAYOUT=" + layout + ";</script>"
                        + CLARITY_JS + "</body>", 1)
    d.HTML = html


CLARITY_CSS = r"""
.cl-head{display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap;margin-bottom:12px}
.cl-head h2{margin:0}
.cl-sub{font-size:.74rem;color:var(--sub);margin-top:4px}
.cl-toggle{display:inline-flex;border:1px solid var(--line);border-radius:10px;overflow:hidden}
.cl-toggle button{background:transparent;color:var(--sub);border:0;padding:8px 12px;font-size:.74rem;font-weight:700;cursor:pointer;min-height:36px}
.cl-toggle button.on{background:var(--brand-soft);color:#ffd8a8}
.cl-kpis{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:10px}
.cl-kpi{background:var(--card2);border:1px solid rgba(255,255,255,.05);border-radius:11px;padding:12px}
.cl-kpi .k{font-size:.62rem;color:var(--muted);font-weight:800;text-transform:uppercase;letter-spacing:.07em}
.cl-kpi .v{font-size:1.25rem;font-weight:800;margin-top:4px;font-variant-numeric:tabular-nums}
.cl-kpi .n{font-size:.68rem;color:var(--sub);margin-top:3px;line-height:1.3}
.cl-wf{margin-top:14px;display:grid;gap:6px}
.cl-wf-row{display:grid;grid-template-columns:150px 1fr 110px;gap:10px;align-items:center;font-size:.78rem}
.cl-wf-row .lab{color:var(--sub)}
.cl-wf-row.total .lab,.cl-wf-row.total .amt{color:var(--text);font-weight:800}
.cl-wf-track{position:relative;height:16px;background:rgba(148,163,184,.08);border-radius:4px}
.cl-wf-bar{position:absolute;top:2px;height:12px;border-radius:4px;min-width:2px}
.cl-wf-bar.pos{background:var(--green)}.cl-wf-bar.neg{background:var(--red)}.cl-wf-bar.tot{background:var(--blue)}
.cl-wf-zero{position:absolute;top:-2px;bottom:-2px;width:1px;background:var(--sub)}
.cl-wf-row .amt{text-align:right;font-variant-numeric:tabular-nums}
.cl-callout{margin-top:12px;padding:10px 12px;border-radius:10px;border:1px solid rgba(240,196,64,.35);background:rgba(240,196,64,.07);font-size:.76rem;line-height:1.4}
.cl-callout.ok{border-color:rgba(45,212,126,.35);background:rgba(45,212,126,.07)}
.cl-two{display:grid;grid-template-columns:minmax(0,1.25fr) minmax(0,1fr);gap:14px}
.cl-table{width:100%;border-collapse:collapse;font-size:.76rem;font-variant-numeric:tabular-nums}
.cl-table th{color:var(--muted);text-align:right;font-weight:700;padding:6px 8px;border-bottom:1px solid var(--line);font-size:.66rem;text-transform:uppercase;letter-spacing:.05em}
.cl-table td{padding:7px 8px;border-bottom:1px solid rgba(255,255,255,.04);text-align:right}
.cl-table th:first-child,.cl-table td:first-child{text-align:left}
.cl-table td.l,.cl-table th.l{text-align:left}
.cl-table tr.open td{background:rgba(77,163,255,.06)}
.cl-hist{display:flex;align-items:flex-end;gap:2px;height:120px;padding-top:8px;border-bottom:1px solid var(--line)}
.cl-hist .b{flex:1;display:flex;flex-direction:column;justify-content:flex-end;align-items:center;height:100%;position:relative}
.cl-hist .b i{display:block;width:70%;border-radius:4px 4px 0 0;min-height:0}
.cl-hist .b i.neg{background:var(--red)}.cl-hist .b i.pos{background:var(--green)}
.cl-hist .b span{font-size:.66rem;color:var(--sub);margin-bottom:3px}
.cl-hist-l{display:flex;gap:2px;margin-top:4px}.cl-hist-l span{flex:1;text-align:center;font-size:.58rem;color:var(--muted)}
.cl-chart{position:relative;height:260px;margin-top:10px}
.cl-chart canvas{width:100%;height:100%;display:block}
.cl-tip{position:absolute;pointer-events:none;background:#0b0e14;border:1px solid var(--line);border-radius:8px;padding:6px 8px;font-size:.72rem;display:none;white-space:nowrap;z-index:2}
.cl-small{font-size:.68rem;color:var(--sub);line-height:1.4;margin-top:8px}
.cl-good{color:var(--green)}.cl-bad{color:var(--red)}.cl-muted{color:var(--muted)}
.cl-dir{font-weight:800}

/* ---- HUD theme: deep navy, cyan glass, gold accents ---- */
:root{--bg:#02060c;--card:#06101b;--card2:#0a1828;--panel:#050d17;--line:rgba(0,229,255,.16);--border:rgba(0,229,255,.16);--text:#e6f7ff;--sub:#8fb3c9;--muted:#5d7b91;--brand:#ffb627;--brand-soft:rgba(255,182,39,.12);--blue:#00e5ff;--green:#34e39a;--red:#ff5468;--orange:#ffb627;--cyan:#00e5ff}
body{background:radial-gradient(1100px 600px at 80% -10%,rgba(0,229,255,.10),transparent 60%),radial-gradient(900px 600px at -10% 10%,rgba(255,182,39,.06),transparent 55%),linear-gradient(rgba(0,229,255,.035) 1px,transparent 1px) 0 0/100% 32px,linear-gradient(90deg,rgba(0,229,255,.035) 1px,transparent 1px) 0 0/32px 100%,var(--bg)!important}
.hero{background:linear-gradient(160deg,rgba(0,229,255,.08),rgba(6,16,27,.95) 45%,rgba(2,6,12,.98))!important;border:1px solid rgba(0,229,255,.32)!important;box-shadow:0 0 0 1px rgba(0,229,255,.05) inset,0 0 40px rgba(0,229,255,.10)}
.hero::before{background:linear-gradient(90deg,transparent,var(--cyan) 25%,var(--brand) 50%,var(--cyan) 75%,transparent)!important}
.hero::after{width:260px!important;height:260px!important;top:-90px!important;right:-60px!important;border-radius:50%;background:radial-gradient(circle,rgba(0,229,255,.28) 0 8%,transparent 9% 22%,rgba(0,229,255,.18) 23% 24%,transparent 25% 38%,rgba(255,182,39,.16) 39% 40%,transparent 41%)!important}
.brand{letter-spacing:.14em!important;text-transform:uppercase;font-size:1.05rem!important;color:#bff6ff;text-shadow:0 0 14px rgba(0,229,255,.45)}
.price{color:#fff3d6!important;text-shadow:0 0 22px rgba(255,182,39,.45)!important}
.card{position:relative;background:linear-gradient(180deg,rgba(0,229,255,.045),rgba(6,16,27,.92) 38%)!important;border:1px solid var(--line)!important;box-shadow:0 0 0 1px rgba(0,229,255,.03) inset,0 12px 34px rgba(0,0,0,.5)!important;backdrop-filter:blur(2px)}
.card::before,.card::after{content:"";position:absolute;width:14px;height:14px;pointer-events:none;border-color:rgba(0,229,255,.75);border-style:solid}
.card::before{top:-1px;left:-1px;border-width:2px 0 0 2px;border-top-left-radius:14px}
.card::after{bottom:-1px;right:-1px;border-width:0 2px 2px 0;border-bottom-right-radius:14px}
.card h2,h2{color:#9fefff!important;text-transform:uppercase;letter-spacing:.12em!important;font-size:.8rem!important}
.method-badge{background:rgba(255,182,39,.10)!important;color:#ffcf6e!important;border:1px solid rgba(255,182,39,.28)}
.metric,.cl-kpi,.v12-card,.intel-card{background:linear-gradient(180deg,rgba(0,229,255,.05),rgba(10,24,40,.9))!important;border:1px solid rgba(0,229,255,.12)!important}
.cl-kpi .v,.metric .val{text-shadow:0 0 12px rgba(0,229,255,.18)}
.cl-good{color:var(--green);text-shadow:0 0 10px rgba(52,227,154,.35)}.cl-bad{color:var(--red);text-shadow:0 0 10px rgba(255,84,104,.35)}
.cl-wf-bar.tot{background:var(--cyan);box-shadow:0 0 12px rgba(0,229,255,.6)}
.cl-wf-bar.pos{box-shadow:0 0 10px rgba(52,227,154,.45)}.cl-wf-bar.neg{box-shadow:0 0 10px rgba(255,84,104,.4)}
.cl-wf-track{background:rgba(0,229,255,.06)!important}
.cl-toggle{border-color:rgba(0,229,255,.3)}.cl-toggle button.on{background:rgba(0,229,255,.14);color:#c9faff;box-shadow:0 0 14px rgba(0,229,255,.25) inset}
.cl-callout{border-color:rgba(255,182,39,.45);background:rgba(255,182,39,.07)}
.pill{border-color:rgba(0,229,255,.22)!important;background:rgba(0,229,255,.05)!important}
.advanced-diagnostics>summary{border-color:rgba(0,229,255,.25)!important}
.table th,.cl-table th{color:#6fd3e6!important}
@media(max-width:900px){.cl-kpis{grid-template-columns:repeat(2,minmax(0,1fr))}.cl-two{grid-template-columns:1fr}.cl-wf-row{grid-template-columns:110px 1fr 90px}}
"""

CLARITY_HTML = r"""
<section class="card span12" data-clarity="performance"><div class="cl-head"><div><h2>Performance <span class="method-badge">one paper account · net of fees and funding</span></h2><div class="cl-sub" id="clPeriodNote">Loading…</div></div><div class="cl-toggle" role="group" aria-label="Period"><button type="button" class="on" data-period="current">This run</button><button type="button" data-period="previous">Previous run</button></div></div>
<div class="cl-kpis"><div class="cl-kpi"><div class="k">Equity</div><div class="v" id="clEquity">—</div><div class="n" id="clEquityNote">—</div></div><div class="cl-kpi"><div class="k">Net P&amp;L</div><div class="v" id="clNet">—</div><div class="n" id="clNetNote">—</div></div><div class="cl-kpi"><div class="k">vs BTC buy &amp; hold</div><div class="v" id="clBench">—</div><div class="n" id="clBenchNote">—</div></div><div class="cl-kpi"><div class="k">Max drawdown</div><div class="v" id="clDD">—</div><div class="n" id="clDDNote">Marked to market, includes open P&amp;L</div></div><div class="cl-kpi"><div class="k">Trades</div><div class="v" id="clTrades">—</div><div class="n" id="clTradesNote">—</div></div></div>
<div class="cl-wf" id="clWaterfall" aria-label="Where the P&amp;L came from"></div>
<div class="cl-callout" id="clCostCallout" style="display:none"></div></section>

<section class="card span12" data-clarity="quality"><h2>Trade quality <span class="method-badge">whole trades · R = planned risk per trade</span></h2><div class="cl-two"><div><table class="cl-table"><thead><tr><th>Measure</th><th>This run</th><th>Backtest</th></tr></thead><tbody id="clQualityBody"><tr><td colspan="3" class="l cl-muted">Loading…</td></tr></tbody></table><div class="cl-small" id="clQualityNote"></div></div><div><div class="cl-sub" style="margin-top:0">Closed trades by result in R</div><div class="cl-hist" id="clHist"></div><div class="cl-hist-l" id="clHistLabels"></div><div class="cl-small" id="clHistNote"></div></div></div></section>

<section class="card span12" data-clarity="equity"><h2>Equity and drawdown <span class="method-badge">marked to market · release markers</span></h2><div class="cl-kpis"><div class="cl-kpi"><div class="k">Peak equity</div><div class="v" id="clPeak">—</div></div><div class="cl-kpi"><div class="k">Current drawdown</div><div class="v" id="clCurDD">—</div></div><div class="cl-kpi"><div class="k">Sharpe (annualized)</div><div class="v" id="clSharpe">—</div><div class="n" id="clSharpeNote">—</div></div><div class="cl-kpi"><div class="k">Time in market</div><div class="v" id="clExposure">—</div><div class="n" id="clExposureNote">—</div></div><div class="cl-kpi"><div class="k">Releases this run</div><div class="v" id="clReleaseCount">—</div><div class="n" id="clReleaseNote">—</div></div></div>
<div class="cl-chart"><canvas id="clEquityCanvas" role="img" aria-label="Equity over time"></canvas><div class="cl-tip" id="clEquityTip"></div></div>
<div class="table-wrap" id="clReleaseWrap" style="margin-top:12px"></div></section>

<section class="card span12" data-clarity="trades"><h2>Trades <span class="method-badge">entry to flat · fees and funding charged to each trade</span></h2><div class="table-wrap"><table class="cl-table"><thead><tr><th>Opened (ET)</th><th>Side</th><th>Held</th><th>Max size</th><th>Adds</th><th>Gross</th><th>Fees</th><th>Funding</th><th>Net</th><th>R</th><th class="l">Exit</th></tr></thead><tbody id="clTradesBody"><tr><td colspan="11" class="l cl-muted">Loading…</td></tr></tbody></table></div><div class="cl-small">Each fill is still listed under Advanced Diagnostics, Fill ledger.</div></section>
"""

CLARITY_JS = r"""
<script>
(function(){
  const L=window.__LARRY_LAYOUT||{removed:[],advanced:[],primary:[]};
  const el=id=>document.getElementById(id);
  const put=(id,v)=>{const e=el(id); if(e) e.textContent=v;};
  const tone=(id,v)=>{const e=el(id); if(e){e.classList.remove('cl-good','cl-bad','cl-muted'); e.classList.add(v>0?'cl-good':v<0?'cl-bad':'cl-muted');}};
  const n=v=>v===null||v===undefined||!isFinite(v);
  const money=(v,d=2)=>n(v)?'—':(v<0?'-$':'$')+Math.abs(v).toLocaleString('en-US',{minimumFractionDigits:d,maximumFractionDigits:d});
  const smoney=v=>n(v)?'—':(v>0?'+':'')+money(v);
  const pct=(v,d=1)=>n(v)?'—':(v>0?'+':'')+v.toFixed(d)+'%';
  const r=v=>n(v)?'—':(v>0?'+':'')+v.toFixed(2)+'R';
  const hrs=v=>n(v)?'—':(v<48?v.toFixed(1)+' h':(v/24).toFixed(1)+' d');
  const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const et=iso=>{if(!iso) return '—'; const t=new Date(iso); return t.toLocaleString('en-US',{timeZone:'America/New_York',month:'short',day:'numeric',hour:'numeric',minute:'2-digit'});};

  // ---- layout: performance first, engine internals in Advanced ----
  function title(s){const h=s.querySelector('h2,h3'); return h?h.textContent.trim():'';}
  function matches(t,key){return t.toLowerCase().indexOf(key.toLowerCase())>=0;}
  function layout(){
    const main=document.querySelector('main.grid'); if(!main) return;
    const adv=main.querySelector('details.advanced-diagnostics');
    const advGrid=adv&&adv.querySelector('.advanced-grid');
    const top=Array.from(main.children).filter(x=>x.tagName==='SECTION'&&!x.dataset.clarity);
    const keep=[], toAdv=[];
    top.forEach(s=>{
      const t=title(s);
      if(L.removed.some(k=>matches(t,k))){ s.remove(); return; }
      if(advGrid && L.advanced.some(k=>matches(t,k))){
        if(matches(t,'Trade P&L Tape')){
          s.querySelectorAll(':scope > .metric-row, :scope > .pnl-visual').forEach(x=>x.remove());
          const h=s.querySelector('h2'); if(h) h.innerHTML='Fill ledger <span class="method-badge">every simulated fill · ledger order</span>';
        }
        if(matches(t,'Attribution')){
          ['intelLarryPnl','intelDrawdown','intelFundingCost'].forEach(id=>{const c=el(id); if(c&&c.closest('.intel-card')) c.closest('.intel-card').remove();});
        }
        toAdv.push(s);
        return;
      }
      keep.push(s);
    });
    const ai=s=>L.advanced.findIndex(k=>matches(title(s),k));
    const ref=advGrid?advGrid.firstChild:null;
    toAdv.sort((a,b)=>ai(a)-ai(b)).forEach(s=>advGrid.insertBefore(s, ref));
    const rank=s=>{const t=title(s); const i=L.primary.findIndex(k=>k!=='*'&&matches(t,k)); return i>=0?i:L.primary.indexOf('*');};
    keep.map((s,i)=>({s,i,k:rank(s)})).sort((a,b)=>a.k-b.k||a.i-b.i).forEach(({s})=>{
      if(adv) main.insertBefore(s, adv); else main.appendChild(s);
    });
  }

  // Open position legs are moved out of Advanced by the base page while a
  // position is open; keep them next to the position risk card.
  function placeLegs(){
    const grid=el('positionLegGrid'), main=document.querySelector('main.grid'); if(!grid||!main) return;
    const legs=grid.closest('section'); if(!legs||legs.parentElement!==main) return;
    const risk=Array.from(main.children).find(x=>x.tagName==='SECTION'&&matches(title(x),'Position Risk Card'));
    if(risk&&risk.nextElementSibling!==legs) main.insertBefore(legs, risk.nextElementSibling);
  }

  // ---- panels ----
  let period='current', last=null;
  function waterfall(w){
    const rows=[['Gross trading P&L',w.gross_realized_usd],['Fees',-w.fees_usd],['Funding',w.funding_usd],['Open position',w.open_pnl_usd]];
    let run=0; const steps=rows.map(([lab,v])=>{const a=run; run+=v; return {lab,v,a,b:run};});
    const lo=Math.min(0,...steps.map(s=>Math.min(s.a,s.b))), hi=Math.max(0,...steps.map(s=>Math.max(s.a,s.b)));
    const span=(hi-lo)||1, x=v=>(v-lo)/span*100;
    const bar=(a,b,c)=>`<div class="cl-wf-bar ${c}" style="left:${Math.min(x(a),x(b))}%;width:${Math.abs(x(b)-x(a))}%"></div>`;
    const zero=`<div class="cl-wf-zero" style="left:${x(0)}%"></div>`;
    let h=steps.map(s=>`<div class="cl-wf-row"><div class="lab">${s.lab}</div><div class="cl-wf-track" title="${esc(s.lab)}: ${smoney(s.v)}">${zero}${bar(s.a,s.b,s.v>=0?'pos':'neg')}</div><div class="amt ${s.v>0?'cl-good':s.v<0?'cl-bad':'cl-muted'}">${smoney(s.v)}</div></div>`).join('');
    h+=`<div class="cl-wf-row total"><div class="lab">Net P&amp;L</div><div class="cl-wf-track" title="Net: ${smoney(w.net_usd)}">${zero}${bar(0,w.net_usd,'tot')}</div><div class="amt">${smoney(w.net_usd)}</div></div>`;
    el('clWaterfall').innerHTML=h;
  }
  function costCallout(d){
    const w=d.waterfall, ts=d.trade_stats, c=el('clCostCallout');
    let msg='', ok=false;
    if(!w.fees_usd && !ts.closed_trades){ c.style.display='none'; return; }
    if(w.gross_realized_usd<=0) msg=`Trading has not made money before costs yet (gross ${smoney(w.gross_realized_usd)}). Fees of ${money(w.fees_usd)} add to the loss.`;
    else if(w.fees_pct_of_gross>=100) msg=`Fees (${money(w.fees_usd)}) are larger than gross trading profit (${money(w.gross_realized_usd)}). The strategy is working for the exchange, not for you.`;
    else { msg=`Fees take ${w.fees_pct_of_gross.toFixed(0)}% of gross trading profit.`; ok=w.fees_pct_of_gross<40; }
    if(!n(ts.gross_per_trade_r)&&!n(ts.cost_per_trade_r)) msg+=` Per trade: gross ${r(ts.gross_per_trade_r)} against costs of ${ts.cost_per_trade_r.toFixed(2)}R.`;
    c.className='cl-callout'+(ok?' ok':''); c.textContent=msg; c.style.display='block';
  }
  function quality(d){
    const s=d.trade_stats, e=d.expected||{};
    const months=d.days_running/30.44;
    const rows=[
      ['Closed trades', String(s.closed_trades)+(s.open_trades?` (+${s.open_trades} open)`:''), e.trades!=null?`${e.trades} over ${esc(e.period||'')}`:'—'],
      ['Trades per month', months>=0.5?(s.closed_trades/months).toFixed(1):'—', n(e.trades_per_month)?'—':e.trades_per_month.toFixed(1)],
      ['Win rate', n(s.win_rate_pct)?'—':s.win_rate_pct.toFixed(0)+'%', n(e.win_rate_pct)?'—':e.win_rate_pct.toFixed(0)+'%'],
      ['Break-even win rate', n(s.breakeven_win_rate_pct)?'—':s.breakeven_win_rate_pct.toFixed(0)+'%', (!n(e.avg_win_r)&&!n(e.avg_loss_r))?(-e.avg_loss_r/(e.avg_win_r-e.avg_loss_r)*100).toFixed(0)+'%':'—'],
      ['Expectancy per trade', s.risk_per_trade_usd?`${r(s.expectancy_r)} (${smoney(s.expectancy_usd)})`:smoney(s.expectancy_usd), r(e.expectancy_r)],
      ['Average winner', s.risk_per_trade_usd?r(s.avg_win_r):smoney(s.avg_win_usd), r(e.avg_win_r)],
      ['Average loser', s.risk_per_trade_usd?r(s.avg_loss_r):smoney(s.avg_loss_usd), r(e.avg_loss_r)],
      ['Profit factor', n(s.profit_factor)?'—':s.profit_factor.toFixed(2), n(e.profit_factor)?'—':e.profit_factor.toFixed(2)],
      ['Median hold, winners', hrs(s.median_hold_win_hours), hrs(e.median_hold_win_hours)],
      ['Median hold, losers', hrs(s.median_hold_loss_hours), hrs(e.median_hold_loss_hours)],
      ['Fills per trade', n(s.avg_fills_per_trade)?'—':s.avg_fills_per_trade.toFixed(1), '—'],
    ];
    el('clQualityBody').innerHTML=rows.map(x=>`<tr><td>${x[0]}</td><td>${x[1]}</td><td class="cl-muted">${x[2]}</td></tr>`).join('');
    let note=s.risk_per_trade_usd?`R = ${money(s.risk_per_trade_usd,0)}, the planned risk per trade. `:'This run had no fixed risk per trade, so results are in dollars. ';
    note+=e.source?`Backtest: ${e.source} `:'No backtest expectation is recorded for this run. ';
    if(s.closed_trades<30) note+=`With ${s.closed_trades} closed trade${s.closed_trades===1?'':'s'}, this run is too small to judge against the backtest; about 30 are needed.`;
    put('clQualityNote', note);
    const hist=s.r_histogram||[];
    if(!hist.length){ el('clHist').innerHTML=''; el('clHistLabels').innerHTML=''; put('clHistNote','No R histogram: this run had no fixed risk per trade.'); return; }
    const mx=Math.max(1,...hist.map(h=>h.count));
    el('clHist').innerHTML=hist.map((h,i)=>`<div class="b" title="${esc(h.label)}: ${h.count} trade${h.count===1?'':'s'}"><span>${h.count||''}</span><i class="${i<3?'neg':'pos'}" style="height:${h.count/mx*100}%"></i></div>`).join('');
    el('clHistLabels').innerHTML=hist.map(h=>`<span>${esc(h.label)}</span>`).join('');
    put('clHistNote', s.closed_trades?`Best ${r(s.best_r)}, worst ${r(s.worst_r)}, median ${r(s.median_r)}.`:'No closed trades yet.');
  }
  function tradesTable(d){
    const rows=d.trades||[];
    el('clTradesBody').innerHTML=rows.length?rows.map(t=>`<tr class="${t.status==='OPEN'?'open':''}"><td>${et(t.opened_at)}${t.status==='OPEN'?' · open':''}</td><td class="cl-dir ${t.side==='LONG'?'cl-good':'cl-bad'}">${t.side}</td><td>${hrs(t.hold_hours)}</td><td>${t.max_contracts}</td><td>${t.adds}</td><td class="${t.gross>0?'cl-good':t.gross<0?'cl-bad':''}">${smoney(t.gross+(t.open_pnl||0))}</td><td>${money(t.fees)}</td><td>${smoney(t.funding)}</td><td class="${t.net>0?'cl-good':t.net<0?'cl-bad':''}"><strong>${smoney(t.net)}</strong></td><td>${r(t.r)}</td><td class="l">${esc(t.exit_reason||(t.status==='OPEN'?'—':''))}</td></tr>`).join(''):'<tr><td colspan="11" class="l cl-muted">No trades in this run yet.</td></tr>';
  }
  function releasesTable(d){
    const rel=d.by_release||[], w=el('clReleaseWrap');
    put('clReleaseCount', String((d.releases||[]).length));
    put('clReleaseNote', (d.releases||[]).length>1?'Each release is a dashed line on the chart':'Settings unchanged since the run started');
    if(rel.length<2){ w.innerHTML=''; return; }
    w.innerHTML=`<table class="cl-table"><thead><tr><th>Release (trades opened under it)</th><th>Live from (ET)</th><th>Trades</th><th>Win rate</th><th>Gross</th><th>Fees</th><th>Net</th></tr></thead><tbody>${rel.map(x=>`<tr><td>${esc(x.release)}</td><td>${et(x.deployed_at)}</td><td>${x.trades}</td><td>${x.closed?Math.round(x.wins/x.closed*100)+'%':'—'}</td><td>${smoney(x.gross)}</td><td>${money(x.fees)}</td><td class="${x.net>0?'cl-good':x.net<0?'cl-bad':''}"><strong>${smoney(x.net)}</strong></td></tr>`).join('')}</tbody></table>`;
  }
  let chart=null;
  function drawEquity(d){
    const cv=el('clEquityCanvas'); if(!cv) return;
    const pts=(d.equity_curve||[]).map(p=>({t:Date.parse(p.t),y:p.equity})).filter(p=>isFinite(p.t)&&isFinite(p.y));
    const box=cv.parentElement.getBoundingClientRect(), dpr=window.devicePixelRatio||1;
    cv.width=Math.max(1,box.width*dpr); cv.height=Math.max(1,box.height*dpr);
    const g=cv.getContext('2d'); g.setTransform(dpr,0,0,dpr,0,0); g.clearRect(0,0,box.width,box.height);
    const W=box.width,H=box.height,pl=64,pr=12,pt=22,pb=24;
    if(pts.length<2){ g.fillStyle='#94a1b6'; g.font='12px system-ui'; g.fillText('The curve fills in as the run goes on.',pl,H/2); chart=null; return; }
    const t0=pts[0].t,t1=pts[pts.length-1].t, base=d.starting_equity;
    let lo=Math.min(base,...pts.map(p=>p.y)), hi=Math.max(base,...pts.map(p=>p.y)); const pad=(hi-lo)*0.08||10; lo-=pad; hi+=pad;
    const X=t=>pl+(t-t0)/((t1-t0)||1)*(W-pl-pr), Y=v=>pt+(hi-v)/(hi-lo)*(H-pt-pb);
    g.strokeStyle='rgba(0,229,255,.08)'; g.lineWidth=1; g.fillStyle='#5f6a7c'; g.font='11px system-ui'; g.textAlign='right';
    for(let i=0;i<=4;i++){ const v=lo+(hi-lo)*i/4, y=Y(v); g.beginPath(); g.moveTo(pl,y); g.lineTo(W-pr,y); g.stroke(); g.fillText(money(v,0),pl-6,y+4); }
    g.textAlign='left';
    // drawdown shading between running peak and equity
    let peak=-Infinity; g.fillStyle='rgba(255,84,104,.14)'; g.beginPath(); const pk=[];
    pts.forEach(p=>{peak=Math.max(peak,p.y); pk.push(peak);});
    pts.forEach((p,i)=>{ const x=X(p.t); if(i===0) g.moveTo(x,Y(pk[i])); else g.lineTo(x,Y(pk[i])); });
    for(let i=pts.length-1;i>=0;i--) g.lineTo(X(pts[i].t),Y(pts[i].y)); g.closePath(); g.fill();
    // starting equity
    g.setLineDash([3,4]); g.strokeStyle='rgba(148,163,184,.5)'; g.beginPath(); g.moveTo(pl,Y(base)); g.lineTo(W-pr,Y(base)); g.stroke();
    // release markers
    g.strokeStyle='rgba(255,182,39,.6)'; g.fillStyle='#ffb627'; g.font='10px system-ui';
    (d.releases||[]).forEach((rel,i)=>{ const t=Date.parse(rel.deployed_at); if(!(t>=t0&&t<=t1)) return; const x=X(t); g.beginPath(); g.moveTo(x,pt); g.lineTo(x,H-pb); g.stroke(); g.fillText(String(i+1),x+3,pt-8); });
    g.setLineDash([]);
    g.strokeStyle='#00e5ff'; g.shadowColor='rgba(0,229,255,.7)'; g.shadowBlur=8; g.lineWidth=2; g.beginPath(); pts.forEach((p,i)=>{const x=X(p.t),y=Y(p.y); if(i) g.lineTo(x,y); else g.moveTo(x,y);}); g.stroke(); g.shadowBlur=0;
    g.fillStyle='#5f6a7c'; g.font='11px system-ui'; g.fillText(et(new Date(t0).toISOString()),pl,H-6); g.textAlign='right'; g.fillText(et(new Date(t1).toISOString()),W-pr,H-6); g.textAlign='left';
    chart={pts,X,Y,pk,W,H,pl,pr,rels:(d.releases||[])};
  }
  function bindTip(){
    const cv=el('clEquityCanvas'), tip=el('clEquityTip'); if(!cv) return;
    cv.addEventListener('mousemove',ev=>{
      if(!chart){tip.style.display='none';return;}
      const b=cv.getBoundingClientRect(), mx=ev.clientX-b.left;
      let best=0,bd=Infinity; chart.pts.forEach((p,i)=>{const dd=Math.abs(chart.X(p.t)-mx); if(dd<bd){bd=dd;best=i;}});
      const p=chart.pts[best], dd=chart.pk[best]-p.y;
      const rel=chart.rels.filter(x=>Math.abs(chart.X(Date.parse(x.deployed_at))-mx)<6).map(x=>`<br>Release: ${esc(x.release)}`).join('');
      tip.innerHTML=`${et(new Date(p.t).toISOString())}<br><strong>${money(p.y)}</strong>${dd>0.005?` · ${money(dd)} below peak`:''}${rel}`;
      tip.style.display='block'; tip.style.left=Math.min(chart.W-160,Math.max(0,chart.X(p.t)+10))+'px'; tip.style.top=Math.max(0,chart.Y(p.y)-40)+'px';
    });
    cv.addEventListener('mouseleave',()=>{tip.style.display='none';});
  }
  function render(d){
    last=d;
    const w=d.waterfall, rk=d.risk, b=d.benchmark, s=d.trade_stats, ex=d.exposure_pct||{};
    put('clPeriodNote', `${period==='current'?'This run':'Previous run'} started ${et(d.started_at)} ET with ${money(d.starting_equity,0)} · ${d.days_running.toFixed(1)} days · ${esc(d.release||'')}`);
    put('clEquity', money(d.equity)); put('clEquityNote', `Started at ${money(d.starting_equity,0)}`);
    put('clNet', smoney(w.net_usd)); tone('clNet', w.net_usd); put('clNetNote', `${pct(d.return_pct,2)} return`);
    put('clBench', n(b.difference_pct)?'—':pct(b.difference_pct,2)); tone('clBench', b.difference_pct);
    put('clBenchNote', n(b.btc_return_pct)?'BTC start price unavailable':`BTC ${pct(b.btc_return_pct,2)} vs Larry ${pct(b.larry_return_pct,2)}`);
    put('clDD', n(rk.max_drawdown_pct)?'—':'-'+rk.max_drawdown_pct.toFixed(2)+'%'); tone('clDD', rk.max_drawdown_pct>0?-1:0);
    put('clDDNote', rk.max_drawdown_usd>0?`${money(rk.max_drawdown_usd)} peak to trough, includes open P&L`:'Marked to market, includes open P&L');
    put('clTrades', String(s.closed_trades)); put('clTradesNote', `${s.wins} won · ${s.losses} lost${s.open_trades?' · 1 open':''}`);
    waterfall(w); costCallout(d); quality(d); tradesTable(d); releasesTable(d);
    put('clPeak', money(rk.peak_equity)); put('clCurDD', n(rk.current_drawdown_pct)?'—':(rk.current_drawdown_pct>0.005?'-'+rk.current_drawdown_pct.toFixed(2)+'%':'At peak'));
    put('clSharpe', n(rk.sharpe)?'Not yet':rk.sharpe.toFixed(2));
    put('clSharpeNote', n(rk.sharpe)?`Shown after ${rk.sharpe_min_days} days (have ${rk.days_of_data})`:`From ${rk.days_of_data} daily marks`);
    put('clExposure', n(ex.flat)?'—':(100-ex.flat).toFixed(0)+'%'); put('clExposureNote', n(ex.flat)?'—':`Long ${ex.long.toFixed(0)}% · short ${ex.short.toFixed(0)}% · flat ${ex.flat.toFixed(0)}%`);
    drawEquity(d);
  }
  async function load(){
    try{
      const res=await fetch('/api/performance?period='+period+'&ts='+Date.now(),{cache:'no-store'});
      const d=await res.json();
      if(!d.ok){ put('clPeriodNote', d.error||'Performance unavailable'); return; }
      if(d.period!==period) return;
      render(d);
    }catch(err){ put('clPeriodNote','Performance unavailable: '+err.message); }
    placeLegs();
  }
  layout(); bindTip(); setTimeout(placeLegs,4000);
  document.querySelectorAll('[data-clarity="performance"] .cl-toggle button').forEach(btn=>btn.addEventListener('click',()=>{
    period=btn.dataset.period; document.querySelectorAll('[data-clarity="performance"] .cl-toggle button').forEach(x=>x.classList.toggle('on',x===btn));
    put('clPeriodNote','Loading…'); load();
  }));
  window.addEventListener('resize',()=>{ if(last) drawEquity(last); });
  load(); setInterval(load,60000);
})();
</script>
"""
