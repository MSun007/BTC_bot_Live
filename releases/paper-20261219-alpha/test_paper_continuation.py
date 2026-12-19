import unittest
from types import SimpleNamespace
from paper_continuation import breakdown, directional_decisions


def sample():
    return [dict(start=3600 * (i + 1), low=99, close=100) for i in range(26)]


class ContinuationTest(unittest.TestCase):
    def test_fresh_break_requires_bearish_and_consecutive_completed_hours(self):
        candles = sample()
        candles[-1].update(low=96, close=98)
        start = candles[-1]["start"]
        self.assertTrue(breakdown(candles, "BEARISH", start)["qualified"])
        self.assertFalse(breakdown(candles, "BULLISH", start)["qualified"])
        self.assertFalse(breakdown(candles, "NEUTRAL", start)["qualified"])
        self.assertFalse(breakdown(candles, "BEARISH", start + 3600)["qualified"])
        self.assertFalse(breakdown(candles[:-4] + candles[-3:], "BEARISH", start)["qualified"])

    def test_already_below_support_is_not_a_fresh_break(self):
        candles = sample()
        candles[-2].update(low=96, close=97)
        candles[-1].update(low=94, close=95)
        self.assertFalse(breakdown(candles, "BEARISH", candles[-1]["start"])["qualified"])

    def test_directional_vetoes_do_not_overwrite_each_other(self):
        candles = sample()
        candles[-1].update(low=96, close=98)
        state = {"signal_data_quality": {"expected_closed_start": candles[-1]["start"]}}
        engine = SimpleNamespace(
            risk_allows_entry=lambda state: (True, "OK"),
            macro_allows_core_direction=lambda side, macro: (side == "SHORT", "Macro veto"),
            funding_allows=lambda side, funding: (True, "OK"),
            cooldown_status=lambda state, side: {"active": False, "remaining_seconds": 0},
            SIGNAL_ARM_SCORE=3, ENTRY_MIN_SCORE=4, SCORE3_PROBE_ENABLED=True,
        )
        result = directional_decisions(engine, state, SimpleNamespace(long_score=4, short_score=1),
                                       {"state": "BEARISH"}, 0, candles)
        self.assertEqual(result["LONG"]["reason"], "Macro veto")
        self.assertEqual(result["SHORT"]["reason"], "Core score 1/4")
        self.assertEqual(result["SHORT"]["continuation"]["mode"], "shadow")
        self.assertTrue(result["SHORT"]["continuation"]["qualified"])

