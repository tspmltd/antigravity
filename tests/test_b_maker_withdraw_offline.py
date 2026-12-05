#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for B-Maker withdraw CF. WIRE=NO."""
import unittest

import pandas as pd

from scripts.research.eval_b_maker_withdraw_offline import (
    BMakerParams,
    CROSS_SLIP_BP,
    simulate_b_maker,
)


class TestBMakerWithdraw(unittest.TestCase):
    def test_maker_tp_when_mfe_hits(self):
        row = pd.Series(
            {
                "mfe_bp": 1.2,
                "mae_bp": -0.5,
                "t_to_mfe_sec": 2.0,
                "t_to_mae_sec": 5.0,
                "realized_bp": 0.3,
                "hold_sec": 8.0,
            }
        )
        p = BMakerParams(tp_bp=0.6, withdraw_sec=5.0, tail_bp=-6.0)
        s = simulate_b_maker(row, p)
        self.assertEqual(s.exit_kind, "MAKER_TP")
        self.assertEqual(s.pnl_bp, 0.6)
        self.assertTrue(s.maker_ok)
        self.assertFalse(s.tail_cross)

    def test_tail_cross_with_slip(self):
        row = pd.Series(
            {
                "mfe_bp": 0.1,
                "mae_bp": -7.0,
                "t_to_mfe_sec": 8.0,
                "t_to_mae_sec": 1.0,
                "realized_bp": -7.0,
                "hold_sec": 10.0,
            }
        )
        p = BMakerParams(tp_bp=0.6, withdraw_sec=5.0, tail_bp=-6.0)
        s = simulate_b_maker(row, p)
        self.assertEqual(s.exit_kind, "TAIL_CROSS")
        self.assertAlmostEqual(s.pnl_bp, -6.0 + CROSS_SLIP_BP, places=4)
        self.assertTrue(s.tail_cross)
        self.assertFalse(s.maker_ok)

    def test_maker_withdraw_catches_zero_cross(self):
        # Peak +1.0 at 1s then dump to -0.8 at 6s. WD@3s is still green (~+0.4);
        # flatten@0 fills on the subsequent giveback cross.
        row = pd.Series(
            {
                "mfe_bp": 1.0,
                "mae_bp": -0.8,
                "t_to_mfe_sec": 1.0,
                "t_to_mae_sec": 6.0,
                "realized_bp": -0.5,
                "hold_sec": 12.0,
            }
        )
        p = BMakerParams(tp_bp=1.5, withdraw_sec=3.0, tail_bp=-8.0)
        s = simulate_b_maker(row, p)
        self.assertEqual(s.exit_kind, "MAKER_WD")
        self.assertEqual(s.pnl_bp, 0.0)
        self.assertTrue(s.maker_ok)

    def test_cannot_free_flatten_after_adverse_left(self):
        # Adverse first to -3 by t=1; MFE only +0.1 at t=8. WD at 3s is still
        # underwater — flatten@0 must wait for recovery; chase/-tail apply.
        row = pd.Series(
            {
                "mfe_bp": 0.1,
                "mae_bp": -3.0,
                "t_to_mfe_sec": 8.0,
                "t_to_mae_sec": 1.0,
                "realized_bp": -2.5,
                "hold_sec": 12.0,
            }
        )
        p = BMakerParams(tp_bp=0.8, withdraw_sec=3.0, tail_bp=-8.0)
        s = simulate_b_maker(row, p)
        # Must not claim MAKER_TP; flatten@0 only if recovery crosses 0 after WD
        self.assertNotEqual(s.exit_kind, "MAKER_TP")
        if s.exit_kind == "MAKER_WD":
            self.assertEqual(s.pnl_bp, 0.0)
        else:
            self.assertLessEqual(s.pnl_bp, 0.0)


if __name__ == "__main__":
    unittest.main()
