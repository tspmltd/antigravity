"""ML veto vs 1s adverse scoreboard."""
from __future__ import annotations

import unittest

from antigravity.quant_pipeline.ml_veto_adverse import score_records


class TestMlVetoAdverse(unittest.TestCase):
    def test_true_false_neutral_and_miss(self):
        shadow = [
            {"kind": "predict", "id": "v1", "event": "ML_VETO", "mu_1s_bp": -0.6},
            {"kind": "realized", "id": "v1", "horizon_s": 1, "delta_mid_bp": -0.9},
            {"kind": "predict", "id": "v2", "event": "ML_VETO", "mu_1s_bp": 0.1},
            {"kind": "realized", "id": "v2", "horizon_s": 1, "delta_mid_bp": 0.8},
            {"kind": "predict", "id": "v3", "event": "ML_VETO", "mu_1s_bp": 0.0},
            {"kind": "realized", "id": "v3", "horizon_s": 1, "delta_mid_bp": 0.1},
            {"kind": "predict", "id": "v4", "event": "ML_VETO", "mu_1s_bp": -0.7},
            {"kind": "markout", "id": "f1", "horizon_s": 1, "markout_bp": -1.2, "side": "BUY"},
            {"kind": "markout", "id": "f2", "horizon_s": 1, "markout_bp": 0.9, "side": "BUY"},
        ]
        ledger = [
            {"pnl_bp": -2.6, "action": "CLOSE_LONG"},
            {"pnl_bp": 2.1, "action": "CLOSE_LONG"},
        ]
        s = score_records(shadow, ledger)
        self.assertEqual(s["veto_n"], 4)
        self.assertEqual(s["true_veto_1s"], 1)
        self.assertEqual(s["false_veto_1s"], 1)
        self.assertEqual(s["neutral_veto_1s"], 1)
        self.assertEqual(s["pending_veto"], 1)
        self.assertEqual(s["missed_adverse_1s"], 1)
        self.assertEqual(s["good_pass_1s"], 1)
        self.assertEqual(s["precision_1s"], 0.5)
        self.assertEqual(s["recall_vs_fill_adverse_1s"], 0.5)
        self.assertEqual(s["ledger_adverse_cut"], 1)
        self.assertIn("miss_by_wobi_bin", s)
        self.assertEqual(s["missed_adverse_sell_1s"], 0)
        self.assertEqual(s["fill_markout_buy_n"], 2)

    def test_buy_miss_ignores_sell_and_joins_same_side_posted(self):
        shadow = [
            {
                "kind": "predict",
                "id": "pb",
                "event": "ORDER_POSTED",
                "ts": 1,
                "live_context": "POST_BUY",
                "side": "BUY",
                "wobi": 0.10,
            },
            {
                "kind": "predict",
                "id": "tick",
                "event": "TICK_PERIODIC",
                "ts": 1.5,
                "live_context": "HOLD",
                "wobi": -0.50,
            },
            {
                "kind": "predict",
                "id": "ps",
                "event": "ORDER_POSTED",
                "ts": 2,
                "live_context": "POST_SELL",
                "side": "SELL",
                "wobi": -0.50,
            },
            {"kind": "fill", "id": "f1", "predict_id": "tick", "ts": 3, "side": "BUY"},
            {"kind": "markout", "id": "f1", "horizon_s": 1, "markout_bp": -1.2, "side": "BUY"},
            {"kind": "fill", "id": "f2", "predict_id": "ps", "ts": 4, "side": "SELL"},
            {"kind": "markout", "id": "f2", "horizon_s": 1, "markout_bp": -2.0, "side": "SELL"},
            {"kind": "fill", "id": "f3", "predict_id": "pb", "ts": 5, "side": "BUY"},
            {"kind": "markout", "id": "f3", "horizon_s": 1, "markout_bp": 0.9, "side": "BUY"},
        ]
        s = score_records(shadow)
        self.assertEqual(s["missed_adverse_1s"], 1)
        self.assertEqual(s["missed_adverse_sell_1s"], 1)
        self.assertEqual(s["good_pass_1s"], 1)
        self.assertEqual(s["miss_by_wobi_bin"].get("WEAK_BID"), 1)
        self.assertNotIn("STRONG_ASK", s["miss_by_wobi_bin"])
        self.assertEqual(s["miss_sell_by_wobi_bin"].get("STRONG_ASK"), 1)

    def test_empty(self):
        s = score_records([])
        self.assertEqual(s["veto_n"], 0)
        self.assertIsNone(s["precision_1s"])


if __name__ == "__main__":
    unittest.main()
