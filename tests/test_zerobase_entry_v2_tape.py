#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Smoke tests for zerobase v2 liveparity-tape evaluator. WIRE=NO."""
from __future__ import annotations

import os
import unittest

os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

from scripts.research.eval_zerobase_entry_v2_liveparity_tape import (  # noqa: E402
    FORBIDDEN_PREFIXES,
    Trade,
    oos_pass,
    scorecard,
)


class TestZeroBaseV2(unittest.TestCase):
    def test_forbidden(self) -> None:
        self.assertIn("fwd_", FORBIDDEN_PREFIXES)

    def test_scorecard_leave_top3(self) -> None:
        trades = [
            Trade("x", "BUY", 0, 1, 1.0, 1.0, 10.0, 1.0, "TP"),
            Trade("x", "BUY", 0, 1, 1.0, 1.0, 9.0, 1.0, "TP"),
            Trade("x", "BUY", 0, 1, 1.0, 1.0, 8.0, 1.0, "TP"),
            Trade("x", "BUY", 0, 1, 1.0, 1.0, -1.0, 1.0, "SL"),
        ]
        m = scorecard(trades)
        self.assertEqual(m["N"], 4)
        self.assertAlmostEqual(m["leave_top3_net_bp"], -1.0, places=4)

    def test_oos_pass_rule(self) -> None:
        self.assertFalse(oos_pass({"N": 29, "leave_top3_net_bp": 1.0, "PF": 2.0}))
        self.assertFalse(oos_pass({"N": 30, "leave_top3_net_bp": 0.0, "PF": 2.0}))
        self.assertFalse(oos_pass({"N": 30, "leave_top3_net_bp": 1.0, "PF": 1.2}))
        self.assertTrue(oos_pass({"N": 30, "leave_top3_net_bp": 0.1, "PF": 1.21}))


if __name__ == "__main__":
    unittest.main()
