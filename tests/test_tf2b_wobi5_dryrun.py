"""TF2B_WOBI5 paper — TF series, not MM. No venue POST."""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from antigravity.quant_pipeline.run_dryrun_tf2b_wobi3 import TF2BWobi3DryRun
from antigravity.quant_pipeline.run_dryrun_tf2b_wobi5 import TF2BWobi5DryRun
from antigravity.quant_pipeline.tf2b_discord import TF2B_DISCORD_WEBHOOK_URL
from antigravity.quant_pipeline.mm_discord import MM_DISCORD_WEBHOOK_URL


class TestTf2bWobi5DryRun(unittest.TestCase):
    def setUp(self):
        self.dry = TF2BWobi5DryRun(market_source="shared_feeder")

    def test_is_tf_series_not_mm(self):
        self.assertEqual(self.dry.LANE_NAME, "TF2B_WOBI5")
        self.assertEqual(self.dry.ENTRY_POLICY, "wobi5")
        self.assertEqual(self.dry.lane_name, "TF2B_WOBI5")
        self.assertTrue(str(self.dry.state_path).endswith("dryrun_tf2b_wobi5_state.json"))
        self.assertTrue(str(self.dry.ledger_path).endswith("tf2b_wobi5_dryrun/paired_ledger.jsonl"))
        self.assertNotEqual(TF2B_DISCORD_WEBHOOK_URL, MM_DISCORD_WEBHOOK_URL)

    def test_post_tick_tight_gate_rejects_nonpositive_ofi(self):
        m = {
            "spread_bp": 1.2,
            "wobi": 0.40,
            "z_score": 0.50,
            "recent_ofi": 0.0,
            "d_wobi_dt": 0.0,
            "ask_depletion_vel": 0.40,
            "micro_dev_bp": 0.0,
        }
        plan = self.dry.plan_wobi3_post_tick({"action": "buy"}, now=10.0, m=m)
        self.assertEqual(plan["intent"], "HOLD")
        self.assertIn("ADVERSE_FLOW", plan["reason"])

    def test_post_tick_accepts_live_fit_slice(self):
        m = {
            "spread_bp": 1.2,
            "wobi": 0.40,
            "z_score": 0.50,
            "recent_ofi": 0.20,
            "d_wobi_dt": 0.0,
            "ask_depletion_vel": 0.0,
            "micro_dev_bp": 0.0,
        }
        plan = self.dry.plan_wobi3_post_tick({"action": "buy"}, now=10.0, m=m)
        self.assertEqual(plan["intent"], "ENTER")
        self.assertEqual(plan["side"], "buy")

    def test_metrics_and_discord_are_tf2b(self):
        m = self.dry.metrics()
        self.assertEqual(m["model"], "TF2B_WOBI5")
        self.assertEqual(m["series"], "TF2B")
        self.assertEqual(m["wire"], "NO")
        self.assertEqual(m["fill"], "BOARD_IMITATION")
        self.assertIn("TF2B_WOBI5", m)
        payload = self.dry.discord_payload("start")
        self.assertEqual(payload["username"], "TF2B_WOBI5 Reporter")
        self.assertIn("TF2B_WOBI5", payload["embeds"][0]["title"])
        self.assertIn("TFシリーズ", payload["embeds"][0]["description"])

    def test_pressure_flip_armed_on_wobi5(self):
        self.dry.wobi3.position_side = "buy"
        self.dry.wobi3.entry_price = 100.0
        self.dry.wobi3.entry_time = 1.0
        self.dry.wobi3_trailing.entry_price = 100.0
        snap = SimpleNamespace(mid_price=100.0, best_bid=99.0, best_ask=101.0)
        m = {
            "wobi": -0.10,
            "recent_ofi": -0.05,
            "z_score": 0.0,
            "micro_dev_bp": 0.0,
            "d_wobi_dt": 0.0,
            "ask_depletion_vel": 0.0,
            "spread_bp": 1.0,
            "mid_price": 100.0,
        }
        should, tag, _px, reason = self.dry._eval_wobi3_dynamic_exit(100.0, [], [], m, now=2.0)
        self.assertTrue(should)
        self.assertEqual(tag, "ADVERSE_CUT")
        self.assertIn("PRESSURE_FLIP", reason)
        self.assertIsNotNone(snap)

    def _metrics(self):
        return {
            "spread_bp": 1.2,
            "wobi": 0.40,
            "z_score": 0.50,
            "recent_ofi": 0.20,
            "d_wobi_dt": 0.0,
            "ask_depletion_vel": 0.0,
            "micro_dev_bp": 0.0,
            "mid_price": 100.0,
            "best_bid": 99.0,
            "best_ask": 101.0,
        }

    def test_wobi5_enter_posts_without_fill(self):
        snap = SimpleNamespace(mid_price=100.0, best_bid=99.0, best_ask=101.0)
        m = self._metrics()
        bids = [{"price": 99.0, "size": 0.5}]
        asks = [{"price": 101.0, "size": 0.1}]
        with patch.object(self.dry, "_extract_metrics", return_value=m), patch.object(
            self.dry, "_read_latest_depth", return_value=(bids, asks)
        ), patch.object(self.dry, "_poll_board_execs", return_value=[]), patch.object(
            self.dry, "plan_wobi3_pre_tick", return_value={"intent": "ENTER", "side": "buy", "reason": "TEST"}
        ):
            self.dry._tick_pair(snap, now=10.0)
        self.assertEqual(self.dry.quote_side, "buy")
        self.assertEqual(self.dry.quote_px, 99.0)
        self.assertGreater(self.dry.board_posts, 0)
        self.assertEqual(self.dry.board_fills, 0)
        self.assertIsNone(self.dry.wobi3.position_side)

    def test_wobi5_board_trade_fills_resting_bid(self):
        snap = SimpleNamespace(mid_price=100.0, best_bid=99.0, best_ask=101.0)
        m = self._metrics()
        bids = [{"price": 99.0, "size": 0.5}]
        asks = [{"price": 101.0, "size": 0.1}]
        with patch.object(self.dry, "_extract_metrics", return_value=m), patch.object(
            self.dry, "_read_latest_depth", return_value=(bids, asks)
        ), patch.object(self.dry, "_poll_board_execs", return_value=[]), patch.object(
            self.dry, "plan_wobi3_pre_tick", return_value={"intent": "ENTER", "side": "buy", "reason": "TEST"}
        ):
            self.dry._tick_pair(snap, now=10.0)
        dumps = [{"side": "SELL", "price": 99.0, "size": 0.02}]
        with patch.object(self.dry, "_extract_metrics", return_value=m), patch.object(
            self.dry, "_read_latest_depth", return_value=(bids, asks)
        ), patch.object(self.dry, "_poll_board_execs", return_value=dumps), patch.object(
            self.dry, "plan_wobi3_pre_tick", return_value={"intent": "HOLD", "reason": "NO_AUTONOMOUS"}
        ), patch.object(self.dry.wobi3, "on_tick", return_value={"action": "hold"}):
            self.dry._tick_pair(snap, now=11.0)
        self.assertIsNone(self.dry.quote_side)
        self.assertGreaterEqual(self.dry.board_fills, 1)
        self.assertEqual(self.dry.wobi3.position_side, "buy")

    def test_wobi3_lane_uses_board_imitation(self):
        dry = TF2BWobi3DryRun(market_source="shared_feeder")
        self.assertEqual(dry.metrics()["fill"], "BOARD_IMITATION")
        snap = SimpleNamespace(mid_price=100.0, best_bid=99.0, best_ask=101.0)
        m = self._metrics()
        bids = [{"price": 99.0, "size": 0.5}]
        asks = [{"price": 101.0, "size": 0.1}]
        with patch.object(dry, "_extract_metrics", return_value=m), patch.object(
            dry, "_read_latest_depth", return_value=(bids, asks)
        ), patch.object(dry, "_poll_board_execs", return_value=[]), patch.object(
            dry, "plan_wobi3_pre_tick", return_value={"intent": "ENTER", "side": "buy", "reason": "TEST"}
        ):
            dry._tick_wobi3_maker(snap, 10.0, m, bids, asks, dry._tf2bp_common(snap, m, 10.0))
        self.assertEqual(dry.quote_side, "buy")
        self.assertIsNone(dry.wobi3.position_side)


if __name__ == "__main__":
    unittest.main()
