"""WOBIMM3 policy — HOLD must not kill a working BUY."""
from __future__ import annotations

import unittest

from antigravity.quant_pipeline.wobimm3_policy import (
    ENTER,
    EXIT,
    KEEP,
    MAX_INV_BTC,
    PULL,
    SIDE,
    SIZE_BTC,
    WAIT,
    Wobi3Market,
    Wobi3Quote,
    clamp_adopt_entry,
    decide,
    entry_gate,
    pressure_flip,
)


class TestWobimm3Policy(unittest.TestCase):
    def test_identity_is_buy_only_one_lot(self):
        self.assertEqual(SIDE, "BUY_ONLY")
        self.assertEqual(SIZE_BTC, 0.001)
        self.assertEqual(MAX_INV_BTC, 0.001)

    def test_hold_keeps_working_buy(self):
        action, reason = decide(
            Wobi3Quote(
                working_side="BUY",
                plan_intent="HOLD",
                plan_reason="NO_TF2BP",
            )
        )
        self.assertEqual(action, KEEP)
        self.assertEqual(reason, "working_quote")

    def test_enter_intent_also_keeps_working_buy(self):
        action, _ = decide(Wobi3Quote(working_side="BUY", plan_intent="ENTER"))
        self.assertEqual(action, KEEP)

    def test_adverse_flow_hold_does_not_pull_without_invert(self):
        action, _ = decide(
            Wobi3Quote(
                working_side="BUY",
                plan_intent="HOLD",
                plan_reason="ADVERSE_FLOW (wobi=-0.42 z=-1.56)",
                wobi=-0.42,
                recent_ofi=0.03,
            )
        )
        self.assertEqual(action, KEEP)

    def test_confirmed_invert_pulls(self):
        action, reason = decide(
            Wobi3Quote(
                working_side="BUY",
                plan_intent="ENTER",
                wobi=-0.40,
                recent_ofi=-0.20,
            )
        )
        self.assertEqual(action, PULL)
        self.assertEqual(reason, "edge_invert")

    def test_mu_pulls(self):
        action, reason = decide(
            Wobi3Quote(working_side="BUY", plan_intent="ENTER", mu_1s_bp=-0.51)
        )
        self.assertEqual(action, PULL)
        self.assertEqual(reason, "edge_mu")

    def test_drift_pulls(self):
        action, reason = decide(
            Wobi3Quote(working_side="BUY", plan_intent="HOLD", drift_bp=0.6)
        )
        self.assertEqual(action, PULL)
        self.assertEqual(reason, "edge_drift")

    def test_flat_enter(self):
        action, _ = decide(Wobi3Quote(plan_intent="ENTER", plan_reason="TF2BP"))
        self.assertEqual(action, ENTER)

    def test_flat_hold_waits(self):
        action, _ = decide(Wobi3Quote(plan_intent="HOLD", plan_reason="NO_TF2BP"))
        self.assertEqual(action, WAIT)

    def test_long_exit(self):
        action, reason = decide(
            Wobi3Quote(is_long=True, plan_intent="EXIT", plan_reason="FAST_HARVEST")
        )
        self.assertEqual(action, EXIT)
        self.assertEqual(reason, "FAST_HARVEST")

    def test_long_hold_does_not_enter(self):
        action, _ = decide(Wobi3Quote(is_long=True, plan_intent="ENTER"))
        self.assertEqual(action, KEEP)

    def test_stray_sell_without_long_is_pulled(self):
        action, reason = decide(Wobi3Quote(working_side="SELL", is_long=False))
        self.assertEqual(action, PULL)
        self.assertEqual(reason, "cover_only")

    def test_entry_gate_matches_wobi3_favorable(self):
        ok, why = entry_gate(
            Wobi3Market(
                spread_bp=1.4,
                wobi=0.25,
                z_score=0.04,
                micro_dev_bp=0.0,
                d_wobi_dt=0.0,
                recent_ofi=0.05,
            )
        )
        self.assertTrue(ok)
        self.assertIn("WOBI3_FAVORABLE", why)

    def test_entry_gate_rejects_nonpositive_ofi(self):
        ok, why = entry_gate(
            Wobi3Market(
                spread_bp=1.4,
                wobi=0.40,
                z_score=0.50,
                recent_ofi=0.0,
            )
        )
        self.assertFalse(ok)
        self.assertIn("ofi=", why)

    def test_entry_gate_rejects_weak_wobi(self):
        ok, why = entry_gate(
            Wobi3Market(
                spread_bp=1.4,
                wobi=0.10,
                z_score=0.20,
                recent_ofi=0.10,
            )
        )
        self.assertFalse(ok)
        self.assertIn("wobi=", why)

    def test_depletion_is_not_a_bypass(self):
        ok, why = entry_gate(
            Wobi3Market(
                spread_bp=1.4,
                wobi=-0.10,
                z_score=0.0,
                recent_ofi=0.20,
                ask_depletion_vel=0.40,
            )
        )
        self.assertFalse(ok)
        self.assertIn("ADVERSE_FLOW", why)

    def test_entry_gate_rejects_adverse(self):
        ok, why = entry_gate(
            Wobi3Market(
                spread_bp=1.4,
                wobi=-0.42,
                z_score=-1.56,
                micro_dev_bp=-0.55,
                d_wobi_dt=-0.02,
                recent_ofi=0.03,
            )
        )
        self.assertFalse(ok)
        self.assertIn("ADVERSE_FLOW", why)

    def test_clamp_adopt_uses_mark_when_avg_is_stale(self):
        mid = 12_424_000.0
        stale = 12_558_832.0
        self.assertEqual(clamp_adopt_entry(stale, mid), mid)
        self.assertEqual(clamp_adopt_entry(mid + 10.0, mid), mid + 10.0)

    def test_pressure_flip_only_when_underwater_and_bid_gone(self):
        self.assertTrue(pressure_flip(-0.2, -0.1, -0.05))
        self.assertFalse(pressure_flip(-0.2, 0.3, 0.1))
        self.assertFalse(pressure_flip(1.2, -0.4, -0.2))


if __name__ == "__main__":
    unittest.main()
