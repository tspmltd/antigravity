# -*- coding: utf-8 -*-
"""Tests: M2/ModelD weight normalize, netting scale, OOS causal split, governance."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path("/home/azureuser/antigravity")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

from scripts.research.backtest_m2_plus_model_d import Event  # noqa: E402
from scripts.research import optimize_m2_model_d_weights as opt  # noqa: E402


class TestOptimizeWeights(unittest.TestCase):
    def test_governance(self) -> None:
        self.assertEqual(opt.WIRE, "NO")
        self.assertEqual(opt.ENFORCE, 0)
        self.assertEqual(opt.LIVE, "OFF")
        self.assertIs(opt.AUTO_APPLY_LIVE, False)

    def test_normalize_md1_and_sum2(self) -> None:
        a, b = opt.normalize_pair(2.0, 4.0, mode="md1")
        self.assertAlmostEqual(a, 0.5)
        self.assertAlmostEqual(b, 1.0)
        a2, b2 = opt.normalize_pair(2.0, 4.0, mode="sum2")
        self.assertAlmostEqual(a2 + b2, 2.0)
        self.assertAlmostEqual(a2 / b2, 0.5)

    def test_netting_scales_with_min_weight(self) -> None:
        m2 = [Event("M2", "BUY", 0.0, 100.0, 10.0)]
        md = [Event("MODEL_D", "SELL", 10.0, 50.0, -4.0)]
        _pnls, meta, ev = opt.weighted_portfolio(m2, md, 1.0, 1.0)
        self.assertEqual(meta["Netted_N"], 1)
        self.assertAlmostEqual(meta["netting_credit_bp"], 1.0)
        self.assertAlmostEqual(sum(e.pnl_bp for e in ev), 10.0 - 4.0 + 1.0)

        _pnls2, meta2, ev2 = opt.weighted_portfolio(m2, md, 0.5, 1.0)
        self.assertAlmostEqual(meta2["netting_credit_bp"], 0.5)
        # scaled: 10*0.5 + (-4)*1.0 + 0.5 = 1.5
        self.assertAlmostEqual(sum(e.pnl_bp for e in ev2), 5.0 - 4.0 + 0.5)

    def test_oos_split_causal(self) -> None:
        m2 = [Event("M2", "BUY", float(i), float(i + 1), 1.0) for i in range(10, 30)]
        md = [Event("MODEL_D", "SELL", float(i) + 0.1, float(i + 1), 0.5) for i in range(10, 30)]
        m2_is, md_is, m2_oos, md_oos, cut = opt.time_split(m2, md, 0.60)
        self.assertTrue(m2_is and m2_oos)
        self.assertLess(max(e.entry_ts for e in m2_is + md_is), cut + 1e-9)
        self.assertGreaterEqual(min(e.entry_ts for e in m2_oos + md_oos), cut)


if __name__ == "__main__":
    unittest.main()
