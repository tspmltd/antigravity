#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_adverse_veto_gate.py — CSR-539 Adverse Risk Veto unit tests."""
from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

VENV_SITE = ROOT / "venv" / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
if VENV_SITE.exists() and str(VENV_SITE) not in sys.path:
    sys.path.insert(0, str(VENV_SITE))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

from antigravity.quant_pipeline.agents.adverse_veto_gate import AdverseVetoGate
from antigravity.quant_pipeline.council.research_review_board import ResearchReviewBoard


class TestAdverseVetoGate(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = AdverseVetoGate()

    def test_safe_score_20(self) -> None:
        out = self.gate.evaluate(20.0, profile="INVENTORY_MM", side="BUY")
        self.assertEqual(out["level"], "ADVERSE_SAFE")
        self.assertFalse(out["veto"])
        self.assertEqual(out["lot_multiplier"], 1.0)
        self.assertEqual(out["agent"], "adverse_csr539")
        self.assertEqual(out["wire"], "NO")
        self.assertEqual(out["enforce"], 0)
        self.assertEqual(out["side_passthrough"], "BUY")
        self.assertFalse(out["direction_modified"])

    def test_warn_inventory_vs_scalp(self) -> None:
        inv = self.gate.evaluate(52.0, profile="INVENTORY_MM", side="SELL")
        self.assertEqual(inv["level"], "ADVERSE_WARN")
        self.assertFalse(inv["veto"])
        self.assertEqual(inv["lot_multiplier"], 0.5)
        self.assertEqual(inv["side_passthrough"], "SELL")

        scalp = self.gate.evaluate(52.0, profile="SCALP", side="SELL")
        self.assertEqual(scalp["level"], "ADVERSE_WARN")
        self.assertFalse(scalp["veto"])
        self.assertEqual(scalp["lot_multiplier"], 1.0)
        self.assertEqual(scalp["side_passthrough"], "SELL")
        self.assertFalse(scalp["direction_modified"])

    def test_veto_score_68(self) -> None:
        out = self.gate.evaluate(68.0, profile="INVENTORY_MM", side="BUY")
        self.assertEqual(out["level"], "ADVERSE_VETO")
        self.assertTrue(out["veto"])
        self.assertEqual(out["lot_multiplier"], 0.0)
        self.assertEqual(out["side_passthrough"], "BUY")
        self.assertFalse(out["direction_modified"])

    def test_none_and_default30_passthrough(self) -> None:
        none_out = self.gate.evaluate(None, profile="INVENTORY_MM", side="BUY")
        self.assertEqual(none_out["level"], "ADVERSE_UNKNOWN")
        self.assertFalse(none_out["veto"])
        self.assertEqual(none_out["lot_multiplier"], 1.0)

        d30 = self.gate.evaluate(30.0, profile="SCALP", side="SELL")
        self.assertEqual(d30["level"], "ADVERSE_UNKNOWN")
        self.assertFalse(d30["veto"])
        self.assertEqual(d30["lot_multiplier"], 1.0)

        nan_out = self.gate.evaluate(float("nan"), profile="INVENTORY_MM")
        self.assertEqual(nan_out["level"], "ADVERSE_UNKNOWN")
        self.assertFalse(nan_out["veto"])

    def test_direction_never_rewritten(self) -> None:
        for side in ("BUY", "SELL", "buy", "sell", None):
            for score in (20.0, 52.0, 68.0, None, 30.0):
                out = self.gate.evaluate(score, profile="INVENTORY_MM", side=side)
                self.assertEqual(out["side_passthrough"], side)
                self.assertFalse(out["direction_modified"])
                self.assertNotIn("direction", out)
                self.assertNotIn("action", out)

    def test_council_board_slot_veto_override(self) -> None:
        board = ResearchReviewBoard(audit_dir="/tmp")
        slot = board.evaluate_adverse_shadow_slot(68.0, profile="SCALP", side="BUY")
        self.assertEqual(slot["shadow_action"], "HOLD (VETOED_BY_ADVERSE_CSR539)")
        self.assertFalse(slot["direction_modified"])
        self.assertEqual(slot["gate"]["side_passthrough"], "BUY")


if __name__ == "__main__":
    unittest.main()
