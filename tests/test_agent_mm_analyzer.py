#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for AgentMMAnalyzer (Closed-loop microstructure & loss attribution)."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from antigravity.quant_pipeline.agent_mm_analyzer import AgentMMAnalyzer


class TestAgentMMAnalyzer(unittest.TestCase):
    def setUp(self):
        self.temp_dir = TemporaryDirectory()
        self.analyzer = AgentMMAnalyzer()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_statistics_aggregation_accuracy(self):
        # Create synthetic trade records
        mock_trades = [
            {"lane": "TEST_MM", "ts": 1700000000.0, "ts_jst": "2023-11-15 00:00:00", "hour_jst": 14, "pnl_bp": 3.5, "pnl_jpy": 4.0, "action": "CLOSE_LONG", "side": "BUY", "is_win": True, "is_loss": False, "is_large_loss": False, "is_severe_loss": False},
            {"lane": "TEST_MM", "ts": 1700000010.0, "ts_jst": "2023-11-15 00:00:10", "hour_jst": 14, "pnl_bp": 2.5, "pnl_jpy": 3.0, "action": "COVER_SHORT", "side": "SELL", "is_win": True, "is_loss": False, "is_large_loss": False, "is_severe_loss": False},
            {"lane": "TEST_MM", "ts": 1700000020.0, "ts_jst": "2023-11-15 00:00:20", "hour_jst": 15, "pnl_bp": -12.0, "pnl_jpy": -15.0, "action": "COVER_SHORT", "side": "SELL", "is_win": False, "is_loss": True, "is_large_loss": True, "is_severe_loss": True},
        ]

        stats = self.analyzer.analyze_lane_statistics(mock_trades)
        self.assertIn("TEST_MM", stats)
        t_stat = stats["TEST_MM"]
        self.assertEqual(t_stat["trades"], 3)
        self.assertEqual(t_stat["win_trades"], 2)
        self.assertEqual(t_stat["loss_trades"], 1)
        self.assertAlmostEqual(t_stat["total_pnl_bp"], -6.0)
        self.assertAlmostEqual(t_stat["ev_bp"], -2.0)
        self.assertAlmostEqual(t_stat["win_rate_pct"], 66.7, places=1)
        self.assertEqual(t_stat["max_loss_bp"], -12.0)
        self.assertEqual(t_stat["max_win_bp"], 3.5)

    def test_derive_agent_conclusions(self):
        mock_stats = {
            "WOBIMM2": {"ev_bp": 3.63, "trades": 100, "win_rate_pct": 62.0, "total_pnl_bp": 363.0, "max_loss_bp": -22.0, "profit_factor": 2.5, "hourly_stats": {}},
            "WOBIMM_BENCHMARK": {"ev_bp": 0.65, "trades": 500, "win_rate_pct": 59.0, "total_pnl_bp": 325.0, "max_loss_bp": -108.0, "profit_factor": 0.9, "hourly_stats": {}},
            "WOBIMM_LIVE": {"ev_bp": -1.22, "trades": 300, "win_rate_pct": 50.0, "total_pnl_bp": -366.0, "max_loss_bp": -46.0, "avg_win_bp": 4.2, "avg_loss_bp": -6.7, "profit_factor": 0.6, "hourly_stats": {}},
            "WOBIMM_HONEST": {"ev_bp": 0.57, "trades": 200, "win_rate_pct": 56.0, "total_pnl_bp": 114.0, "max_loss_bp": -35.0, "profit_factor": 1.1, "hourly_stats": {}},
        }

        conclusions = self.analyzer.derive_agent_conclusions(mock_stats)
        self.assertIn("lane_summaries", conclusions)
        self.assertIn("calibrated_parameters", conclusions)
        self.assertEqual(conclusions["calibrated_parameters"]["min_quote_life_sec"], 20.0)
        self.assertEqual(conclusions["calibrated_parameters"]["toxic_wobi_threshold"], 0.25)
        self.assertTrue(len(conclusions["core_insights"]) >= 3)
        self.assertTrue(len(conclusions["prescriptive_directives"]) >= 3)


if __name__ == "__main__":
    unittest.main()
