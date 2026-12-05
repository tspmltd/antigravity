# -*- coding: utf-8 -*-
"""Tests: MS1x2_PROT_MODEL_D pure-add — baseline immutable, causal skew, governance."""
from __future__ import annotations

import inspect
import os
import sys
import unittest
from pathlib import Path

ROOT = Path("/home/azureuser/antigravity")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

from antigravity.quant_pipeline import mm_model_d_policy as md  # noqa: E402
from antigravity.quant_pipeline import run_unified_dryrun_platform as plat  # noqa: E402
from antigravity.quant_pipeline.mm_model_d_policy import ModelDPolicy  # noqa: E402


class TestMmModelDDryrun(unittest.TestCase):
    def test_governance(self) -> None:
        self.assertEqual(plat.WIRE, "NO")
        self.assertEqual(plat.ENFORCE, 0)
        self.assertEqual(plat.LIVE, "OFF")
        self.assertIs(plat.AUTO_APPLY_LIVE, False)
        self.assertEqual(md.WIRE, "NO")
        self.assertEqual(md.ENFORCE, 0)
        self.assertEqual(md.LIVE, "OFF")
        self.assertIs(md.AUTO_APPLY_LIVE, False)

    def test_baseline_in_elite_and_model_d_added(self) -> None:
        elite = list(plat.ELITE_ACTIVE_STRATEGIES)
        self.assertIn("MS1x2_PROT", elite)
        self.assertIn("MS1x2_PROT_MODEL_D", elite)
        self.assertGreaterEqual(elite.count("MS1x2_PROT"), 1)
        # pure-add: MODEL_D present once
        self.assertEqual(elite.count("MS1x2_PROT_MODEL_D"), 1)

    def test_ms1x2_prot_body_not_rewritten_as_model_d(self) -> None:
        src = inspect.getsource(plat.decide_strategy)
        # baseline PROT path still present; MODEL_D is overlay branch
        self.assertIn("MS1x2", src)
        self.assertIn("is_model_d", src)
        # MS1x2 entry tags still exist for baseline inheritance
        self.assertIn("MS1X2_BUY", src)
        self.assertIn("MS1X2_SELL", src)

    def test_causal_rolling_no_future_leak(self) -> None:
        pol = ModelDPolicy(window=50, quantile=0.75, skew_bp=1.5)
        # seed past-only history with low danger
        for v in [1.0] * 25:
            pol._hist.append(v)
        thr_before = pol.threshold_from_past()
        # high danger now — thr must ignore current until after decision
        side, px, suffix, skewed = pol.decide_entry_skew(
            side="BUY",
            px=100.0,
            bb=100.0,
            ba=100.1,
            mid=100.05,
            flow={"cancel_spread": 10.0, "td_2s": 1.0},
            micro_skew_bp=-5.0,
        )
        self.assertTrue(skewed)
        self.assertIn("MODEL_D_SKEW", suffix)
        # history grew by 1; current included only after thr read
        self.assertEqual(len(pol._hist), 26)
        # thr used for decision equals past-only thr
        self.assertAlmostEqual(thr_before, float(pol.last_thr), places=9)

    def test_skew_direction_buy_lower_sell_higher(self) -> None:
        mid = 10_000_000.0
        bb = 9_999_000.0
        ba = 10_001_000.0
        buy_px = md.skew_price_safer("BUY", bb, bb, ba, mid, skew_bp=1.5)
        sell_px = md.skew_price_safer("SELL", ba, bb, ba, mid, skew_bp=1.5)
        self.assertLessEqual(buy_px, bb)
        self.assertGreaterEqual(sell_px, ba)

    def test_model_d_params_locked(self) -> None:
        p = md.model_d_params()
        self.assertEqual(p["rolling_window"], 100.0)
        self.assertEqual(p["quantile"], 0.75)
        self.assertEqual(p["skew_bp"], 1.5)
        self.assertEqual(p["ih_min_hold_sec"], 10.0)
        self.assertEqual(p["ih_min_dd_bp"], 2.0)
        self.assertEqual(p["ih_p_cross"], 0.65)


if __name__ == "__main__":
    unittest.main()
