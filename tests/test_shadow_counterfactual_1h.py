#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests: SHADOW 1h counterfactual Saved-bp / BadSkip."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

from scripts.research.shadow_counterfactual_1h import (  # noqa: E402
    attach_p_hardstop_from_lut,
    eval_entry_veto_cf,
    eval_inventory_hazard_cf,
    evaluate_rule_on_window,
    format_cf_line,
)


class TestShadowCounterfactual1h(unittest.TestCase):
    def test_entry_veto_saved_and_badskip(self) -> None:
        # 2 losers blocked (+saved), 1 winner blocked (bad skip)
        df = pd.DataFrame(
            {
                "ret_bp": [-5.0, -3.0, 4.0, 1.0],
                "toxic": [1.0, 1.0, 1.0, 0.0],
            }
        )
        conds = [{"feature": "toxic", "op": ">=", "threshold": 1.0}]
        m = eval_entry_veto_cf(df, conds)
        self.assertEqual(m["blocked_count"], 3)
        self.assertEqual(m["bad_skip_count"], 1)  # +4bp winner blocked
        self.assertAlmostEqual(m["blocked_actual_pnl_bp"], -4.0, places=4)
        self.assertAlmostEqual(m["saved_bp"], 4.0, places=4)
        # window total = -5-3+4+1 = -3; remaining after veto = only +1 kept
        self.assertAlmostEqual(m["remaining_net_bp"], 1.0, places=4)
        self.assertAlmostEqual(m["window_total_pnl_bp"], -3.0, places=4)

    def test_inventory_hazard_early_exit_delta(self) -> None:
        # Effective exit = virtual(-2) + force_cross(-1.5) = -3.5
        # Triggered: actual -10 → delta +6.5; actual +5 → delta -8.5
        from scripts.research.shadow_counterfactual_1h import FORCE_CROSS_SLIP_BP

        df = pd.DataFrame(
            {
                "ret_bp": [-10.0, 5.0, -1.0],
                "hold_s": [20.0, 20.0, 5.0],
                "mae_bp": [3.0, 3.0, 0.5],
                "mfe_bp": [0.2, 0.2, 1.0],
                "hold_sec": [20.0, 20.0, 5.0],
                "drawdown_bp": [3.0, 3.0, 0.5],
                "mfe_recovery_bp": [0.2, 0.2, 1.0],
            }
        )
        conds = [
            {"feature": "hold_sec", "op": ">=", "threshold": 15.0},
            {"feature": "drawdown_bp", "op": ">=", "threshold": 2.0},
            {"feature": "mfe_recovery_bp", "op": "<=", "threshold": 0.5},
        ]
        m = eval_inventory_hazard_cf(df, conds, virtual_exit_bp=-2.0)
        self.assertEqual(m["triggered_count"], 2)
        eff = -2.0 + float(FORCE_CROSS_SLIP_BP)
        self.assertAlmostEqual(m["effective_exit_bp"], eff, places=4)
        self.assertAlmostEqual(
            m["saved_bp"], (eff - (-10.0)) + (eff - 5.0), places=4
        )
        self.assertEqual(m["bad_skip_count"], 1)
        # window=-6; remaining = window + saved
        self.assertAlmostEqual(m["remaining_net_bp"], -6.0 + m["saved_bp"], places=4)
        line = format_cf_line("InventoryHazard", "ML_INVENTORY_HAZARD_X", m)
        self.assertIn("UNIFIED_CF", line)
        self.assertIn("Trig=2件", line)
        self.assertIn("BadSkip%=50.0% (n=2)", line)
        self.assertIn("Remaining Net=", line)
        self.assertIn("Saved=", line)
        # Saved alone without Remaining/BadSkip% is forbidden shape
        self.assertIn("Remaining Net=", line)
        self.assertIn("BadSkip%=", line)

    def test_p_hardstop_attached_no_feat_gap(self) -> None:
        """InventoryHazard rules conditioning on p_hardstop must not feat_gap."""
        df = pd.DataFrame(
            {
                "ret_bp": [-8.0, -1.0],
                "hold_s": [20.0, 5.0],
                "mae_bp": [3.0, 0.2],
                "mfe_bp": [0.1, 1.0],
            }
        )
        enriched = attach_p_hardstop_from_lut(df)
        self.assertIn("p_hardstop", enriched.columns)
        self.assertFalse(enriched["p_hardstop"].isna().all())
        rule = {
            "rule_id": "ML_INVENTORY_HAZARD_TEST",
            "conditions": [
                {"feature": "hold_sec", "op": ">=", "threshold": 10.0},
                {"feature": "p_hardstop", "op": ">=", "threshold": 0.0},
            ],
        }
        m = evaluate_rule_on_window(rule, df)
        self.assertNotIn("p_hardstop", m.get("missing_features") or [])
        line = format_cf_line("InventoryHazard", rule["rule_id"], m)
        self.assertNotIn("feat_gap=p_hardstop", line)


if __name__ == "__main__":
    unittest.main()
