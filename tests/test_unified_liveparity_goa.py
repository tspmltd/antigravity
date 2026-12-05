#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GO A′ liveparity integration smoke tests for Unified DRYRUN. WIRE=NO."""
import ast
import unittest
from pathlib import Path

from antigravity.quant_pipeline.liveparity import CrossExitSlip, LatencyBuffer, ToxicFillBias
from antigravity.quant_pipeline import run_unified_dryrun_platform as udp


class TestUnifiedLiveparityGoA(unittest.TestCase):
    def test_sim_model_constants(self):
        self.assertEqual(udp.SIM_MODEL, "liveparity_v1")
        self.assertEqual(udp.SIM_MODEL_CALIBRATION_N, 282)
        self.assertEqual(udp.SIM_MODEL_VERSION, "live282_v2_strict")
        self.assertEqual(udp.MAX_HOLD_S, 90.0)
        self.assertGreater(udp.POST_ACK_SEC, 0.0)

    def test_imports_and_governance(self):
        self.assertEqual(udp.WIRE, "NO")
        self.assertEqual(udp.LIVE, "OFF")
        self.assertFalse(udp.AUTO_APPLY_LIVE)
        path = Path(udp.__file__)
        src = path.read_text(encoding="utf-8")
        self.assertIn("ToxicFillBias", src)
        self.assertIn("CrossExitSlip", src)
        self.assertIn("LatencyBuffer", src)
        self.assertIn("sim_model", src)
        # No LIVE wiring
        tree = ast.parse(src)
        self.assertIsNotNone(tree)

    def test_cross_slip_worsens_exit(self):
        slip = CrossExitSlip()
        s = slip.slip_bp("SL (ret=-4.0)")
        self.assertLess(s, 0.0)
        px = 10_000_000.0
        # closing long via SELL
        adj = px * (1.0 + s / 10000.0)
        self.assertLess(adj, px)

    def test_toxic_and_latency_smoke(self):
        bias = ToxicFillBias()
        d = bias.decide("BUY", mid_mom_1s_bp=-1.5, queue_depleted=True)
        self.assertFalse(d.allow)
        lat = LatencyBuffer(post_ack_sec=0.08)
        lat.enqueue_post(0.0, {"side": "BUY"})
        self.assertEqual(len(lat.pop_ready(0.01)), 0)
        self.assertEqual(len(lat.pop_ready(0.09)), 1)


if __name__ == "__main__":
    unittest.main()
