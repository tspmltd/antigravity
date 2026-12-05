# -*- coding: utf-8 -*-
"""Tests for Model D v2 OOS — as-of causality, signed direction, v1 lock, governance."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path("/home/azureuser/antigravity")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

from scripts.research.backtest_model_d_v2_oos import (  # noqa: E402
    AUTO_APPLY_LIVE,
    ENFORCE,
    LIVE,
    WIRE,
    FeatRow,
    GateDef,
    Top5Spec,
    asof_feat,
    assert_no_leak_feature_names,
    eval_spec_score,
    gate_v2,
    side_sign,
)
from scripts.research.backtest_mm_revival_oos import Trade  # noqa: E402


class TestModelDV2OOS(unittest.TestCase):
    def test_governance(self) -> None:
        self.assertEqual(WIRE, "NO")
        self.assertEqual(ENFORCE, 0)
        self.assertEqual(LIVE, "OFF")
        self.assertIs(AUTO_APPLY_LIVE, False)

    def test_asof_strict_past(self) -> None:
        rows = [
            FeatRow(10.0, 0.5, 0.001, 12.0, -0.3, 85.0),
            FeatRow(20.0, 0.6, 0.002, 15.0, -0.4, 90.0),
        ]
        ts = [r.ts for r in rows]
        hit = asof_feat(20.0, ts, rows)
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit.ts, 10.0)
        self.assertLess(hit.ts, 20.0)
        self.assertIsNone(asof_feat(5.0, ts, rows))

    def test_signed_direction_and_side(self) -> None:
        spec = Top5Spec(
            feature_id="auto_whale_imb_60s_gt__rvol_60s_gt_signed_cdA",
            gates=[
                GateDef("whale_imb_60s", "gt", 0.4),
                GateDef("rvol_60s", "gt", 0.0008),
            ],
            direction="signed",
        )
        feats_ok = {
            "whale_imb_60s": 0.5,
            "rvol_60s": 0.001,
            "vwap_dev_1m": 0.0,
            "depth_imb5": 0.0,
            "rsi": 50.0,
        }
        self.assertEqual(eval_spec_score(spec, feats_ok), 1.0)
        feats_fail = dict(feats_ok, whale_imb_60s=0.1)
        self.assertEqual(eval_spec_score(spec, feats_fail), 0.0)
        self.assertEqual(side_sign("BUY"), 1)
        self.assertEqual(side_sign("SELL"), -1)
        # BUY + long fire => align > 0; SELL + long fire => align < 0
        self.assertGreater(1.0 * side_sign("BUY"), 0)
        self.assertLess(1.0 * side_sign("SELL"), 0)

    def test_leak_guard(self) -> None:
        with self.assertRaises(AssertionError):
            assert_no_leak_feature_names(["fwd_ret_1s"])
        assert_no_leak_feature_names(["whale_imb_60s", "depth_imb5"])

    def test_v1_gate_and_keep(self) -> None:
        v1 = {"N": 80, "Total_Net_bp": 100.0, "PF": 1.60, "MaxDD_bp": -40.0}
        worse = {"N": 80, "Total_Net_bp": 90.0, "PF": 1.70, "MaxDD_bp": -30.0}
        self.assertEqual(gate_v2(worse, v1), "KEEP_V1_ONLY")
        better = {"N": 80, "Total_Net_bp": 110.0, "PF": 1.70, "MaxDD_bp": -30.0}
        self.assertEqual(gate_v2(better, v1), "PASS_V2")
        short = {"N": 20, "Total_Net_bp": 200.0, "PF": 2.0, "MaxDD_bp": -10.0}
        self.assertEqual(gate_v2(short, v1), "NEED_MORE_DATA")

    def test_v1_invariant_skew_const(self) -> None:
        from scripts.research import backtest_model_d_v2_oos as m

        self.assertEqual(m.SKEW_BP_V1, 1.5)
        self.assertEqual(m.FOCUS, "MS1x2_PROT")


if __name__ == "__main__":
    unittest.main()
