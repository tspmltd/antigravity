#!/usr/bin/env python3
"""Soft EV scorecard unit checks (no tape)."""
from __future__ import annotations

import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path

_MOD = SourceFileLoader(
    "ms1_soft_ev_scorecard",
    str(Path(__file__).resolve().parents[1] / "scripts/ops/ms1_soft_ev_scorecard.py"),
).load_module()


class TestSoftEvBoundary(unittest.TestCase):
    def test_soft_true(self):
        self.assertTrue(_MOD.soft_ev(0.20, 0.0))
        self.assertTrue(_MOD.soft_ev(0.50, 0.01))

    def test_soft_false(self):
        self.assertFalse(_MOD.soft_ev(0.19, 0.05))
        self.assertFalse(_MOD.soft_ev(0.50, -0.01))

    def test_hard_hysteresis(self):
        self.assertTrue(_MOD.soft_ev(0.25, 0.0))
        self.assertFalse(_MOD.hard_ev(0.25, 0.0))
        self.assertTrue(_MOD.hard_ev(0.25, 0.05))

    def test_break_tag(self):
        self.assertEqual(_MOD.break_tag(0.50, -0.01), "OFI_BREAK")
        self.assertEqual(_MOD.break_tag(0.10, 0.05), "WOBI_BREAK")
        self.assertEqual(_MOD.break_tag(0.10, -0.01), "BOTH")

    def test_exit_help_sign(self):
        mid0, mid1 = 100.0, 99.99
        mk = (mid1 - mid0) / mid0 * 1e4
        help_bp = -mk
        self.assertGreater(help_bp, 0.0)


if __name__ == "__main__":
    unittest.main()
