import importlib.util
import json
import os
import pathlib
import sys
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import dashboard_cockpit as cockpit

ROOT = pathlib.Path(__file__).resolve().parent
NOW = 1_798_580_000.0


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def snapshot(now=NOW, signed=0, average=0.0, plan=None, legs=(), **engine):
    checks = {"macro": True, "breakout": False, "trend": True, "momentum": True, "volume": True}
    base = {"valid": True, "intent": "WAIT", "side": None, "close": 47902.0, "regime": "BEARISH",
            "bar_start": now - 5400, "entry_trigger": {"LONG": 50352.0, "SHORT": 47646.0},
            "scenarios": {"SHORT": {"checks": checks}, "LONG": {"checks": {k: False for k in checks}}},
            "parameters": {"breakout_hours": 72, "trend_hours": 20, "momentum_hours": 3}}
    base.update(plan or {})
    account = {"started_at": iso(now - 10 * 86400), "starting_equity": 10000, "fills": [], "funding_events": {},
               "signed": signed, "average": average, "mark": 47900.0, "gross": 0, "fees": 0, "funding": 0}
    return {"mode": "PAPER", "published_at": iso(now), "pending_notifications": 0, "objects": {
        "paper_account.json": json.dumps(account),
        "coinbase_unified_heartbeat.json": json.dumps({"ts": iso(now), "state": "RUNNING"}),
        "strategy_config.json": json.dumps({"CONTRACT_SIZE_BTC": 0.01}),
        "perp_engine_state.json": json.dumps({"market_plan": base, "position_legs": {"legs": list(legs)}, **engine})}}


class BuildTests(unittest.TestCase):
    def test_watching_uses_live_spot_price_and_aligned_side(self):
        out = cockpit.build(snapshot(), [(NOW - 80 * 3600, 1.0), (NOW - 600, 47800.0)], NOW)
        self.assertTrue(out["ok"] and out["health"]["healthy"] and out["plan"]["valid"])
        self.assertFalse(out["plan"]["stale"])
        self.assertEqual(out["price"]["value"], 47800.0)
        self.assertEqual(len(out["price"]["series"]), 1)  # older than three days is dropped
        self.assertEqual(out["plan"]["side"], "SHORT")
        self.assertEqual(sum(out["plan"]["checks"].values()), 4)
        self.assertIsNone(out["position"]["side"])

    def test_neutral_macro_watches_the_nearer_trigger(self):
        for price, side in ((47800.0, "SHORT"), (50200.0, "LONG")):
            out = cockpit.build(snapshot(plan={"regime": "NEUTRAL"}), [(NOW - 60, price)], NOW)
            self.assertEqual(out["plan"]["side"], side)

    def test_open_trade_reports_the_stop_price_reaches_first(self):
        legs = [{"firm_stop": 49000.0}, {"firm_stop": 48900.0, "tsl_active": True, "tsl_stop": 48300.0},
                {"firm_stop": 48800.0, "tsl_active": False, "tsl_stop": 48000.0}]
        out = cockpit.build(snapshot(signed=-2, average=48000.0, legs=legs), [], NOW)
        self.assertEqual(out["position"]["side"], "SHORT")
        self.assertEqual(out["position"]["stop"], 48300.0)
        self.assertAlmostEqual(out["position"]["open_pnl_usd"], 2.0)
        legs = [{"firm_stop": 47000.0}, {"firm_stop": 46000.0, "tsl_active": True, "tsl_stop": 47500.0}]
        self.assertEqual(cockpit.build(snapshot(signed=1, average=48000.0, legs=legs), [], NOW)["position"]["stop"], 47500.0)

    def test_live_trade_ignores_finished_parts_and_reports_distances(self):
        legs = [{"status": "CLOSED", "remaining_contracts": 0, "entry_price": 48500.0, "firm_stop": 48050.0, "tp1_trigger": 47900.0},
                {"status": "OPEN", "remaining_contracts": 3, "entry_price": 48200.0, "firm_stop": 49700.0, "tp1_trigger": 46700.0},
                {"status": "OPEN", "remaining_contracts": 1, "entry_price": 48000.0, "firm_stop": 49500.0, "tp1_trigger": 46500.0,
                 "tp1_done": True, "tsl_active": True, "tsl_stop": 49000.0}]
        snap = snapshot(signed=-4, average=48150.0, legs=legs)
        account = json.loads(snap["objects"]["paper_account.json"])
        account.update(fees=1.5, fills=[{"trade_time": iso(NOW - 5 * 3600), "side": "SELL", "size": "4", "price": "48150",
                                         "commission": "1.5", "gross": 0, "before_signed": 0, "after_signed": -4}])
        snap["objects"]["paper_account.json"] = json.dumps(account)
        out = cockpit.build(snap, [(NOW - 60, 47800.0)], NOW)
        trade = out["trade"]
        self.assertEqual(out["position"]["stop"], 49000.0)
        self.assertEqual(len(trade["parts"]), 2)
        self.assertAlmostEqual(trade["stop_away"], 1200.0)
        self.assertEqual((trade["target"], trade["target_closes"]), (46700.0, 2))
        self.assertAlmostEqual(trade["target_away"], 1100.0)
        self.assertAlmostEqual(trade["result_at_stops_usd"], -(1500 * .03 + 1000 * .01))
        self.assertAlmostEqual(trade["hold_hours"], 5.0)
        self.assertAlmostEqual(trade["fees_usd"], 1.5)
        self.assertAlmostEqual(trade["net_usd"], (48150 - 47900) * .04 - 1.5)

    def test_live_trade_for_a_long_and_when_flat_or_unmatched(self):
        legs = [{"status": "OPEN", "remaining_contracts": 1, "entry_price": 47000.0, "firm_stop": 45500.0, "tp1_trigger": 48500.0}]
        trade = cockpit.build(snapshot(signed=1, average=47000.0, legs=legs), [(NOW - 60, 47800.0)], NOW)["trade"]
        self.assertEqual((trade["stop_away"], trade["target_away"], trade["target_closes"]), (2300.0, 700.0, 1))
        self.assertIsNone(cockpit.build(snapshot(legs=legs), [], NOW)["trade"])
        snap = snapshot(signed=1, average=47000.0)
        engine = json.loads(snap["objects"]["perp_engine_state.json"])
        engine["position_legs"] = {"reconciled": False, "legs": legs}
        snap["objects"]["perp_engine_state.json"] = json.dumps(engine)
        trade = cockpit.build(snap, [], NOW)["trade"]
        self.assertEqual((trade["stop"], trade["target"], trade["result_at_stops_usd"], trade["parts"]), (None, None, None, []))

    def test_stale_and_missing_data_are_reported_not_invented(self):
        out = cockpit.build(snapshot(plan={"bar_start": NOW - 4 * 3600}), [], NOW)
        self.assertTrue(out["plan"]["stale"])
        self.assertEqual(out["price"]["source"], "last_close")
        self.assertFalse(cockpit.build(snapshot(now=NOW - 900), [], NOW)["health"]["healthy"])
        out = cockpit.build(snapshot(plan={"valid": False, "close": None, "entry_trigger": {}, "scenarios": {}, "bar_start": None}), [], NOW)
        self.assertIsNone(out["price"]["value"])
        self.assertEqual(set(out["plan"]["checks"].values()), {None})
        self.assertTrue(out["plan"]["stale"])

    def test_halt_and_flatten_status(self):
        out = cockpit.build(snapshot(kill_switch={"halt": True, "reason": "x"},
                                     emergency_flatten_last={"status": "NO_POSITION", "request": {"request_id": "r1"}}), [], NOW)
        self.assertTrue(out["halt"]["on"])
        self.assertEqual(out["flatten"], {"status": "NO_POSITION", "request_id": "r1"})


class InstallTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with patch.dict(os.environ, {"DASHBOARD_SESSION_SECRET": "local-test-session-secret-only"}):
            # A private copy: sending requests locks a Flask app against the
            # extra setup that other test files do on the shared one.
            spec = importlib.util.spec_from_file_location("cockpit_test_app", ROOT / "perp_dashboard_app.py")
            cls.d = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = cls.d
            spec.loader.exec_module(cls.d)

    def client(self, signed_in=True):
        client = self.d.app.test_client()
        if signed_in:
            with client.session_transaction() as session:
                session["authenticated"] = True
        return client

    def test_login_is_required_everywhere(self):
        client = self.client(False)
        self.assertEqual(client.get("/").status_code, 302)
        self.assertEqual(client.get("/classic").status_code, 302)
        self.assertEqual(client.get("/api/cockpit").status_code, 401)

    def test_cockpit_is_home_and_old_dashboard_is_kept(self):
        client = self.client()
        home, old = client.get("/").get_data(as_text=True), client.get("/classic").get_data(as_text=True)
        self.assertIn('href="/classic"', home)
        self.assertNotIn("__", home.split("<script>")[1])
        self.assertIn('data-clarity="performance"', old)
        self.assertIn("async function emergencyFlatten()", old)
        self.assertIn("Back to the cockpit", old)

    def test_api_reads_the_snapshot_and_hides_errors(self):
        client = self.client()
        with patch.object(self.d, "paper_snapshot", lambda: snapshot()), patch.object(self.d, "candles_df", return_value=None):
            body = client.get("/api/cockpit").get_json()
        self.assertEqual(body["account"]["equity"], 10000)

        def broken():
            raise RuntimeError("secret detail")
        with patch.object(self.d, "paper_snapshot", broken):
            response = client.get("/api/cockpit")
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("secret detail", response.get_data(as_text=True))

    def test_image_patch_produces_the_same_hooks(self):
        path = ROOT / "deploy/dashboard-20261229-livetrade/apply_cockpit.py"
        spec = importlib.util.spec_from_file_location("apply_cockpit", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        current = (ROOT / "paper_dashboard.py").read_text()
        before = current.replace("    d.paper_snapshot = snapshot\n", "").split("\n    # New home page")[0]
        patched = module.apply(before)
        compile(patched, "paper_dashboard.py", "exec")
        self.assertIn("d.paper_snapshot = snapshot\n", patched)
        self.assertLess(patched.index("dashboard_clarity.install(d)"), patched.index("dashboard_cockpit.install(d)"))
        self.assertEqual(module.apply(patched), patched)


if __name__ == "__main__":
    unittest.main()
