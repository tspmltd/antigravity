#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for scripts/research/offline_mm_vs_tf_ablation.py."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "research" / "offline_mm_vs_tf_ablation.py"
_SPEC = importlib.util.spec_from_file_location("offline_mm_vs_tf_ablation", SCRIPT)
assert _SPEC and _SPEC.loader
mod = importlib.util.module_from_spec(_SPEC)
sys.modules["offline_mm_vs_tf_ablation"] = mod
_SPEC.loader.exec_module(mod)


class TestOfflineMmVsTfAblation(unittest.TestCase):
    def test_safety_locks(self) -> None:
        self.assertEqual(mod.WIRE, "NO")
        self.assertEqual(mod.ENFORCE, 0)
        self.assertEqual(mod.LIVE, "OFF")
        self.assertIs(mod.AUTO_APPLY, False)
        self.assertIs(mod.AUTO_APPLY_LIVE, False)

    def test_metrics_pf_maxdd_calmar_hard_stop(self) -> None:
        trades = [
            mod.Trade("MM", 1.0, 2.0, 10.0, 1.0, is_hard_stop=False),
            mod.Trade("MM", 2.0, 3.0, -4.0, 0.5, is_hard_stop=True, reason="HARD_STOP"),
            mod.Trade("MM", 3.0, 4.0, 6.0, 2.0, is_hard_stop=False),
        ]
        # causal entry order
        self.assertLessEqual(trades[0].entry_ts, trades[1].entry_ts)
        m = mod.metrics_from_trades(trades, arm_id="T", label="t")
        self.assertEqual(m.trades_n, 3)
        self.assertAlmostEqual(m.total_net_bp, 12.0)
        self.assertEqual(m.hard_stop_n, 1)
        self.assertAlmostEqual(m.pf or 0.0, 16.0 / 4.0)
        self.assertAlmostEqual(m.max_dd_bp, -4.0)
        self.assertAlmostEqual(m.calmar or 0.0, 12.0 / 4.0)
        self.assertAlmostEqual(m.friction_delta_bp, -2.5 * 3)

    def test_filter_causal_asof_only(self) -> None:
        trades = [
            mod.Trade("MM", 10.0, 11.0, -1.0, 0.5, is_hard_stop=True, reason="HARD_STOP x"),
            mod.Trade("MM", 12.0, 20.0, 2.0, 8.0, is_hard_stop=False),
        ]
        kept = mod.filter_trades(
            trades, lambda t: not (t.is_hard_stop and t.hold_sec < 3.0)
        )
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0].entry_ts, 12.0)

    def test_empty_metrics(self) -> None:
        m = mod.metrics_from_trades([], arm_id="E", label="empty")
        self.assertEqual(m.trades_n, 0)
        self.assertIsNone(m.pf)
        self.assertEqual(m.hard_stop_n, 0)


if __name__ == "__main__":
    unittest.main()
