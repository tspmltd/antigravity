"""VR1 gapcore signal — DRYRUN parity + Target ∈ {-1,0,+1} + never MARKET."""
from __future__ import annotations

import unittest

from scripts.live.vr1_gapcore_signal import (
    AUTO_APPLY_LIVE,
    ENFORCE,
    LIVE,
    MAX_HOLD_S,
    SL_BP,
    STRATEGY,
    TP_BP,
    WIRE,
    decide_vr1,
    side_price_to_target,
    PosState,
)


class TestVr1GapcoreSignal(unittest.TestCase):
    def test_governance_locks(self):
        self.assertEqual(WIRE, "NO")
        self.assertEqual(ENFORCE, 0)
        self.assertEqual(LIVE, "OFF")
        self.assertIs(AUTO_APPLY_LIVE, False)
        self.assertEqual(STRATEGY, "VR1")

    def test_entry_parity_spread_buy(self):
        side, px, reason, em = decide_vr1(
            pos=None,
            now=1000.0,
            mid=10_000_005.0,
            bb=10_000_000.0,
            ba=10_000_020.0,  # spread = 2.0 bp
            wobi=0.15,
            ofi=0.01,
            spread_bp=2.0,
        )
        self.assertEqual(side, "BUY")
        self.assertEqual(px, 10_000_000.0)
        self.assertEqual(reason, "VR1_SPREAD_BUY")
        self.assertFalse(em)
        self.assertEqual(side_price_to_target(side, None), 1)

    def test_entry_pull_when_spread_thin(self):
        side, px, reason, em = decide_vr1(
            pos=None,
            now=1000.0,
            mid=10_000_005.0,
            bb=10_000_000.0,
            ba=10_000_010.0,
            wobi=0.50,
            ofi=1.0,
            spread_bp=1.0,
        )
        self.assertIsNone(side)
        self.assertEqual(reason, "PULL")
        self.assertEqual(side_price_to_target(side, None), 0)

    def test_max_hold_forces_flat_target(self):
        pos = PosState(side="BUY", entry_price=10_000_000.0, entry_time=1000.0)
        side, px, reason, em = decide_vr1(
            pos=pos,
            now=1000.0 + MAX_HOLD_S,
            mid=10_000_100.0,
            bb=10_000_090.0,
            ba=10_000_110.0,
            wobi=0.0,
            ofi=0.0,
            spread_bp=2.0,
        )
        self.assertEqual(side, "SELL")
        self.assertTrue(em)
        self.assertIn("MAX_HOLD", reason)
        self.assertEqual(side_price_to_target(side, pos), 0)
        self.assertNotIn("MARKET", reason.upper().replace("MAX_HOLD_CROSS", ""))

    def test_tp_and_sl_thresholds(self):
        pos = PosState(side="BUY", entry_price=10_000_000.0, entry_time=1000.0)
        # +1.5bp TP
        mid_tp = 10_000_000.0 * (1.0 + TP_BP / 1e4)
        side, _, reason, em = decide_vr1(
            pos=pos,
            now=1010.0,
            mid=mid_tp,
            bb=mid_tp - 5,
            ba=mid_tp + 5,
            wobi=0.0,
            ofi=0.0,
            spread_bp=1.0,
        )
        self.assertTrue(reason.startswith("TP"))
        self.assertFalse(em)

        pos2 = PosState(side="BUY", entry_price=10_000_000.0, entry_time=1000.0)
        mid_sl = 10_000_000.0 * (1.0 + SL_BP / 1e4)
        side2, _, reason2, em2 = decide_vr1(
            pos=pos2,
            now=1010.0,
            mid=mid_sl,
            bb=mid_sl - 5,
            ba=mid_sl + 5,
            wobi=0.0,
            ofi=0.0,
            spread_bp=1.0,
        )
        self.assertTrue(reason2.startswith("SL"))
        self.assertTrue(em2)

    def test_target_domain(self):
        for side, pos, want in (
            (None, None, 0),
            ("BUY", None, 1),
            ("SELL", None, -1),
            ("SELL", PosState("BUY", 1.0, 0.0), 0),
        ):
            t = side_price_to_target(side, pos)
            self.assertIn(t, (-1, 0, 1))
            self.assertEqual(t, want)


if __name__ == "__main__":
    unittest.main()
