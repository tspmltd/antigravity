#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_governance_v2_gates.py — Promotion Gate v2 unit tests."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
), "GOVERNANCE_VIOLATION"

from scripts.research.governance_v2_gates import (
    VERDICT_VERIFIED_PASS_V2,
    classify_ledger_pass,
    evaluate_v2_gates,
    make_valid_v2_pass_record,
)


class TestGovernanceV2Gates(unittest.TestCase):
    def test_01_sweet_exec_mid_markout_rejected(self) -> None:
        rec = make_valid_v2_pass_record(exec_model="mid_markout")
        ok, reasons = evaluate_v2_gates(rec)
        self.assertFalse(ok)
        self.assertTrue(any("exec_model" in r or "sweet" in r for r in reasons))
        self.assertEqual(classify_ledger_pass(rec), "REJECTED_BY_CRITIC")

    def test_02_sweet_exec_touch_instant_fill_rejected(self) -> None:
        rec = make_valid_v2_pass_record(exec_model="touch_instant_fill")
        ok, reasons = evaluate_v2_gates(rec)
        self.assertFalse(ok)
        self.assertTrue(any("exec_model" in r or "sweet" in r for r in reasons))

    def test_03_candidate_b_train_pf_rejected(self) -> None:
        """Train PF=0.94 / OOS PF=1.44 (Candidate B type) rejected."""
        rec = make_valid_v2_pass_record(train_pf=0.94, oos_pf=1.44, PF=1.44)
        ok, reasons = evaluate_v2_gates(rec)
        self.assertFalse(ok)
        self.assertTrue(any("train_pf" in r for r in reasons))

    def test_04_wf_3_of_5_rejected(self) -> None:
        """5-Fold WF = 3/5 (Fold-4 skewed) rejected."""
        rec = make_valid_v2_pass_record(
            wf_folds=[
                {"pf": 0.8},
                {"pf": 0.9},
                {"pf": 1.2},
                {"pf": 1.5},
                {"pf": 1.1},
            ]
        )
        ok, reasons = evaluate_v2_gates(rec)
        self.assertFalse(ok)
        self.assertTrue(any("wf_profitable" in r for r in reasons))

    def test_05_plateau_false_rejected(self) -> None:
        rec = make_valid_v2_pass_record(plateau_3x3_pass=False)
        ok, reasons = evaluate_v2_gates(rec)
        self.assertFalse(ok)
        self.assertTrue(any("plateau_3x3_pass" in r for r in reasons))

    def test_06_size_shrink_trick_rejected(self) -> None:
        """Net_Delta_bp>0 but oos_net_bp<0 or oos_pf < control_pf rejected."""
        rec_neg = make_valid_v2_pass_record(oos_net_bp=-1.0, net_delta_bp=5.0)
        ok1, reasons1 = evaluate_v2_gates(rec_neg)
        self.assertFalse(ok1)
        self.assertTrue(any("oos_net_bp" in r for r in reasons1))

        rec_ctrl = make_valid_v2_pass_record(
            oos_pf=1.25,
            PF=1.25,
            control_pf=1.40,
            oos_net_bp=2.0,
        )
        ok2, reasons2 = evaluate_v2_gates(rec_ctrl)
        self.assertFalse(ok2)
        self.assertTrue(any("control_pf" in r for r in reasons2))

    def test_07_multiple_testing_unadjusted_rejected(self) -> None:
        """trials_tested=2000, p=0.04 → Bonferroni fails."""
        rec = make_valid_v2_pass_record(
            trials_tested=2000,
            p_value=0.04,
            adjusted_p_value=None,
        )
        # remove adjusted if factory set it
        rec.pop("adjusted_p_value", None)
        ok, reasons = evaluate_v2_gates(rec)
        self.assertFalse(ok)
        self.assertTrue(any("p*trials" in r or "adjusted_p" in r for r in reasons))

    def test_08_full_v2_pass_verified(self) -> None:
        rec = make_valid_v2_pass_record()
        ok, reasons = evaluate_v2_gates(rec)
        self.assertTrue(ok, msg=str(reasons))
        self.assertEqual(classify_ledger_pass(rec), VERDICT_VERIFIED_PASS_V2)
        rec2 = make_valid_v2_pass_record(verdict=VERDICT_VERIFIED_PASS_V2)
        self.assertEqual(classify_ledger_pass(rec2), VERDICT_VERIFIED_PASS_V2)


if __name__ == "__main__":
    unittest.main()
