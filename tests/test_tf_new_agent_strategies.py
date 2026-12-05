# -*- coding: utf-8 -*-
"""Tests: AGENT Stage2 TF strategies + tiered sizing gates/normalization."""
from __future__ import annotations

import json
import math
import os
import sys
import unittest
from pathlib import Path

ROOT = Path("/home/azureuser/antigravity")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

from scripts.research.tf_dryrun.strategies import (  # noqa: E402
    AUTO_APPLY_LIVE,
    ENFORCE,
    LIVE,
    TF_STRATEGIES,
    WIRE,
    specs_by_id,
)
from scripts.research.verify_tiered_sizing_positive_edge import (  # noqa: E402
    SIZE_PROBE,
    SIZE_STD,
    SIZE_STRONG,
    apply_sizes,
    assign_raw_size,
    conviction_score,
    fit_thresholds,
    gate,
    roundtrip_cost_bp,
)


class TestTfNewAgentStrategies(unittest.TestCase):
    def test_governance_lock(self) -> None:
        self.assertEqual(WIRE, "NO")
        self.assertEqual(ENFORCE, 0)
        self.assertEqual(LIVE, "OFF")
        self.assertIs(AUTO_APPLY_LIVE, False)

    def test_ten_strategies_include_new_two(self) -> None:
        ids = [s.strategy_id for s in TF_STRATEGIES]
        self.assertEqual(len(ids), 10)
        self.assertEqual(len(set(ids)), 10)
        self.assertIn("TF_TAKER_TREND_VR20_IMB85_120", ids)
        self.assertIn("TF_REGIME_FLOW_1S_600", ids)
        # prior 8 unchanged presence
        for old in (
            "TF_BB_REENTRY_900",
            "TF_BB_REENTRY_1200",
            "TF_OVERHEAT_STALL_900",
            "TF_REGIME_FLOW_600",
            "TF_REGIME_FLOW_900",
            "TF_RSI_STALL_1200",
            "TF_BREAKOUT_FLOW_900",
            "TF_BREAKOUT_FLOW_EV_900",
        ):
            self.assertIn(old, ids)

        t1 = specs_by_id()["TF_TAKER_TREND_VR20_IMB85_120"]
        self.assertEqual(t1.feature, "taker_trend_10s_vr20_imb85_long")
        self.assertEqual(t1.horizon_s, 120)
        self.assertEqual(t1.profile, "maker_patient")

        t2 = specs_by_id()["TF_REGIME_FLOW_1S_600"]
        self.assertEqual(t2.feature, "regime_flow_1s")
        self.assertEqual(t2.horizon_s, 600)
        self.assertEqual(t2.profile, "maker_patient")

    def test_feature_compute_includes_kansan(self) -> None:
        from scripts.research.tf_dryrun.engine import compute_tf_features
        from scripts.research.tape_feature_lab.loaders import TapeChunk
        import numpy as np

        n = 80
        chunk = TapeChunk(
            wall_ms=np.arange(n, dtype=np.int64) * 1000 + 1_700_000_000_000,
            mid=np.full(n, 10_000_000.0),
            bb=np.full(n, 9_999_000.0),
            ba=np.full(n, 10_001_000.0),
            bb_sz=np.full(n, 0.5),
            ba_sz=np.full(n, 0.4),
            spread_bp=np.full(n, 2.0),
            micro_skew_bp=np.zeros(n),
            bid_depth5=np.full(n, 2.0),
            ask_depth5=np.full(n, 1.5),
            print_buy_qty=np.linspace(0.01, 0.5, n),
            print_sell_qty=np.linspace(0.4, 0.01, n),
            print_buy_n=np.ones(n),
            print_sell_n=np.ones(n),
            path="test",
            n=n,
            whale_buy_qty=np.zeros(n),
            whale_sell_qty=np.zeros(n),
            whale_buy_n=np.zeros(n),
            whale_sell_n=np.zeros(n),
            print_notional=np.ones(n),
        )
        feats = compute_tf_features(chunk)
        self.assertIn("taker_trend_10s_vr20_imb85_long", feats)
        self.assertIn("regime_flow_1s", feats)
        self.assertEqual(feats["taker_trend_10s_vr20_imb85_long"].shape[0], n)
        # signal array finite (may be all zeros depending on thresholds — still valid)
        self.assertTrue(np.all(np.isfinite(feats["taker_trend_10s_vr20_imb85_long"])))

    def test_tiered_size_normalization_and_gate(self) -> None:
        rows = []
        for i in range(90):
            rows.append(
                {
                    "side": "BUY",
                    "pnl_bp": 2.0 if i % 3 else -1.0,
                    "spread_bp": 1.0,
                    "wobi_l1": 0.5 if i > 60 else (0.0 if i > 30 else -0.2),
                    "taker_delta": 0.2 if i > 60 else 0.0,
                    "wobi_velocity_1s": 0.01 if i > 60 else 0.0,
                    "log_depth_ratio_l1": 0.2 if i > 60 else 0.0,
                    "entry_ms": 1_000 + i,
                    "source": "TF",
                    "strategy_id": "TF_OVERHEAT_STALL_900",
                }
            )
        q33, q66 = fit_thresholds(rows)
        treat = apply_sizes(rows, q33, q66, normalize=True)
        avg = sum(r["size"] for r in treat) / len(treat)
        self.assertAlmostEqual(avg, 1.0, places=5)
        self.assertTrue(all(r["size"] > 0 for r in treat))
        # raw tiers exist before norm
        raws = {assign_raw_size(conviction_score(r), q33, q66) for r in rows}
        self.assertTrue(raws & {SIZE_PROBE, SIZE_STD, SIZE_STRONG})

        cost = roundtrip_cost_bp(2.0, 1.5)
        self.assertGreater(cost, 0.0)

        ctrl = {"OOS_N": 40, "Net_bp": 10.0, "PF": 1.1, "EV_per_unit_size": 10.0}
        treat_ok = {"OOS_N": 40, "Net_bp": 20.0, "PF": 1.5, "EV_per_unit_size": 18.0}
        self.assertEqual(gate(ctrl, treat_ok), "PASS")
        treat_fail = {"OOS_N": 40, "Net_bp": -1.0, "PF": 1.5, "EV_per_unit_size": 18.0}
        self.assertEqual(gate(ctrl, treat_fail), "FAIL_SHADOW_ONLY")

    def test_pin_untouched(self) -> None:
        rules = ROOT / "data" / "config" / "active_shadow_rules.json"
        doc = json.loads(rules.read_text(encoding="utf-8"))
        pinned = [
            r
            for r in (doc.get("active_rules") or [])
            if isinstance(r, dict)
            and (
                r.get("shadow_lane_pin")
                or str(r.get("rule_id") or "").startswith("ML_INVENTORY_HAZARD")
            )
        ]
        self.assertGreaterEqual(len(pinned), 1)
        self.assertTrue(any("ML_INVENTORY_HAZARD" in str(r.get("rule_id")) for r in pinned))


if __name__ == "__main__":
    unittest.main()
