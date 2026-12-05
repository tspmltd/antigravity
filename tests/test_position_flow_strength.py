"""Unit tests for position-aligned flow strength meter."""
from __future__ import annotations

import unittest

from antigravity.quant_pipeline.position_flow_strength import PositionFlowStrength


class TestPositionFlowStrength(unittest.TestCase):
    def test_long_aligns_buy_taker(self):
        m = PositionFlowStrength()
        m.reset(side="buy", entry_ts=100.0, target_mfe_bp=5.0)
        m.update(
            now=101.0,
            execs=[{"side": "BUY", "size": 0.02}, {"side": "SELL", "size": 0.005}],
            wobi=0.3,
            ofi=0.1,
            unrealized_bp=1.0,
        )
        snap = m.snapshot(now=101.0)
        self.assertGreater(snap["flow_strength"], 0.7)
        self.assertGreater(snap["flow_imbalance"], 0.0)
        self.assertEqual(snap["board_agree_frac"], 1.0)

    def test_window_snap_and_mfe_hit(self):
        m = PositionFlowStrength()
        m.reset(side="buy", entry_ts=0.0, target_mfe_bp=5.0)
        m.update(now=6.0, execs=[{"side": "BUY", "size": 0.01}], wobi=0.2, ofi=0.05, unrealized_bp=6.0)
        self.assertIsNotNone(m.window_snap["t5s"])
        self.assertTrue(m.hit_mfe_target)
        fields = m.close_fields(now=6.0, mfe_bp=6.0)
        self.assertTrue(fields["flow_hit_mfe5"])
        self.assertIn("flow_str_t5s", fields)


if __name__ == "__main__":
    unittest.main()
