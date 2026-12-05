#!/usr/bin/env python3
"""Unit tests for TF2B_RVL Dry-Run 4-Lane ANOVA Runner."""
import os
import sys
import time
import unittest
from types import SimpleNamespace
from pathlib import Path

AG = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.run_dryrun_tf2b_rvl import (
    Tf2bRvlDryRun,
    LANE_L0,
    LANE_L1,
    LANE_L2,
    LANE_L3,
    _anova,
)
from antigravity.quant_pipeline.market_shock_sentinel import MarketShockSentinel


class TestTf2bRvl(unittest.TestCase):
    def setUp(self):
        self.runner = Tf2bRvlDryRun(
            symbol="FX_BTC_JPY",
            interval_sec=0.1,
            report_interval_sec=10.0,
            market_source="shared_feeder",
        )
        # Isolate market shock for test
        self.test_shock_file = "/tmp/test_market_shock_state.json"
        if os.path.exists(self.test_shock_file):
            os.remove(self.test_shock_file)
        self.runner.market_shock = MarketShockSentinel(state_file=self.test_shock_file)

    def tearDown(self):
        if os.path.exists(self.test_shock_file):
            os.remove(self.test_shock_file)

    def test_anova_calculation(self):
        res = _anova(l0=-50.0, l1=-30.0, l2=-20.0, l3=-10.0)
        # veto = L1 - L0 = -30 - (-50) = +20
        self.assertEqual(res["veto_bp"], 20.0)
        # sent = L2 - L0 = -20 - (-50) = +30
        self.assertEqual(res["sentinel_bp"], 30.0)
        # total = L3 - L0 = -10 - (-50) = +40
        self.assertEqual(res["total_bp"], 40.0)
        # interaction = L3 - L1 - L2 + L0 = -10 - (-30) - (-20) + (-50) = -10
        self.assertEqual(res["interaction_bp"], -10.0)

    def test_entry_veto_logic(self):
        now = 1700000000.0

        # Normal snap
        snap_normal = SimpleNamespace(
            mid_price=10500000.0,
            best_bid=10499900.0,
            best_ask=10500100.0,
            bid_depth_1=5.0,
            ask_depth_1=5.0,
            total_bid_depth=30.0,
            total_ask_depth=30.0,
            taker_volume_bid=0.5,
            taker_volume_ask=0.5,
            cancel_rate=0.1,
            refill_rate=0.2,
            latency_ms=10.0,
            micro_dev=0.0,
        )

        ok, info = self.runner._rvl_entry_gate(snap_normal, now)
        self.assertTrue(ok)
        self.assertIsNone(info.get("veto_agent"))

        # Vacuum snap (cancel_spike and taker_silent and refill_weak)
        snap_vac = SimpleNamespace(
            mid_price=10500000.0,
            best_bid=10499900.0,
            best_ask=10500100.0,
            bid_depth_1=1.0,
            ask_depth_1=1.0,
            total_bid_depth=10.0,
            total_ask_depth=10.0,
            taker_volume_bid=0.0,
            taker_volume_ask=0.0,
            taker_aggressiveness=0.01,
            cancel_rate=0.60,
            refill_rate=0.05,
            latency_ms=10.0,
            micro_dev=0.0,
        )
        ok_vac, info_vac = self.runner._rvl_entry_gate(snap_vac, now + 1.0)
        self.assertFalse(ok_vac)
        self.assertEqual(info_vac.get("veto_agent"), "vacuum")

    def test_news_shock_veto(self):
        now = 1700000000.0
        self.runner.market_shock.publish_shock("米CPI急変", level="critical", duration_sec=300.0)

        snap = SimpleNamespace(
            mid_price=10500000.0,
            best_bid=10499900.0,
            best_ask=10500100.0,
            bid_depth_1=5.0,
            ask_depth_1=5.0,
            total_bid_depth=30.0,
            total_ask_depth=30.0,
            taker_volume_bid=0.5,
            taker_volume_ask=0.5,
            cancel_rate=0.1,
            refill_rate=0.2,
            latency_ms=10.0,
            micro_dev=0.0,
        )
        ok, info = self.runner._rvl_entry_gate(snap, now)
        self.assertFalse(ok)
        self.assertEqual(info.get("veto_agent"), "news")
        self.assertEqual(info.get("reason"), "米CPI急変")

    def test_enhanced_sentinel_dynamic_exit(self):
        now = 1700000000.0
        sentinel = self.runner.sentinel_l3
        sentinel.on_position_entry(trade_id=1, entry_price=10500000.0, entry_time=now, side="BUY")

        # 1. Normal tick: should not exit
        trig = sentinel.observe_tick(
            current_time=now + 2.0,
            mid_price=10500100.0,
            best_bid=10500050.0,
            best_ask=10500150.0,
            bid_depth_1=5.0,
            ask_depth_1=5.0,
            total_bid_depth=30.0,
            total_ask_depth=30.0,
            taker_volume_bid=0.5,
            taker_volume_ask=0.5,
            refill_rate=0.2,
            cancel_rate=0.1,
            entry_price=10500000.0,
            entry_time=now,
            side="BUY",
            adverse_score=25.0,
            is_vacuum=False,
            vacuum_score=0.2,
            micro_dev=0.0,
            micro_accel=0.0,
        )
        self.assertIsNone(trig)

        # 2. Adverse Spike with loss: should trigger exit
        trig_adv = sentinel.observe_tick(
            current_time=now + 5.0,
            mid_price=10499000.0,  # in loss
            best_bid=10498900.0,
            best_ask=10499100.0,
            bid_depth_1=2.0,
            ask_depth_1=5.0,
            total_bid_depth=15.0,
            total_ask_depth=30.0,
            taker_volume_bid=0.1,
            taker_volume_ask=1.5,
            refill_rate=0.05,
            cancel_rate=0.4,
            entry_price=10500000.0,
            entry_time=now,
            side="BUY",
            adverse_score=82.0,  # SPIKE >= 75
            is_vacuum=False,
            vacuum_score=0.3,
            micro_dev=-15.0,
            micro_accel=-10.0,
        )
        self.assertIsNotNone(trig_adv)
        self.assertEqual(trig_adv.get("trigger_type"), "ADVERSE_SPIKE")

    def test_window_stats(self):
        now = time.time()
        rows = [
            {"ts": now - 1800, "is_win": True, "pnl_bp": 3.0, "pnl_jpy": 300.0},
            {"ts": now - 3500, "is_win": False, "pnl_bp": -1.0, "pnl_jpy": -100.0},
            {"ts": now - 7200, "is_win": True, "pnl_bp": 2.0, "pnl_jpy": 200.0},  # 2h ago
        ]
        # 1h window
        st_1h = Tf2bRvlDryRun._window_stats(rows, 1.0)
        self.assertEqual(st_1h["trades"], 2)
        self.assertEqual(st_1h["pnl_bp"], 2.0)
        self.assertEqual(st_1h["wins"], 1)

        # 24h window
        st_24h = Tf2bRvlDryRun._window_stats(rows, 24.0)
        self.assertEqual(st_24h["trades"], 3)
        self.assertEqual(st_24h["pnl_bp"], 4.0)
        self.assertEqual(st_24h["wins"], 2)


if __name__ == "__main__":
    unittest.main()
