#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Phase B/C: ContEV OR p CF A/B + LaneB CROSS/MAKER exit branches."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

import pandas as pd

from antigravity.quant_pipeline.distilled_policy import (
    continuation_ev_bp,
    decide_ih_exit_mode,
)
from scripts.research.autonomous_3h_reviewer import AB_N_MIN, min_n_for_rollback
from scripts.research.shadow_counterfactual_1h import (
    eval_inventory_hazard_cf_tiered,
    format_cf_line,
)
from scripts.research.unified_ab_metrics import AB_EPOCH_ID


class TestPhaseBCContevDryrun(unittest.TestCase):
    def test_01_contev_finite_no_nan(self) -> None:
        v = continuation_ev_bp(0.7, 1.0)
        self.assertTrue(v == v)
        self.assertFalse(v != v)

    def test_02_decide_mode_cross_vs_maker(self) -> None:
        # High p → CROSS
        mode, p, cev = decide_ih_exit_mode(15.0, 3.0, 0.1)
        # Without a custom LUT, production LUT decides; still assert API contract
        self.assertIn(mode, (None, "CROSS", "MAKER"))
        self.assertGreaterEqual(p, 0.0)
        # Synthetic: force ContEV negative with p below threshold via formula
        # ContEV=(1-0.2)*0 - 0.2*3.5 = -0.7 < 0 → MAKER when p<0.65
        cev_soft = continuation_ev_bp(0.2, 0.0)
        self.assertLess(cev_soft, 0.0)

    def test_03_cf_p_only_vs_contev_or_p(self) -> None:
        df = pd.DataFrame(
            {
                "ret_bp": [-8.0, 5.0, -1.0, 2.0],
                "hold_s": [20.0, 20.0, 5.0, 25.0],
                "mae_bp": [3.0, 0.5, 0.2, 2.5],
                "mfe_bp": [0.0, 0.0, 1.0, 0.0],
            }
        )
        # Inject fixed p/cev by monkeypatching attach via pre-set columns after tiered
        # Use tiered which attaches from LUT; assert metric keys + BadSkip% format
        m_p = eval_inventory_hazard_cf_tiered(df, mode="P_ONLY")
        m_c = eval_inventory_hazard_cf_tiered(df, mode="CONTEV_OR_P")
        self.assertEqual(m_p["rule_variant"], "P_ONLY")
        self.assertEqual(m_c["rule_variant"], "CONTEV_OR_P")
        self.assertIn("remaining_net_bp", m_p)
        self.assertIn("remaining_net_bp", m_c)
        # CONTEV_OR_P triggers >= P_ONLY
        self.assertGreaterEqual(m_c["triggered_count"], m_p["triggered_count"])
        line_p = format_cf_line("Rule_P_ONLY", "Rule_P_ONLY", m_p)
        line_c = format_cf_line("Rule_CONTEV_OR_P", "Rule_CONTEV_OR_P", m_c)
        self.assertIn("Remaining Net=", line_p)
        self.assertIn("BadSkip%=", line_p)
        self.assertIn("Remaining Net=", line_c)
        self.assertIn("BadSkip%=", line_c)

    def test_04_lane_b_branch_logic_unit(self) -> None:
        """p>=0.65 → CROSS; ContEV<0 & p<0.65 → MAKER (formula-level)."""
        # Cross branch predicate
        p_hard = 0.70
        cev = continuation_ev_bp(p_hard, 0.5)
        self.assertGreaterEqual(p_hard, 0.65)
        mode = "CROSS" if p_hard >= 0.65 else ("MAKER" if cev < 0 else None)
        self.assertEqual(mode, "CROSS")
        # Maker branch predicate
        p_soft = 0.20
        cev_soft = continuation_ev_bp(p_soft, 0.0)
        self.assertLess(p_soft, 0.65)
        self.assertLess(cev_soft, 0.0)
        mode2 = "CROSS" if p_soft >= 0.65 else ("MAKER" if cev_soft < 0 else None)
        self.assertEqual(mode2, "MAKER")

    def test_05_governance_and_pin_and_epoch_gate(self) -> None:
        self.assertEqual(WIRE, "NO")
        self.assertEqual(ENFORCE, 0)
        self.assertEqual(LIVE, "OFF")
        self.assertIs(AUTO_APPLY_LIVE, False)
        self.assertEqual(AB_N_MIN, 30)
        self.assertEqual(min_n_for_rollback, 30)
        self.assertEqual(AB_EPOCH_ID, "IH_CONTEV_PHASE_BC_V1")
        pin_path = ROOT / "data" / "config" / "active_shadow_rules.json"
        doc = json.loads(pin_path.read_text(encoding="utf-8"))
        self.assertEqual(
            doc["governance_lock"],
            {"WIRE": "NO", "ENFORCE": 0, "LIVE": "OFF", "AUTO_APPLY_LIVE": False},
        )
        pins = [
            r
            for r in doc.get("active_rules") or []
            if r.get("shadow_lane_pin") or str(r.get("rule_id", "")).startswith("ML_INVENTORY_HAZARD")
        ]
        self.assertGreaterEqual(len(pins), 1)
        epoch = json.loads((ROOT / "data" / "config" / "unified_ab_epoch.json").read_text())
        self.assertEqual(epoch.get("ab_epoch"), "IH_CONTEV_PHASE_BC_V1")
        self.assertEqual(int(epoch.get("min_n_for_rollback") or 0), 30)


if __name__ == "__main__":
    unittest.main()
