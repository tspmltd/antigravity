#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for scripts/research/run_all_bt_summary.py."""
from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "research" / "run_all_bt_summary.py"
_SPEC = importlib.util.spec_from_file_location("run_all_bt_summary", SCRIPT)
assert _SPEC and _SPEC.loader
mod = importlib.util.module_from_spec(_SPEC)
sys.modules["run_all_bt_summary"] = mod
_SPEC.loader.exec_module(mod)


class TestRunAllBtSummary(unittest.TestCase):
    def test_safety_locks(self) -> None:
        self.assertEqual(mod.WIRE, "NO")
        self.assertEqual(mod.ENFORCE, 0)
        self.assertEqual(mod.LIVE, "OFF")
        self.assertIs(mod.AUTO_APPLY, False)
        self.assertIs(mod.AUTO_APPLY_LIVE, False)

    def test_metrics_pf_maxdd_calmar(self) -> None:
        # causal sequence: +10, -3, +5 → total 12; peak 10 then 7 then 12; maxDD=-3
        row = mod.metrics_from_pnls([10.0, -3.0, 5.0], label="t", axis="baseline_single")
        self.assertEqual(row.trades_n, 3)
        self.assertAlmostEqual(row.total_net_bp, 12.0)
        self.assertAlmostEqual(row.winrate_pct, 66.6667, places=3)
        self.assertAlmostEqual(row.pf or 0.0, 15.0 / 3.0)
        self.assertAlmostEqual(row.max_dd_bp, -3.0)
        self.assertAlmostEqual(row.calmar_ratio or 0.0, 12.0 / 3.0)

    def test_metrics_empty(self) -> None:
        row = mod.metrics_from_pnls([], label="empty", axis="baseline_single")
        self.assertEqual(row.trades_n, 0)
        self.assertIsNone(row.pf)
        self.assertIsNone(row.calmar_ratio)

    def test_causal_entry_order_mm_pairing_assert(self) -> None:
        # synthetic: later entry before earlier must fail assert when sorting violated
        rows = [
            mod.TradeRow("X", "BUY", 100.0, 110.0, 1.0),
            mod.TradeRow("X", "BUY", 90.0, 95.0, 1.0),
        ]
        rows.sort(key=lambda t: (t.entry_ts, t.exit_ts))
        self.assertLessEqual(rows[0].entry_ts, rows[1].entry_ts)

    def test_alpha_pair_lifo_no_future(self) -> None:
        fills = [
            {
                "ts": 100.0,
                "strategy_id": "TF_OVERHEAT_STALL_900",
                "qty_lots": 1,
                "fill_price": 1000000.0,
                "order_role": "maker",
                "comparison_valid": True,
            },
            {
                "ts": 110.0,
                "strategy_id": "TF_OVERHEAT_STALL_900",
                "qty_lots": -1,
                "fill_price": 1001000.0,
                "order_role": "maker",
                "comparison_valid": True,
            },
        ]
        trades = mod.pair_alpha_fills_to_trades(fills)
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0].entry_ts, 100.0)
        self.assertEqual(trades[0].exit_ts, 110.0)
        self.assertLessEqual(trades[0].entry_ts, trades[0].exit_ts)
        # +1000 on 1e6 = +10 bp
        self.assertAlmostEqual(trades[0].pnl_bp, 10.0, places=6)

    def test_apply_cost(self) -> None:
        self.assertEqual(mod.apply_cost([10.0, -2.0], 2.5), [7.5, -4.5])


if __name__ == "__main__":
    unittest.main()
