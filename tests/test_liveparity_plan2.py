#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Plan2 liveparity module unit tests. WIRE=NO."""
import unittest

from antigravity.quant_pipeline.liveparity import (
    CrossExitSlip,
    LatencyBuffer,
    ToxicFillBias,
)


class TestLiveParityPlan2(unittest.TestCase):
    def test_toxic_refuse_and_shift(self):
        bias = ToxicFillBias(adverse_mom_1s_max_bp=0.2, refuse_below_mom_bp=-1.0)
        # BUY with strongly negative mid mom → signed negative → refuse
        d = bias.decide("BUY", mid_mom_1s_bp=-1.5, queue_depleted=True)
        self.assertFalse(d.allow)
        # Mild adverse → shift
        d2 = bias.decide("BUY", mid_mom_1s_bp=-0.5, queue_depleted=True)
        self.assertTrue(d2.allow)
        self.assertLess(d2.fill_px_shift_bp, 0.0)
        px, tag = bias.apply_px_shift("BUY", 10_000_000.0, -0.8)
        self.assertGreater(px, 10_000_000.0)
        self.assertEqual(tag, "ADVERSE_UP")

    def test_cross_exit_slip_families(self):
        slip = CrossExitSlip()
        self.assertAlmostEqual(
            slip.slip_bp("EARLY_CUT (ret=-2.66)"), -1.5804, places=3
        )
        self.assertAlmostEqual(
            slip.slip_bp("IH_HAZARD_EXIT (dd=3.0)"), -1.2877, places=3
        )
        adj = slip.adjust_exit_pnl_bp("EARLY_CUT", -2.5)
        self.assertAlmostEqual(adj, -2.5 + -1.5804, places=3)
        meta = slip.metadata()
        self.assertEqual(meta["version"], "live282_v1")
        self.assertEqual(meta["calibration_n"], 282)

    def test_latency_buffer(self):
        lat = LatencyBuffer(post_ack_sec=0.05, cancel_rtt_sec=0.1)
        lat.enqueue_post(0.0, {"side": "BUY"})
        self.assertEqual(lat.pending_count(), 1)
        self.assertEqual(len(lat.pop_ready(0.01)), 0)
        self.assertEqual(len(lat.pop_ready(0.06)), 1)
        self.assertEqual(lat.pending_count(), 0)


if __name__ == "__main__":
    unittest.main()
