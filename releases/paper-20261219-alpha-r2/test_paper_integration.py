import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from paper_account import PaperAccount, PaperClient, PaperStore

ROOT = pathlib.Path(__file__).resolve().parent


class PipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("paper_pipeline_engine", ROOT / "larry_perp_v1.py")
        cls.engine = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.engine
        spec.loader.exec_module(cls.engine)

    def setUp(self):
        import paper_market_plan
        self.plan_mode = patch.dict(paper_market_plan.SETTINGS, enabled=False)
        self.plan_mode.start()
        self.addCleanup(self.plan_mode.stop)
        self.tmp = tempfile.TemporaryDirectory()
        self.store = PaperStore(pathlib.Path(self.tmp.name) / "paper.sqlite3")
        self.account = PaperAccount(self.store, self.engine.PERP_PRODUCT_ID, fee_bps=6, fee_per_contract=.12, leverage=3)
        self.account.observe(65000, .00001)
        self.client = PaperClient(None, self.account)
        self.store.write_json(self.engine.ENGINE_STATE_BLOB,
                              {"last_signal": {"atr": 100}, "risk": {}, "position_legs": {"legs": []}})
        state = self.engine.load_engine_state(self.store)
        state["entry_reward_context"] = dict(atr=100,range_low=64000,range_high=66000)

    def tearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    def test_real_execution_pipeline_reconciles_fills_and_alerts(self):
        e = self.engine
        with patch.object(e.time, "sleep"), patch.object(e, "send_trade_telegram") as telegram, patch.object(e, "send_trade_email"), patch.object(e, "ledger_running_totals", return_value={}):
            self.store.begin()
            entry = e.execute_target(self.client, self.store, 2, "CORE_IAF_LONG")
            self.store.commit()
            self.assertTrue(entry["ok"])
            self.assertEqual(entry["execution_status"], "FILLED")
            self.assertEqual(entry["after"]["signed_contracts"], 2)
            self.assertGreater(entry["fees_usd"], 0)
            self.assertEqual(entry["slippage_bps"], 1)
            self.account.observe(66000, .00001)
            self.store.begin()
            exit_result = e.execute_target(self.client, self.store, 0, "ATR_STOP_LONG")
            self.store.commit()
            self.assertTrue(exit_result["ok"])
            self.assertEqual(telegram.call_count, 2)
            self.assertAlmostEqual(exit_result["gross_realized_pnl_usd"], self.account.state()["gross"])
            ledger = self.store.read_text(e.PERP_TRADES_LEDGER_BLOB)
            self.assertIn("CORE_IAF_LONG", ledger)
            self.assertIn("ATR_STOP_LONG", ledger)

    def test_even_dry_run_false_cannot_use_real_client(self):
        e = self.engine
        with patch.object(e, "DRY_RUN", False):
            with self.assertRaisesRegex(RuntimeError, "real exchange client"):
                e.place_market_order(object(), "BUY", 1, "test")

    def test_continuation_execution_checks_costs_cap_and_preserves_exit(self):
        e = self.engine
        import paper_continuation_trial as trial
        state = e.load_engine_state(self.store)
        state.update(signal_data_quality={"entries_allowed": True, "expected_closed_start": 3600},
                     macro_regime={"state": "BEARISH"}, last_exchange_position={"signed_contracts": 0})
        sig = e.SignalSnapshot(65000,50,.5,64000,65000,66000,100,1,0,0,{}, {})
        candidate = dict(qualified=True, candle_start=3600, support=66000,
                         atr=100, range_low=64000, setup_id="execution-test", reason="Failed bounce")
        market = SimpleNamespace(get_product=lambda product: {"price":"65000","future_product_details":{"funding_rate":0}})
        self.client._market = market
        with patch.dict(trial.SETTINGS,enabled=True), patch.object(trial,"select_candidate",return_value=candidate), \
             patch.object(e.time,"sleep"), patch.object(e,"send_trade_telegram"), \
             patch.object(e,"send_trade_email"), patch.object(e,"ledger_running_totals",return_value={}):
            diag={"blockers":[]}
            e.paper_entry_diagnostics(state,sig,state["macro_regime"],0,[],diag)
            state["entry_diagnostics"]=diag
            state["continuation_approval"]=candidate
            self.store.begin()
            state["entry_reward_context"] = dict(atr=100,range_low=64990,range_high=65010)
            cost_blocked=e.execute_target(self.client,self.store,1,"CORE_IAF_LONG")
            self.assertFalse(cost_blocked["ok"])
            self.assertEqual(self.account.state()["signed"],0)
            state["entry_reward_context"] = dict(atr=100,range_low=64000,range_high=66000)
            rejected=e.execute_target(self.client,self.store,-2,"BEARISH_CONTINUATION_SHORT")
            self.assertFalse(rejected["ok"])
            entry=e.execute_target(self.client,self.store,-1,"BEARISH_CONTINUATION_SHORT")
            self.assertTrue(entry["ok"])
            self.assertEqual(self.account.state()["signed"],-1)
            reverse=e.execute_target(self.client,self.store,1,"CORE_IAF_LONG")
            self.assertFalse(reverse["ok"])
            state["signal_data_quality"]["entries_allowed"]=False
            exit_result=e.execute_target(self.client,self.store,0,"TEST_RISK_EXIT")
            self.assertTrue(exit_result["ok"])
            self.store.commit()
            self.assertEqual(trial.book(state)["entries_taken"],1)
            self.assertEqual(trial.book(state)["closed_trades"],1)
            state["signal_data_quality"]["entries_allowed"]=True
            self.store.begin()
            baseline=e.execute_target(self.client,self.store,1,"CORE_IAF_LONG")
            self.assertTrue(baseline["ok"])
            state["entry_reward_context"]=dict(atr=100,range_low=64999,range_high=65001)
            close_only=e.execute_target(self.client,self.store,-1,"CORE_IAF_SHORT")
            self.assertTrue(close_only["ok"])
            self.assertEqual(close_only["plan"]["target_signed"],0)
            self.assertEqual(self.account.state()["signed"],0)
            self.store.commit()
            self.assertEqual(trial.book(state)["entries_taken"],1)



class DashboardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, {"DASHBOARD_SESSION_SECRET": "local-test-session-secret-only"}):
            import perp_dashboard_app
        cls.d = perp_dashboard_app
        from paper_dashboard import install_dashboard
        cls.tmp = tempfile.TemporaryDirectory()
        cls.store = PaperStore(pathlib.Path(cls.tmp.name) / "paper.sqlite3")
        cls.account = PaperAccount(cls.store, "BIP-20DEC30-CDE", fee_bps=6, fee_per_contract=.12, leverage=3)
        cls.account.observe(65000, .00001)
        cls.store.write_json("strategy_config.json", json.loads((ROOT / "strategy_config.json").read_text()))
        cls.store.write_json("unified_capital_state.json", {"starting_combined_capital": 2000})
        from paper_account import utc
        cls.store.write_json("coinbase_unified_heartbeat.json", {"ts": utc(), "state": "MONITORING", "status": "LIVE"})
        install_dashboard(cls.d, cls.store.snapshot)

    @classmethod
    def tearDownClass(cls):
        cls.store.db.close()
        cls.tmp.cleanup()

    def test_dashboard_capital_uses_paper_balance(self):
        with self.d.app.test_request_context("/api/data"):
            result = self.d.combined_capital({}, self.d.futures_balance(), self.d.load_capital_state())
            self.assertEqual(result["current_combined_capital"], 2000)
            self.assertEqual(result["net_pnl"], 0)

    def test_dashboard_is_labeled_paper(self):
        with self.d.app.test_request_context("/"):
            self.assertIn("NO REAL ORDERS", self.d.index())

    def test_fixed_controls_are_disabled_and_server_rejects_writes(self):
        self.assertNotIn('onclick="toggleSpot(true)"', self.d.HTML)
        self.assertNotIn('onclick="saveStrategyControls()"', self.d.HTML)
        with self.d.app.test_client() as client:
            self.assertEqual(client.post('/api/strategy_config', json={}).status_code, 401)
            with client.session_transaction() as session:
                session['authenticated'] = True
            for path in ('/api/strategy_config', '/api/spot_toggle', '/api/set_capital_baseline', '/api/reset_clean_book', '/api/update_strategy_param'):
                self.assertEqual(client.post(path, json={}).status_code, 409, path)

    def test_public_health_detects_stale_snapshot(self):
        from flask import g
        with self.d.app.test_request_context("/api/paper-health"):
            self.assertEqual(self.d.app.view_functions["paper_health"]()[1], 200)
        with self.d.app.test_request_context("/api/paper-health"):
            stale = self.store.snapshot()
            stale["published_at"] = "2020-01-01T00:00:00+00:00"
            g.paper_snapshot = stale
            self.assertEqual(self.d.app.view_functions["paper_health"]()[1], 503)

    def test_dashboard_cannot_reset_capital_or_call_raw_exchange(self):
        with self.assertRaises(RuntimeError):
            self.d.write_json(self.d.GCS_CAPITAL, {"starting_combined_capital": 100000})
        with self.assertRaises(RuntimeError):
            self.d.raw_get("/api/v3/brokerage/orders")

    def test_zero_contract_position_is_flat(self):
        with self.d.app.test_request_context("/api/data"):
            risk = self.d.perp_position_risk_state([{"side": "FLAT", "contracts": 0}], {})
            self.assertFalse(risk["has_position"])

    def test_funding_cash_events_reconcile_without_creating_trades(self):
        previous = self.account.state()
        updated = dict(previous, funding=-0.27, funding_events={"3600": {"amount": -0.27}})
        self.store.write_json(PaperAccount.KEY, updated)
        try:
            with self.d.app.test_request_context("/api/data"):
                summary = self.d.larry_trade_ledger_summary({})
                self.assertAlmostEqual(sum(r["strategy_net_impact_usd"] for r in summary["cash_events"]), -0.27)
                self.assertEqual(summary["realized_trade_count"], 0)
                self.assertEqual(summary["net_realized_pnl_usd"], -0.27)
        finally:
            self.store.write_json(PaperAccount.KEY, previous)


if __name__ == "__main__":
    unittest.main()
