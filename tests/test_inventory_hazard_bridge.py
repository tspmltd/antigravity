#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for InventoryHazard execution bridge."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

from antigravity.quant_pipeline.distilled_policy import DistilledPolicyLUT, continuation_ev_bp
from scripts.live.inventory_hazard_bridge import (
    BridgeState,
    Phase,
    PosState,
    build_exec_plan,
    decide_tick,
)


class _FakeLUT:
    def __init__(self, p=0.1, thr=0.65, valid=True, err=""):
        self.hazard_valid = valid
        self._p = p
        self._thr = thr
        self._err = err

    def evaluate_inventory_hazard(self, hold_sec, drawdown_bp, mfe_recovery_bp):
        if not self.hazard_valid:
            return {
                "hazard_valid": False,
                "p_hardstop": None,
                "exit_p_threshold": None,
                "error": self._err or "LUT_INVALID",
            }
        return {
            "hazard_valid": True,
            "p_hardstop": float(self._p),
            "exit_p_threshold": float(self._thr),
            "error": "",
        }


class TestInventoryHazardBridge(unittest.TestCase):
    def _pos(self, side="BUY", entry=10_000_000.0, t0=0.0, mfe=0.0):
        return PosState(side=side, entry_price=entry, entry_time=t0, mfe_bp=mfe)

    def test_recovery_protect_hold_lt_10(self):
        st = BridgeState(pos=self._pos())
        lut = _FakeLUT(p=0.95)
        # hold=5, underwater mid
        mid = 10_000_000.0 * (1.0 - 5.0 / 1e4)
        target, reason, plan, audit = decide_tick(
            st, now=5.0, mid=mid, bb=mid - 1, ba=mid + 1, lut=lut
        )
        self.assertEqual(target, 1)
        self.assertEqual(reason, "RECOVERY_PROTECT")
        self.assertIsNone(plan)

    def test_recovery_protect_pnl_positive(self):
        st = BridgeState(pos=self._pos(mfe=3.5))
        lut = _FakeLUT(p=0.95)
        mid = 10_000_000.0 * (1.0 + 3.5 / 1e4)
        target, reason, plan, audit = decide_tick(
            st, now=25.0, mid=mid, bb=mid - 1, ba=mid + 1, lut=lut
        )
        self.assertEqual(target, 1)
        self.assertEqual(reason, "RECOVERY_PROTECT")
        self.assertGreater(audit["current_pnl_bp"], 0.0)

    def test_hazard_unwind_irreversible_target_zero(self):
        st = BridgeState(pos=self._pos())
        lut = _FakeLUT(p=0.78)
        mid = 10_000_000.0 * (1.0 - 4.2 / 1e4)
        target, reason, plan, audit = decide_tick(
            st, now=25.0, mid=mid, bb=mid - 1, ba=mid + 1, lut=lut, force_p=0.78
        )
        self.assertEqual(target, 0)
        self.assertIn("IH_UNWIND", reason)
        self.assertTrue(st.unwind_latched)
        self.assertEqual(st.phase, Phase.UNWIND_CANDIDATE)
        self.assertIsNotNone(plan)
        self.assertEqual(plan.child_order_type, "LIMIT")

    def test_irreversible_no_rehold(self):
        st = BridgeState(pos=self._pos())
        lut = _FakeLUT(p=0.78)
        mid = 10_000_000.0 * (1.0 - 4.2 / 1e4)
        decide_tick(st, now=25.0, mid=mid, bb=mid - 1, ba=mid + 1, lut=lut, force_p=0.78)
        # p drops next tick
        lut2 = _FakeLUT(p=0.10)
        target, reason, plan, audit = decide_tick(
            st, now=26.0, mid=mid, bb=mid - 1, ba=mid + 1, lut=lut2, force_p=0.10
        )
        self.assertEqual(target, 0)
        self.assertEqual(reason, "UNWIND_LATCHED")
        self.assertEqual(st.phase, Phase.UNWIND_CANDIDATE)

    def test_fail_closed_lut_missing(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "no_lut.json"
            lut = DistilledPolicyLUT(missing)
            self.assertFalse(lut.hazard_valid)
            st = BridgeState(pos=self._pos())
            mid = 10_000_000.0
            target, reason, plan, audit = decide_tick(
                st, now=15.0, mid=mid, bb=mid - 1, ba=mid + 1, lut=lut
            )
            self.assertFalse(audit["hazard_valid"])
            self.assertEqual(target, 0)
            self.assertEqual(reason, "FAIL_CLOSED_LUT")
            self.assertTrue(st.unwind_latched)

    def test_fail_closed_lut_corrupt(self):
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "bad.json"
            bad.write_text("{not-json")
            lut = DistilledPolicyLUT(bad)
            self.assertFalse(lut.hazard_valid)
            st = BridgeState(pos=self._pos())
            mid = 10_000_000.0
            target, reason, plan, audit = decide_tick(
                st, now=12.0, mid=mid, bb=mid - 1, ba=mid + 1, lut=lut
            )
            self.assertEqual(target, 0)
            self.assertEqual(reason, "FAIL_CLOSED_LUT")

    def test_never_market_maker_then_cross(self):
        plan_m = build_exec_plan(
            side_exit="SELL", bb=100.0, ba=101.0, p_hardstop=0.70, emergency=False
        )
        self.assertEqual(plan_m.child_order_type, "LIMIT")
        self.assertFalse(plan_m.emergency_cross)
        self.assertEqual(plan_m.maker_wait_s, 2.0)
        self.assertNotEqual(plan_m.child_order_type, "MARKET")

        plan_x = build_exec_plan(
            side_exit="SELL", bb=100.0, ba=101.0, p_hardstop=0.90, emergency=False
        )
        self.assertEqual(plan_x.child_order_type, "LIMIT")
        self.assertTrue(plan_x.emergency_cross)
        self.assertEqual(plan_x.limit_price_ticks, int(100) - 3)

        # Full unwind path must not emit MARKET
        st = BridgeState(pos=self._pos())
        lut = _FakeLUT(p=0.90)
        mid = 10_000_000.0 * (1.0 - 4.2 / 1e4)
        target, reason, plan, audit = decide_tick(
            st, now=25.0, mid=mid, bb=mid - 1, ba=mid + 1, lut=lut, force_p=0.90
        )
        self.assertEqual(target, 0)
        self.assertEqual(plan.child_order_type, "LIMIT")
        self.assertNotIn("MARKET", plan.child_order_type)

    def test_continuation_ev_formula(self):
        # p=0.5, recover=2, tail=3.5 → 0.5*2 - 0.5*3.5 = -0.75
        self.assertAlmostEqual(continuation_ev_bp(0.5, 2.0, 3.5), -0.75)


if __name__ == "__main__":
    unittest.main()

    def test_real_lut_crash_unwinds(self):
        """Calibrated live LUT must exit before -89bp on adverse path."""
        lut = DistilledPolicyLUT()
        self.assertTrue(lut.hazard_valid)
        ps = []
        # probe table max
        for cell in (lut.doc.get("inventory_hazard") or {}).get("table", {}).values():
            ps.append(float(cell.get("p_hardstop") or 0))
        self.assertGreaterEqual(max(ps), 0.65)
        st = BridgeState(pos=self._pos())
        mid = 10_000_000.0 * (1.0 - 5.0 / 1e4)
        target, reason, plan, audit = decide_tick(
            st, now=15.0, mid=mid, bb=mid - 1, ba=mid + 1, lut=lut
        )
        self.assertEqual(target, 0)
        self.assertIn("IH_UNWIND", reason)
        self.assertEqual(plan.child_order_type, "LIMIT")

    def test_real_lut_not_flat_0001(self):
        lut = DistilledPolicyLUT()
        ps = [float(v.get("p_hardstop") or 0) for v in (lut.doc.get("inventory_hazard") or {}).get("table", {}).values()]
        self.assertTrue(ps)
        self.assertNotEqual(len(set(round(p, 4) for p in ps)), 1)
        self.assertGreaterEqual(max(ps), 0.65)

