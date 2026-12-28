"""Regression tests for the paper-20261219-alpha settings and engine hooks."""
import json
import math
import pathlib
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from paper_market_plan import SETTINGS, evaluate
from paper_plan_risk import allocate, risk_sized_contracts
from paper_profile import canonical_digest
from test_adaptive_risk import larry

ROOT = pathlib.Path(__file__).parent
COSTS = dict(fee_bps=6, slippage_bps=1, fee_per_contract=.12)


def trend_bars(direction=1, count=80, start_price=47000.0):
    rows = []
    for i in range(count):
        close = start_price + direction * i * 60
        rows.append(dict(start=(i + 1) * 3600, open=close - direction * 10, close=close,
                         high=close + 20, low=close - 20, volume=100))
    return rows


def plan(rows, macro, signed=0, campaign=None):
    return evaluate(rows, macro, rows[-1]["start"], signed, campaign or {}, atr=300,
                    volume_ratio=1.2, entries_allowed=True)


class AlphaSettingsTests(unittest.TestCase):
    def test_shipped_settings(self):
        self.assertEqual(SETTINGS["version"], "symmetric_trend_plan_v2_alpha")
        self.assertEqual(SETTINGS["breakout_hours"], 72)
        self.assertIs(SETTINGS["plan_warning_exits"], False)
        self.assertEqual(SETTINGS["risk_per_position_usd"], 50.0)
        self.assertEqual(SETTINGS["min_opening_contracts"], 1)
        self.assertEqual(SETTINGS["position_size_ladder"], [4, 6, 10, 15, 20])
        cfg = json.loads((ROOT / "strategy_config.json").read_text())
        self.assertEqual(canonical_digest(cfg), larry.EXPECTED_CONFIG_SHA256)
        self.assertEqual(cfg["CONFIG_VERSION"], larry.EXPECTED_CONFIG_VERSION)
        self.assertEqual((cfg["ATR_STOP_MULTIPLIER"], cfg["LEG_TSL_TRAIL_ATR"]), (5.0, 8.0))
        self.assertEqual((cfg["MACRO_FAST_SMA"], cfg["MACRO_SLOW_SMA"]), (200, 800))
        self.assertIs(cfg["ADAPTIVE_DEFENSE_ENABLED"], False)

    def test_entry_needs_full_72_hour_history_and_breakout(self):
        for direction, side, macro in ((1, "LONG", "BULLISH"), (-1, "SHORT", "BEARISH")):
            self.assertEqual(plan(trend_bars(direction, 40), macro)["intent"], "WAIT")
            result = plan(trend_bars(direction), macro)
            self.assertEqual((result["intent"], result["side"]), ("ENTER", side))
            rows = trend_bars(direction)
            # A close inside the prior 72-hour range is not a breakout.
            rows[-1].update(close=rows[-60]["close"], open=rows[-60]["close"],
                            high=rows[-60]["close"] + 20, low=rows[-60]["close"] - 20)
            self.assertEqual(plan(rows, macro)["intent"], "WAIT")

    def test_warnings_and_opposite_entry_do_not_exit(self):
        for direction, macro, opposite in ((1, "BULLISH", "BEARISH"), (-1, "BEARISH", "BULLISH")):
            down = trend_bars(-direction)
            result = plan(down, opposite, signed=direction, campaign={"invalidation_price": down[0]["close"]})
            self.assertGreaterEqual(len(result["warnings"]), 2)
            self.assertTrue(result["scenarios"]["SHORT" if direction > 0 else "LONG"]["qualified"])
            self.assertEqual(result["intent"], "HOLD")
            self.assertIs(result["warning_exits"], False)

    def test_add_still_requires_alignment_progress_and_fresh_break(self):
        rows = trend_bars(1)
        close = rows[-1]["close"]
        campaign = dict(last_increase_bar=0, last_increase_price=close - 200)
        self.assertEqual(plan(rows, "BULLISH", 4, campaign)["intent"], "ADD")
        self.assertEqual(plan(rows, "BULLISH", 4, dict(campaign, last_increase_price=close - 100))["intent"], "HOLD")
        self.assertEqual(plan(rows, "NEUTRAL", 4, campaign)["intent"], "HOLD")

    def test_legacy_settings_still_exit_on_warnings(self):
        down = trend_bars(-1)
        legacy = dict(SETTINGS, plan_warning_exits=True)
        result = evaluate(down, "BEARISH", down[-1]["start"], 3, {}, atr=300, volume_ratio=1.2,
                          entries_allowed=True, settings=legacy)
        self.assertEqual(result["intent"], "EXIT")


