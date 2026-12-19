import json
import os
import pathlib
import re
import tempfile
import unittest
from unittest.mock import patch

import dashboard_performance as perf
from paper_account import PaperAccount, PaperStore

ROOT = pathlib.Path(__file__).resolve().parent
H = 3600.0
T0 = 1_766_000_000.0  # arbitrary UTC epoch


def fill(t, side, qty, price, before, after, gross=0.0, fee=1.0, cid=None):
    return {"trade_time": perf._iso(T0 + t), "side": side, "size": str(qty), "price": str(price),
            "commission": str(fee), "gross": gross, "before_signed": before, "after_signed": after,
            "client_order_id": cid or f"c{t}"}


def account(fills, funding=None, signed=0, average=0.0, mark=100000.0, start=10000.0):
    return {"started_at": perf._iso(T0), "starting_equity": start, "fills": fills,
            "funding_events": {str(int(T0 + k)): {"amount": v} for k, v in (funding or {}).items()},
            "signed": signed, "average": average, "mark": mark,
            "gross": sum(f["gross"] for f in fills), "fees": sum(float(f["commission"]) for f in fills),
            "funding": sum((funding or {}).values())}


class RoundTripTests(unittest.TestCase):
    def test_tp1_partial_and_final_exit_are_one_trade(self):
        fills = [fill(H, "BUY", 4, 100000, 0, 4), fill(5 * H, "SELL", 2, 101000, 4, 2, gross=20),
                 fill(30 * H, "SELL", 2, 99500, 2, 0, gross=-10)]
        out = perf.analyze(account(fills), risk_usd=50, now_ts=T0 + 40 * H)
        stats = out["trade_stats"]
        self.assertEqual(stats["closed_trades"], 1)
        trade = out["trades"][0]
        self.assertEqual(trade["fills"], 3)
        self.assertAlmostEqual(trade["gross"], 10)
        self.assertAlmostEqual(trade["fees"], 3)
        self.assertAlmostEqual(trade["net"], 7)
        self.assertAlmostEqual(trade["r"], 7 / 50)
        self.assertAlmostEqual(trade["hold_hours"], 29)
        self.assertEqual(stats["wins"], 1)

    def test_reversal_splits_fee_by_contracts(self):
        fills = [fill(H, "BUY", 2, 100000, 0, 2), fill(2 * H, "SELL", 4, 99000, 2, -2, gross=-20, fee=4)]
        out = perf.analyze(account(fills, signed=-2, average=99000, mark=99000), now_ts=T0 + 3 * H)
        long_trade, short_trade = out["trades"][1], out["trades"][0]
        self.assertEqual(long_trade["side"], "LONG")
        self.assertAlmostEqual(long_trade["fees"], 1 + 2)
        self.assertEqual(short_trade["status"], "OPEN")
        self.assertAlmostEqual(short_trade["fees"], 2)
        self.assertEqual(out["trade_stats"]["closed_trades"], 1)

    def test_adds_counted_and_funding_charged_to_open_trade(self):
        fills = [fill(H, "BUY", 2, 100000, 0, 2), fill(3 * H, "BUY", 2, 100500, 2, 4),
                 fill(10 * H, "SELL", 4, 101000, 4, 0, gross=30)]
        out = perf.analyze(account(fills, funding={2 * H: -0.5, 20 * H: 0.25}), now_ts=T0 + 30 * H)
        trade = out["trades"][0]
        self.assertEqual(trade["adds"], 1)
        self.assertEqual(trade["max_contracts"], 4)
        self.assertAlmostEqual(trade["funding"], -0.5)
        self.assertAlmostEqual(out["flat_funding_usd"], 0.25)

    def test_waterfall_reconciles_to_account_equity(self):
        fills = [fill(H, "BUY", 2, 100000, 0, 2), fill(5 * H, "SELL", 2, 99000, 2, 0, gross=-20),
                 fill(6 * H, "SELL", 1, 99000, 0, -1)]
        acct = account(fills, funding={3 * H: -1.0}, signed=-1, average=99000, mark=98000)
        out = perf.analyze(acct, now_ts=T0 + 8 * H)
        w = out["waterfall"]
        self.assertAlmostEqual(w["open_pnl_usd"], 10)
        self.assertAlmostEqual(w["net_usd"], -20 - 3 - 1 + 10)
        self.assertAlmostEqual(out["equity"], 10000 + w["net_usd"])
        self.assertIsNone(w["fees_pct_of_gross"])  # gross is negative
        self.assertAlmostEqual(out["equity_curve"][-1]["equity"], out["equity"], places=6)

    def test_breakeven_win_rate_and_profit_factor(self):
        fills = []
        t = 0
        for gross in (100, -50, -50):
            fills += [fill(t + H, "BUY", 1, 100000, 0, 1, fee=0), fill(t + 2 * H, "SELL", 1, 100000, 1, 0, gross=gross, fee=0)]
            t += 3 * H
        stats = perf.analyze(account(fills), risk_usd=50, now_ts=T0 + 20 * H)["trade_stats"]
        self.assertAlmostEqual(stats["win_rate_pct"], 100 / 3)
        self.assertAlmostEqual(stats["breakeven_win_rate_pct"], 50 / 150 * 100)
        self.assertAlmostEqual(stats["profit_factor"], 1.0)
        self.assertAlmostEqual(stats["expectancy_r"], 0)
        counts = {h["label"]: h["count"] for h in stats["r_histogram"]}
        self.assertEqual(counts["1R to 2R"], 0)
        self.assertEqual(counts["> 3R"], 0)
        self.assertEqual(counts["-1R to -0.5R"], 2)
        self.assertEqual(counts["2R to 3R"], 1)

    def test_drawdown_includes_open_losses_between_fills(self):
        fills = [fill(H, "BUY", 10, 100000, 0, 10, fee=0), fill(10 * H, "SELL", 10, 100000, 10, 0, fee=0)]
        candles = [(T0 + 5 * H, 95000.0), (T0 + 8 * H, 99000.0)]
        out = perf.analyze(account(fills, mark=100000), candles=candles, now_ts=T0 + 12 * H)
        self.assertAlmostEqual(out["risk"]["max_drawdown_usd"], 500)  # 10 contracts * 0.01 BTC * $5,000
        self.assertEqual(out["trade_stats"]["closed_trades"], 1)
        self.assertIsNone(out["risk"]["sharpe"])

    def test_benchmark_and_release_attribution(self):
        fills = [fill(H, "BUY", 1, 100000, 0, 1), fill(2 * H, "SELL", 1, 100000, 1, 0),
                 fill(50 * H, "BUY", 1, 100000, 0, 1), fill(51 * H, "SELL", 1, 100000, 1, 0)]
        releases = [{"release": "a", "deployed_at": perf._iso(T0 - 10)},
                    {"release": "b", "deployed_at": perf._iso(T0 + 40 * H)}]
        candles = [(T0 - H, 100000.0), (T0 + 60 * H, 110000.0)]
        out = perf.analyze(account(fills), releases=releases, candles=candles, now_ts=T0 + 70 * H)
        self.assertAlmostEqual(out["benchmark"]["btc_return_pct"], 10)
        self.assertEqual([r["release"] for r in out["by_release"]], ["a", "b"])
        self.assertEqual([r["release"] for r in out["releases"]], ["a", "b"])


class DashboardInstallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, {"DASHBOARD_SESSION_SECRET": "local-test-session-secret-only"}):
            import perp_dashboard_app
        cls.d = perp_dashboard_app
        from paper_dashboard import install_dashboard
        cls.tmp = tempfile.TemporaryDirectory()
        cls.store = PaperStore(pathlib.Path(cls.tmp.name) / "paper.sqlite3")
        cls.account = PaperAccount(cls.store, "BIP-20DEC30-CDE", fee_bps=6, fee_per_contract=.12, leverage=3,
                                   starting_equity=10000)
        cls.account.observe(65000, .00001)
        cls.store.write_json("strategy_config.json", json.loads((ROOT / "strategy_config.json").read_text()))
        cls.store.write_json("perp_engine_state.json", {
            "paper_release": "paper-20261219-alpha",
            "market_plan": {"version": "symmetric_trend_plan_v2_alpha",
                            "parameters": {"version": "symmetric_trend_plan_v2_alpha", "risk_per_position_usd": 50.0}},
            "macro_regime": {"price": 65000, "fast_sma": 64000, "slow_sma": 66000, "fast_period": 200,
                             "slow_period": 800, "gate_open": True, "state": "NEUTRAL",
                             "reason": "Neutral/transition: trend alignment is mixed"}})
        cls.store.write_json("deployment_history.json", [{"release": "paper-20261219-alpha",
                             "deployed_at": cls.account.state()["started_at"], "config_version": "v49_alpha_20261219",
                             "performance_reset": True}])
        cls.store.begin()
        cls.account.order("BUY", 2, "entry-1")
        cls.store.commit()
        install_dashboard(cls.d, cls.store.snapshot)

    @classmethod
    def tearDownClass(cls):
        cls.store.db.close()
        cls.tmp.cleanup()

    def test_panels_injected_once_and_script_present(self):
        self.assertEqual(self.d.HTML.count('<section class="card span12" data-clarity="performance"'), 1)
        self.assertEqual(self.d.HTML.count("window.__LARRY_LAYOUT="), 1)
        self.assertNotIn("50h / 200h SMA", self.d.HTML)
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", self.d.HTML, re.S)
        self.assertTrue(any("api/performance" in s for s in scripts))

    def test_performance_endpoint_uses_paper_account(self):
        with patch.object(self.d, "candles_df", return_value=None):
            with self.d.app.test_request_context("/api/performance?period=current"):
                resp, code = self.d.app.view_functions["api_performance"]()
        body = resp.get_json()
        self.assertEqual(code, 200)
        self.assertEqual(body["starting_equity"], 10000)
        self.assertEqual(body["trade_stats"]["open_trades"], 1)
        self.assertEqual(body["trade_stats"]["risk_per_trade_usd"], 50.0)
        self.assertEqual(body["expected"]["trades"], 113)
        self.assertAlmostEqual(body["waterfall"]["fees_usd"], self.account.state()["fees"])
        self.assertEqual(body["releases"][0]["release"], "paper-20261219-alpha")

    def test_macro_card_uses_engine_periods(self):
        with self.d.app.test_request_context("/api/data"):
            mac = self.d.macro_snapshot(None)
        self.assertEqual((mac["fast_period"], mac["slow_period"]), (200, 800))
        self.assertEqual(mac["regime"], "MIXED")
        self.assertTrue(mac["gate_open"])


if __name__ == "__main__":
    unittest.main()
