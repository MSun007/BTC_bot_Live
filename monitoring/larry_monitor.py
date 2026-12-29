"""Read-only performance report for Larry's paper account.

Runs daily from .github/workflows/larry-monitor.yml with a read-only identity.
By hand (gcloud signed in):
    gcloud storage cp gs://larry-paper-10k-20260926-btc-bot-v1-live/paper_snapshot.json snap.json
    python monitoring/larry_monitor.py snap.json [--json out.json]

Uses the same analyzer as the dashboard (dashboard_performance / dashboard_clarity),
so the numbers match the dashboard's Performance panel. Prints a Markdown report,
then a line "ALERTS: ..." (or "ALERTS: none"). Exit code 2 if any alert fired.
Nothing is written to the bot, the bucket or the dashboard.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Uses the dashboard's own analyzer from the repository root; a copy placed
# next to this file (the old PC setup) also works.
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import dashboard_clarity as clarity  # noqa: E402
import dashboard_performance as perf  # noqa: E402
from paper_health import assess_snapshot  # noqa: E402

EXPECTED_POLICY = "symmetric_trend_plan_v2_alpha"
EXPECTED_RELEASE_PREFIX = "paper-20261219-alpha"
DRAWDOWN_ALERT_USD = 400.0      # 8R at $50 risk; backtest 2024-26 max DD was well under this
EQUITY_FLOOR_USD = 9500.0
COST_ALERT_R = 0.30             # cost per round trip; alpha backtest ran ~0.1R
MAX_TRADES_PER_WEEK = 4         # backtest ~0.75/week; more means churn is back


def candles_since(start_ts: float, now_ts: float):
    """Hourly Coinbase BTC-USD closes (public API, no key), keyed at candle close."""
    out, step, chunk = {}, 3600, 300 * 3600
    t = start_ts - 2 * step
    while t < now_ts:
        end = min(t + chunk, now_ts)
        url = ("https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=3600"
               f"&start={datetime.fromtimestamp(t, timezone.utc).isoformat()}"
               f"&end={datetime.fromtimestamp(end, timezone.utc).isoformat()}")
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "larry-monitor"})
            rows = json.loads(urllib.request.urlopen(req, timeout=20).read())
            for r in rows:  # [time, low, high, open, close, volume]
                out[float(r[0]) + step] = float(r[4])
        except Exception as exc:  # report still works from fills and mark alone
            print(f"(candle fetch failed: {type(exc).__name__})", file=sys.stderr)
            break
        t = end
        time.sleep(0.2)
    return sorted(out.items())


def fmt(v, spec="{:,.2f}", none="n/a"):
    return none if v is None else spec.format(v)


def build(snapshot: dict, state: dict, now_ts: float):
    objects = snapshot.get("objects") or {}
    health = assess_snapshot(snapshot, now=now_ts)
    account = json.loads(objects.get("paper_account.json") or "{}")
    start_ts = perf._ts(account.get("started_at")) or now_ts
    res = clarity.analyze_objects(objects, candles_since(start_ts, now_ts),
                                  clarity.load_expectations(), now_ts=now_ts)
    alerts = []
    if not health.get("healthy"):
        alerts.append(f"Health check failed: {health.get('reason')}")
    if not res.get("ok"):
        alerts.append(f"Analyzer failed: {res.get('error')}")
        return res, health, alerts, "Larry monitor: analyzer failed: " + str(res.get("error"))
    ts, w, risk, pos = res["trade_stats"], res["waterfall"], res["risk"], res["position"]
    exp = res.get("expected") or {}
    if res.get("policy_version") != EXPECTED_POLICY:
        alerts.append(f"Policy changed: {res.get('policy_version')} (expected {EXPECTED_POLICY})")
    if not str(res.get("release") or "").startswith(EXPECTED_RELEASE_PREFIX):
        alerts.append(f"Release changed: {res.get('release')}")
    if (risk.get("current_drawdown_usd") or 0) >= DRAWDOWN_ALERT_USD:
        alerts.append(f"Drawdown ${risk['current_drawdown_usd']:,.0f} from peak (limit ${DRAWDOWN_ALERT_USD:,.0f})")
    if res["equity"] < EQUITY_FLOOR_USD:
        alerts.append(f"Equity ${res['equity']:,.2f} below ${EQUITY_FLOOR_USD:,.0f}")
    if ts["closed_trades"] >= 3 and (ts.get("cost_per_trade_r") or 0) > COST_ALERT_R:
        alerts.append(f"Costs {ts['cost_per_trade_r']:.2f}R per trade (limit {COST_ALERT_R}R)")
    engine = json.loads(objects.get("perp_engine_state.json") or "{}")
    plan = engine.get("market_plan") or {}
    if plan and not plan.get("valid"):
        events = engine.get("market_plan_events") or []
        since = None
        for ev in reversed(events):  # events are logged on change; find when the invalid streak began
            if "data" in str(ev.get("reason", "")).lower():
                since = perf._ts(ev.get("at"))
            else:
                break
        hours = (now_ts - since) / 3600.0 if since else None
        if hours is None or hours >= 2:
            alerts.append("Trade planner blind: '" + str(plan.get("reason")) + "'"
                          + (f" for {hours:.0f}h" if hours else "") + "; Larry cannot enter trades")
    week_ago = now_ts - 7 * 86400
    recent = [t for t in res["trades"] if (perf._ts(t.get("opened_at")) or 0) >= week_ago]
    if len(recent) > MAX_TRADES_PER_WEEK:
        alerts.append(f"{len(recent)} trades opened in 7 days (backtest ~0.75/week)")
    weeks = max(res["days_running"] / 7.0, 1e-9)
    months = res["days_running"] / 30.44
    n_all = ts["closed_trades"] + ts["open_trades"]
    lines = [
        f"# Larry paper report, {datetime.fromtimestamp(now_ts, timezone.utc):%Y-%m-%d %H:%M} UTC",
        f"Release {res.get('release')} · policy {res.get('policy_version')} · day {res['days_running']:.1f} since {res.get('started_at')}",
        f"Health: {'OK' if health.get('healthy') else 'PROBLEM: ' + str(health.get('reason'))} · planner: {'OK' if (json.loads(objects.get('perp_engine_state.json') or '{}').get('market_plan') or {}).get('valid') else 'NOT VALID'}",
        "",
        "## Account",
        f"- Equity ${res['equity']:,.2f} ({fmt(res.get('return_pct'), '{:+.2f}')}%) vs BTC {fmt(res['benchmark'].get('btc_return_pct'), '{:+.2f}')}%",
        f"- Gross ${w['gross_realized_usd']:,.2f} · fees -${w['fees_usd']:,.2f} · funding {w['funding_usd']:+,.2f} · open P&L {w['open_pnl_usd']:+,.2f} · net {w['net_usd']:+,.2f}",
        f"- Max drawdown ${risk['max_drawdown_usd']:,.2f} ({risk['max_drawdown_pct']:.2f}%), now ${fmt(risk.get('current_drawdown_usd'))} below peak",
        f"- Position: {pos['signed_contracts']} contracts" + (f" @ ${pos['average']:,.0f}, mark ${pos['mark']:,.0f}" if pos['signed_contracts'] else " (flat)"),
        "",
        "## Trades (round trips)",
        f"- Closed {ts['closed_trades']}, open {ts['open_trades']} · pace {fmt(n_all / months if months >= 1 else None, '{:.1f}/month', 'too early to tell')} (backtest {exp.get('trades_per_month', 'n/a')})",
        f"- Win rate {fmt(ts.get('win_rate_pct'), '{:.0f}')}% vs break-even {fmt(ts.get('breakeven_win_rate_pct'), '{:.0f}%')} (backtest {exp.get('win_rate_pct', 'n/a')}%)",
        f"- Expectancy {fmt(ts.get('expectancy_r'), '{:+.2f}')}R (${fmt(ts.get('expectancy_usd'))}) vs backtest {exp.get('expectancy_r', 'n/a')}R · avg win {fmt(ts.get('avg_win_r'), '{:.2f}R')}, avg loss {fmt(ts.get('avg_loss_r'), '{:.2f}R')} · PF {fmt(ts.get('profit_factor'))}",
        f"- Cost per trade {fmt(ts.get('cost_per_trade_r'), '{:.2f}')}R · median hold {fmt(ts.get('median_hold_hours'), '{:.0f}')}h (backtest {exp.get('median_hold_hours', 'n/a')}h)",
    ]
    if res["trades"]:
        lines += ["", "| Opened | Side | Status | Hold h | Net $ | R | Exit reason |", "|---|---|---|---|---|---|---|"]
        for t in res["trades"][:10]:
            lines.append(f"| {str(t.get('opened_at'))[:16]} | {t.get('side')} | {t.get('status')} | "
                         f"{fmt(t.get('hold_hours'), '{:.0f}')} | {fmt(t.get('net'), '{:+,.2f}')} | "
                         f"{fmt(t.get('r'), '{:+.2f}')} | {t.get('exit_reason') or ''} |")
    if ts["closed_trades"] < 20:
        lines += ["", f"_Only {ts['closed_trades']} closed trades: too few to judge the edge (need ~20-30)._"]
    report = "\n".join(lines)
    return res, health, alerts, report


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("snapshot")
    ap.add_argument("--json")
    ap.add_argument("--state")
    ap.add_argument("--summary", help="also append the report to this Markdown file (GitHub step summary)")
    a = ap.parse_args()
    snapshot = json.loads(Path(a.snapshot).read_text())
    state = json.loads(Path(a.state).read_text()) if a.state and Path(a.state).exists() else {}
    now_ts = time.time()
    res, health, alerts, report = build(snapshot, state, now_ts)
    print(report)
    alert_line = "ALERTS: " + ("; ".join(alerts) if alerts else "none")
    print("\n" + alert_line)
    if a.summary:
        with open(a.summary, "a", encoding="utf-8") as fh:
            fh.write(report + "\n\n**" + alert_line + "**\n")
    if a.json:
        slim = {k: v for k, v in (res or {}).items() if k != "equity_curve"}
        Path(a.json).write_text(json.dumps({"checked_at": now_ts, "health": health, "alerts": alerts,
                                            "result": slim}, indent=1, default=str))
    sys.exit(2 if alerts else 0)


if __name__ == "__main__":
    main()