class AlphaSizingTests(unittest.TestCase):
    def setUp(self):
        self.e = SimpleNamespace(DAILY_NET_LOSS_LIMIT_USD=125, MAX_EFFECTIVE_LEVERAGE=3,
            MIN_FUTURES_EQUITY_BUFFER_USD=2500, CONTRACT_SIZE_BTC=.01, ATR_MULTIPLIER=5.0,
            iso_utc=lambda: "now", _CYCLE_CONTEXT={}, get_live_net_position=lambda cb: {},
            live_position_management_status=lambda s, p: {"allow_bot_to_trade_position": True},
            risk_allows_entry=lambda s: (True, "ok"), funding_allows=lambda s, f: (True, "ok"),
            macro_allows_core_direction=lambda s, m: (True, "ok"), adaptive_reentry_allows=lambda *a: (True, "ok"),
            cooldown_status=lambda *a: {"active": False},
            portfolio_guard_resize_target=lambda cb, t, c, p: (t, True, "ok", {"balance": {"total_usd_balance": 10000}}))

    def entry(self, atr):
        rows = trend_bars(1)
        p = dict(plan(rows, "BULLISH"), setup_at="2026-12-19T00:00:00+00:00")
        state = dict(signal_data_quality={"entries_allowed": True, "expected_closed_start": rows[-1]["start"]}, risk={})
        return allocate(self.e, None, state, p, 0, rows[-1]["close"] + 10, atr, 0, COSTS)

    def test_risk_sized_contracts(self):
        unit = 2350 * .01 + 2 * (49350 * .01 * 7 / 10000 + .12)
        self.assertEqual(risk_sized_contracts(SETTINGS, 47000, 470, 5.0, .01, COSTS), math.floor(50 / unit))
        self.assertEqual(risk_sized_contracts(SETTINGS, 47000, 470, 5.0, .01, COSTS), 2)
        self.assertEqual(risk_sized_contracts(SETTINGS, 47000, 1500, 5.0, .01, COSTS), 0)
        self.assertEqual(risk_sized_contracts(dict(SETTINGS, risk_per_position_usd=0), 47000, 470, 5.0, .01, COSTS), 4)

    def test_allocation_uses_risk_size_and_allows_one_contract(self):
        self.assertEqual(self.entry(470)["approved_target"], 2)
        self.assertEqual(self.entry(470)["requested_target"], 2)
        one = self.entry(800)
        self.assertTrue(one["allowed"], one)
        self.assertEqual(one["approved_target"], 1)
        none = self.entry(1500)
        self.assertFalse(none["allowed"])
        self.assertIn("fewer than 1 contract", none["reason"])


class AlphaEngineTests(unittest.TestCase):
    def test_leg_trail_uses_locked_entry_atr(self):
        leg = dict(atr_at_entry=400)
        with patch.object(larry, "LEG_TSL_TRAIL_ATR", 8.0):
            self.assertEqual(larry._leg_trail_stop(leg, 50000, 1), 50000 - 3200)
            self.assertEqual(larry._leg_trail_stop(leg, 45000, -1), 45000 + 3200)
        with patch.object(larry, "LEG_TSL_TRAIL_ATR", 0.0):
            self.assertAlmostEqual(larry._leg_trail_stop(leg, 50000, 1), 50000 * (1 - larry.TSL_TRAIL_PCT))

    def test_leg_controls_trail_by_atr_after_activation(self):
        state = larry.default_engine_state()
        leg = larry._new_position_leg("CORE", "LONG", 2, 47000, 400)
        state["position_legs"] = dict(enabled=True, legs=[leg], reconciled=True)
        live = dict(signed_contracts=2, avg_entry_price=47000, current_price=50500)
        sig = larry.SignalSnapshot(50500, 50, .5, 0, 0, 0, 400, 1, 0, 0, {}, {})
        with patch.object(larry, "LEG_TSL_TRAIL_ATR", 8.0), patch.object(larry, "ATR_MULTIPLIER", 5.0):
            leg.update(tsl_activation=47000 + 400 * 5 * 1.25, firm_stop=47000 - 2000)
            larry.update_position_leg_controls(state, live, sig)
        self.assertTrue(leg["tsl_active"])
        self.assertEqual(leg["tsl_stop"], 50500 - 3200)

    def test_candles_page_past_coinbase_limit_for_slow_macro(self):
        larry._CANDLE_CACHE.clear()
        now = 1800000000 // 3600 * 3600

        class Market:
            calls = []
            def get_candles(self, product_id, start, end, granularity):
                start, end = int(start), int(end)
                self.calls.append((start, end))
                assert (end - start) // 3600 < 300
                first = (start + 3599) // 3600 * 3600
                return {"candles": [dict(start=t, open=1, high=2, low=.5, close=1, volume=1)
                                    for t in range(first, end + 1, 3600)]}

        market = Market()
        with patch.object(larry.time, "time", return_value=now + 30), patch.object(larry, "MACRO_SLOW_SMA", 800):
            candles = larry.get_candles(market, "BTC-USD")
        self.assertEqual(len(candles), 830)
        self.assertEqual(len(market.calls), 3)
        self.assertEqual(candles[-1]["start"], now - 3600)
        starts = [c["start"] for c in candles]
        self.assertEqual(starts, sorted(set(starts)))
        self.assertTrue(all(b - a == 3600 for a, b in zip(starts, starts[1:])))





class WeeklyMaintenanceGapTests(unittest.TestCase):
    def test_one_missing_hour_keeps_plan_valid(self):
        rows = trend_bars(-1)
        gapped = rows[:40] + rows[41:]
        result = plan(gapped, "BEARISH")
        self.assertTrue(result["valid"], result["reason"])
        self.assertEqual(result["intent"], plan(rows, "BEARISH")["intent"])

    def test_filled_bar_is_flat_and_cannot_trigger(self):
        from paper_market_plan import fill_short_gaps
        rows = trend_bars(1)
        gapped = rows[:-2] + rows[-1:]
        filled = fill_short_gaps(gapped, rows[-1]["start"], 73)
        bar = filled[-2]
        self.assertTrue(bar["filled"])
        self.assertEqual(bar["volume"], 0.0)
        self.assertEqual({bar["open"], bar["high"], bar["low"], bar["close"]}, {rows[-3]["close"]})

    def test_long_gap_or_missing_newest_bar_stays_invalid(self):
        rows = trend_bars(1)
        self.assertFalse(plan(rows[:30] + rows[33:], "BULLISH")["valid"])
        stale = rows[:-1]
        self.assertFalse(evaluate(stale, "BULLISH", rows[-1]["start"], 0, {}, atr=300,
                                  volume_ratio=1.2, entries_allowed=True)["valid"])



if __name__ == "__main__":
    unittest.main()
