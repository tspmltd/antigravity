# -*- coding: utf-8 -*-
"""Tests for MM revival OOS BT — leak ban, skew fill logic, friction, governance."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path("/home/azureuser/antigravity")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

from scripts.research import backtest_mm_revival_oos as bt  # noqa: E402
from scripts.research import audit_mm_agent_features as aud  # noqa: E402


class TestMmRevival(unittest.TestCase):
    def test_governance_locks(self) -> None:
        self.assertEqual(bt.WIRE, "NO")
        self.assertEqual(bt.ENFORCE, 0)
        self.assertEqual(bt.LIVE, "OFF")
        self.assertIs(bt.AUTO_APPLY_LIVE, False)
        self.assertIs(bt.AUTO_APPLY, False)
        self.assertEqual(aud.WIRE, "NO")
        self.assertEqual(aud.ENFORCE, 0)
        self.assertEqual(aud.LIVE, "OFF")
        self.assertIs(aud.AUTO_APPLY_LIVE, False)

    def test_leak_feature_names_rejected(self) -> None:
        with self.assertRaises(AssertionError):
            bt.assert_no_leak_feature_names(["spread_bp", "fwd_ret_10s"])
        with self.assertRaises(AssertionError):
            bt.assert_no_leak_feature_names(["mfe_bp"])
        bt.assert_no_leak_feature_names(["cancel_velocity_qty_1s", "depth_imb5"])

    def test_quote_skew_fill_and_miss(self) -> None:
        toxic = bt.Trade(
            strategy="MS1x2_PROT",
            side="BUY",
            entry_ts=1000.0,
            exit_ts=1090.0,
            hold_s=90.0,
            ret_bp=-5.0,
            mfe_bp=1.0,
            mae_bp=6.0,
            entry_tag="MS1X2_BUY",
            liveparity={"toxic_refuse": 2, "toxic_shift": 0},
        )
        clean = bt.Trade(
            strategy="MS1x2_PROT",
            side="BUY",
            entry_ts=2000.0,
            exit_ts=2090.0,
            hold_s=90.0,
            ret_bp=3.0,
            mfe_bp=5.0,
            mae_bp=1.0,
            entry_tag="MS1X2_BUY",
            liveparity={"toxic_refuse": 0, "toxic_shift": 0},
        )
        self.assertTrue(bt.toxic_at_entry(toxic, refuse_thr=1.0))
        self.assertFalse(bt.toxic_at_entry(clean, refuse_thr=1.0))
        pnl_c, filled_c, skewed_c = bt.simulate_quote_skew(clean, refuse_thr=1.0)
        self.assertTrue(filled_c)
        self.assertFalse(skewed_c)
        self.assertAlmostEqual(float(pnl_c), 3.0, places=5)

        # toxic: either miss or improved fill; deterministic for fixed key
        pnl_t, filled_t, skewed_t = bt.simulate_quote_skew(toxic, refuse_thr=1.0)
        self.assertTrue(skewed_t)
        if filled_t:
            self.assertIsNotNone(pnl_t)
            self.assertGreater(float(pnl_t), toxic.ret_bp)  # skew credit
        else:
            self.assertIsNone(pnl_t)

    def test_ih_friction_deduction(self) -> None:
        t = bt.Trade(
            strategy="MS1x2_PROT",
            side="BUY",
            entry_ts=1000.0,
            exit_ts=1100.0,
            hold_s=100.0,
            ret_bp=-8.0,
            mfe_bp=0.5,
            mae_bp=10.0,
            entry_tag="MS1X2_BUY",
            liveparity={},
        )
        pnl, fired = bt.simulate_ih_exit(t, friction_bp=1.0)
        # If hazard fires, friction must be applied relative to path ret
        if fired:
            # pnl == path_ret - 1.0 ⇒ strictly less than raw path without friction bound
            self.assertLess(pnl, 0.0)
        else:
            self.assertAlmostEqual(pnl, -8.0, places=5)

    def test_time_split_ordered(self) -> None:
        trades = [
            bt.Trade("MS1x2_PROT", "BUY", float(i), float(i + 10), 10.0, 1.0, 2.0, 0.5, "", {})
            for i in range(100, 200)
        ]
        train, test = bt.time_split(trades, 0.75)
        self.assertGreaterEqual(len(test), 20)
        self.assertLessEqual(max(t.entry_ts for t in train), min(t.entry_ts for t in test))


if __name__ == "__main__":
    unittest.main()
