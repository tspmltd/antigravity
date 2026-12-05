"""CSR-615 Route B2 — Maker/Taker lane isolation. No LIVE."""
from __future__ import annotations

import ast
import unittest
from pathlib import Path
from unittest.mock import patch

from antigravity.quant_pipeline.tf2bp_exec_lanes import (
    LaneViolation,
    assert_maker_entry_limit,
    assert_taker_market,
)
from antigravity.quant_pipeline import run_micro_live_soak_csr574 as soak
from antigravity.quant_pipeline import run_peg2b_live_trial as peg


class TestRouteB2Lanes(unittest.TestCase):
    def test_taker_refuses_limit(self):
        with self.assertRaises(LaneViolation):
            assert_taker_market("LIMIT")
        self.assertEqual(assert_taker_market("MARKET"), "MARKET")

    def test_maker_entry_refuses_market(self):
        with self.assertRaises(LaneViolation):
            assert_maker_entry_limit("MARKET")
        self.assertEqual(assert_maker_entry_limit("LIMIT"), "LIMIT")

    def test_soak_helper_sends_market_only(self):
        posts = []

        class C:
            def send_order(self, product, side, size, order_type="MARKET"):
                posts.append(order_type)
                return {"child_order_acceptance_id": "x"}

        soak._send_taker_market(C(), "BUY", 0.001)
        self.assertEqual(posts, ["MARKET"])

    def test_soak_refuses_when_peg2b_alive(self):
        with patch.object(soak, "_foreign_runner_pids", return_value=[]), patch.object(
            soak, "_foreign_peg2b_pids", return_value=[999]
        ):
            row = soak.run_tf2bp(
                size=0.001,
                max_trades=0,
                real=False,
                interval=0.01,
                max_runtime_sec=0.01,
                daily_loss_jpy=800,
            )
        self.assertEqual(row.get("stop_reason"), "peg2b_lane_active")
        self.assertFalse(row.get("lock_acquired"))

    def test_soak_does_not_import_peg2b_runner(self):
        src = Path(soak.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        imported = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
        self.assertNotIn("antigravity.quant_pipeline.run_peg2b_live_trial", imported)

    def test_peg2b_entry_is_limit(self):
        src = Path(peg.__file__).read_text(encoding="utf-8")
        self.assertIn('assert_maker_entry_limit("LIMIT")', src)
        self.assertIn('"LIMIT"', src)

    def test_soak_entry_not_limit(self):
        src = Path(soak.__file__).read_text(encoding="utf-8")
        self.assertNotIn('"LIMIT"', src)
        self.assertIn("_send_taker_market", src)


if __name__ == "__main__":
    unittest.main()
