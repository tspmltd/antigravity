#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_live_ev_research_agent.py — Unit tests for Live EV Research Agent (5th Agent).

Governance: WIRE=NO / ENFORCE=0 / LIVE=OFF / AUTO_APPLY_LIVE=False
"""
import ast
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd

from scripts.research.live_ev_research_agent import (
    CLEAN_INPUT_FEATURES,
    LiveEVResearchAgent,
    calc_exit_counterfactual,
    evaluate_sample,
    load_merged_dataset,
    probe_telemetry_fingerprint,
    telemetry_unchanged_vs_report,
)


class TestLiveEVResearchAgent(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.telem_path = Path(self.temp_dir) / "test_trades_telemetry.jsonl"
        self.fl_dir = Path(self.temp_dir) / "feature_lake"
        self.report_path = Path(self.temp_dir) / "latest_report.json"
        self.ledger_path = Path(self.temp_dir) / "experiment_ledger.jsonl"
        self.go_flag_path = Path(self.temp_dir) / "GO_WOBIMM_LIVE.flag"
        self.fl_dir.mkdir(parents=True, exist_ok=True)
        # Default tests exercise full search; ACTIVE flag bypasses idle-skip gate.
        self.go_flag_path.write_text(
            "GO WOBIMM LIVE\nstatus=ACTIVE\nset=1\n", encoding="utf-8"
        )

        # Create synthetic trades telemetry (80 trades spanning two days)
        rows = []
        base_time = pd.Timestamp("2026-11-18 10:00:00+09:00")
        for i in range(80):
            entry_ts = base_time + pd.Timedelta(minutes=15 * i)
            # Make first 40 (IS) and last 40 (OOS)
            side = "BUY" if i % 2 == 0 else "SELL"
            realized_bp = -2.0 if i % 3 != 0 else 3.0  # overall negative expectation
            rows.append({
                "entry_ts_jst": entry_ts.isoformat(),
                "exit_ts_jst": (entry_ts + pd.Timedelta(seconds=5)).isoformat(),
                "hold_sec": 5.0,
                "side": side,
                "entry_px": 10000000 + i * 100,
                "exit_px": 10000000 + i * 100 + (20 if side == "BUY" else -20),
                "spread_bp": 1.2,
                "mid_mom_1s_bp": 0.1 if side == "BUY" else -0.1,
                "tb_200ms": 0.05 if side == "BUY" else 0.01,
                "ta_200ms": 0.01 if side == "BUY" else 0.05,
                "touch_l1_size": 0.05,
                "touch_opp_size": 0.05,
                "cancel_velocity_1s": 0.4,
                "wobi": 0.2 if side == "BUY" else -0.2,
                "ofi": 0.1 if side == "BUY" else -0.1,
                "mfe_bp": 2.5 if realized_bp > 0 else 0.4,
                "mae_bp": -0.8 if realized_bp > 0 else -3.5,
                "t_to_mfe_sec": 2.0,
                "t_to_mae_sec": 4.0 if realized_bp > 0 else 1.0,
                "realized_bp": realized_bp,
                "is_win": realized_bp > 0,
            })

        with self.telem_path.open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_01_governance_locks_and_ast_safety(self):
        """Verify governance locks and AST feature leakage compliance."""
        script_path = (
            Path(__file__).resolve().parents[1]
            / "scripts"
            / "research"
            / "live_ev_research_agent.py"
        )
        content = script_path.read_text(encoding="utf-8")

        # Check required governance variables
        self.assertIn("WIRE = \"NO\"", content)
        self.assertIn("ENFORCE = 0", content)
        self.assertIn("LIVE = \"OFF\"", content)
        self.assertIn("AUTO_APPLY_LIVE = False", content)
        self.assertIn("assert (", content)

        # Check AST for forbidden feature prefixes
        tree = ast.parse(content)
        forbidden_prefixes = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    tname = getattr(target, "id", "")
                    if "feature" in tname.lower():
                        if isinstance(node.value, (ast.List, ast.Tuple)):
                            for elt in node.value.elts:
                                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                    for pfx in forbidden_prefixes:
                                        self.assertFalse(
                                            elt.value.lower().startswith(pfx),
                                            f"Future leakage detected: {elt.value}"
                                        )

    def test_02_clean_input_features_no_leak(self):
        """Verify that CLEAN_INPUT_FEATURES list contains no future-leak symbols."""
        forbidden_prefixes = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")
        for f in CLEAN_INPUT_FEATURES:
            for pfx in forbidden_prefixes:
                self.assertFalse(
                    f.lower().startswith(pfx),
                    f"Forbidden prefix {pfx} in CLEAN_INPUT_FEATURES item: {f}"
                )

    def test_03_temporal_split_integrity(self):
        """Verify temporal split strictly divides into earlier IS and later OOS."""
        merged = load_merged_dataset(self.telem_path, self.fl_dir)
        self.assertEqual(len(merged), 80)

        n_half = len(merged) // 2
        is_df = merged.iloc[:n_half]
        oos_df = merged.iloc[n_half:]

        # Must not overlap, IS max < OOS min
        self.assertLess(is_df["entry_ts"].max(), oos_df["entry_ts"].min())
        self.assertEqual(len(is_df), 40)
        self.assertEqual(len(oos_df), 40)

    def test_04_strict_gate_logic(self):
        """Test gate evaluation rules: sample size < 30 cannot pass, negative EV cannot pass."""
        # 1. Below N=30 gate
        sample_small = pd.DataFrame([
            {"realized_bp": 5.0, "hold_sec": 1.0, "mfe_bp": 5.0, "mae_bp": 0.0, "t_to_mfe_sec": 1.0, "t_to_mae_sec": 0.0}
            for _ in range(25)
        ])
        res_small = evaluate_sample(sample_small, None, "baseline", {})
        self.assertEqual(res_small["n"], 25)
        self.assertGreater(res_small["net_bp"], 0)
        self.assertGreater(res_small["pf"], 1.0)
        # However, if OOS N < 30, overall verdict MUST be NO_POSITIVE_OOS_CANDIDATE
        oos_n_gate = res_small["n"] >= 30
        self.assertFalse(oos_n_gate)

        # 2. Negative EV cannot pass
        sample_neg = pd.DataFrame([
            {"realized_bp": -1.5, "hold_sec": 1.0, "mfe_bp": 0.5, "mae_bp": -2.0, "t_to_mfe_sec": 0.5, "t_to_mae_sec": 1.0}
            for _ in range(40)
        ])
        res_neg = evaluate_sample(sample_neg, None, "baseline", {})
        self.assertEqual(res_neg["n"], 40)
        self.assertLessEqual(res_neg["net_bp"], 0)
        self.assertLessEqual(res_neg["pf"], 1.0)

    def test_05_counterfactual_exit_calculation(self):
        """Test early cut, inactivity hardcut, and asymmetric trailing logic."""
        from scripts.research.live_ev_research_agent import EXIT_SLIP_BP

        row_loss = pd.Series({
            "realized_bp": -25.0,
            "hold_sec": 12.0,
            "mfe_bp": 0.2,
            "mae_bp": -25.0,
            "t_to_mfe_sec": 1.0,
            "t_to_mae_sec": 8.0,
        })
        # Legacy (no slip): early cut floor at -3.0 bp
        pnl_ec_legacy = calc_exit_counterfactual(
            row_loss, "early_cut", ec_bp=-3.0, apply_exit_slip=False
        )
        self.assertEqual(pnl_ec_legacy, -3.0)
        # Plan1 slip-aware: virt + calibrated slip
        pnl_ec = calc_exit_counterfactual(
            row_loss, "early_cut", ec_bp=-3.0, apply_exit_slip=True
        )
        self.assertAlmostEqual(pnl_ec, -3.0 + EXIT_SLIP_BP["early_cut"], places=4)

        # Asymmetric trail: locks in favorable excursion
        row_trail = pd.Series({
            "realized_bp": -1.0,  # surrendered gain
            "hold_sec": 20.0,
            "mfe_bp": 3.0,
            "mae_bp": -1.5,
            "t_to_mfe_sec": 5.0,
            "t_to_mae_sec": 18.0,
        })
        pnl_tr = calc_exit_counterfactual(
            row_trail, "asym_trail", tr_trigger=2.0, tr_offset=0.5, apply_exit_slip=False
        )
        # Expected: mfe - offset = 3.0 - 0.5 = 2.5 bp
        self.assertEqual(pnl_tr, 2.5)
        pnl_tr_slip = calc_exit_counterfactual(
            row_trail, "asym_trail", tr_trigger=2.0, tr_offset=0.5, apply_exit_slip=True
        )
        self.assertAlmostEqual(
            pnl_tr_slip, 2.5 + EXIT_SLIP_BP["asym_trail"], places=4
        )

    def test_06_end_to_end_cycle_execution(self):
        """Test run_cycle execution with mock data and verify outputs and ledger entry."""
        os.environ["DISABLE_DISCORD_NOTIFY"] = "1"
        agent = LiveEVResearchAgent(
            telem_path=self.telem_path,
            fl_dir=self.fl_dir,
            report_path=self.report_path,
            ledger_path=self.ledger_path,
            webhook_url="https://localhost/mock_webhook",
            go_flag_path=self.go_flag_path,
        )
        report = agent.run_cycle(
            dry_run=True, notify_discord=False, apply_exit_slip=True, skip_ledger=True
        )

        self.assertIn("verdict", report)
        self.assertIn("best_candidate", report)
        self.assertIn("slip_model", report)
        self.assertIn("telemetry_fingerprint", report)
        self.assertTrue(report["slip_model"]["apply_exit_slip"])
        self.assertTrue(self.report_path.exists())
        # dry_run / skip_ledger must not write experiment_ledger
        self.assertFalse(self.ledger_path.exists())

        # Explicit ledger write path still works when requested (LIVE ACTIVE → no idle skip)
        report2 = agent.run_cycle(
            dry_run=False, notify_discord=False, apply_exit_slip=True, skip_ledger=False
        )
        self.assertNotEqual(report2.get("verdict"), "IDLE_SKIP_NO_NEW_FILLS")
        self.assertTrue(self.ledger_path.exists())
        lines = self.ledger_path.read_text(encoding="utf-8").strip().splitlines()
        self.assertGreaterEqual(len(lines), 1)
        entry = json.loads(lines[-1])
        self.assertEqual(entry["agent_name"], "LiveEVResearchAgent")
        self.assertIn(entry["verdict"], ["PASS", "FAIL"])
        if entry["verdict"] == "PASS":
            self.assertGreaterEqual(entry["oos_n"], 30)
        self.assertIn("verdict", report2)

    def test_07_existing_four_agents_isolation(self):
        """Verify that existing 4-Agent classes remain intact and isolated from 5th agent."""
        from antigravity.quant_pipeline.agents.microstructure_agent import MicrostructureAgent
        from antigravity.quant_pipeline.agents.trend_agent import TrendFollowAgent
        from antigravity.quant_pipeline.agents.adverse_agent import AdverseResearchAgent
        from antigravity.quant_pipeline.agents.duckdb_optimizer_agent import DuckDBOptimizerAgent
        from antigravity.quant_pipeline.council_coordinator import FourAgentsCouncil
        from antigravity.quant_pipeline.event_bus import EventBus

        bus = EventBus()
        micro = MicrostructureAgent(bus)
        trend = TrendFollowAgent(bus)
        adverse = AdverseResearchAgent(bus)
        duckdb = DuckDBOptimizerAgent(bus)

        self.assertIsNotNone(micro)
        self.assertIsNotNone(trend)
        self.assertIsNotNone(adverse)
        self.assertIsNotNone(duckdb)

    def test_08_idle_skip_when_live_stopped_and_telemetry_unchanged(self):
        """LIVE停止中かつ約定データ変化なし → 探索/ledgerスキップ＋短文Discord分岐."""
        os.environ["DISABLE_DISCORD_NOTIFY"] = "1"
        self.go_flag_path.write_text(
            "GO WOBIMM LIVE\nstatus=STOPPED\nset=0\n", encoding="utf-8"
        )

        # Seed a prior full report with matching telemetry fingerprint
        fp = probe_telemetry_fingerprint(self.telem_path)
        prior = {
            "ts_jst": "2026-11-19T12:00:00+09:00",
            "agent_name": "LiveEVResearchAgent",
            "total_live_trades": fp["n_trades"],
            "telemetry_fingerprint": fp,
            "verdict": "NO_POSITIVE_OOS_CANDIDATE",
            "total_combinations_evaluated": 280,
            "best_candidate": {"entry_filter": "X", "exit_config": "Y", "oos_n": 40},
        }
        self.report_path.write_text(
            json.dumps(prior, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        prior_report_text = self.report_path.read_text(encoding="utf-8")
        self.assertTrue(telemetry_unchanged_vs_report(fp, prior))

        agent = LiveEVResearchAgent(
            telem_path=self.telem_path,
            fl_dir=self.fl_dir,
            report_path=self.report_path,
            ledger_path=self.ledger_path,
            webhook_url="https://localhost/mock_webhook",
            go_flag_path=self.go_flag_path,
        )

        with patch.object(
            agent, "send_discord_idle_status", return_value=(204, "SUCCESS_IDLE")
        ) as mock_idle, patch.object(
            agent, "send_discord_report"
        ) as mock_full, patch.object(
            agent, "record_to_ledger"
        ) as mock_ledger:
            # DISABLE_DISCORD_NOTIFY=1 → notify path skipped at env gate;
            # temporarily clear to assert short-notify branch is selected.
            os.environ.pop("DISABLE_DISCORD_NOTIFY", None)
            try:
                report = agent.run_cycle(
                    dry_run=False,
                    notify_discord=True,
                    apply_exit_slip=True,
                    skip_ledger=False,
                )
            finally:
                os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

        self.assertEqual(report["verdict"], "IDLE_SKIP_NO_NEW_FILLS")
        self.assertTrue(report["skipped_search"])
        self.assertTrue(report["skipped_ledger"])
        self.assertEqual(report["total_combinations_evaluated"], 0)
        self.assertEqual(report["total_live_trades"], fp["n_trades"])
        mock_idle.assert_called_once_with(fp["n_trades"])
        mock_full.assert_not_called()
        mock_ledger.assert_not_called()
        # Prior full report must remain unchanged (no overwrite / no ledger append)
        self.assertEqual(self.report_path.read_text(encoding="utf-8"), prior_report_text)
        self.assertFalse(self.ledger_path.exists())

        # New fills while LIVE still stopped → full search resumes
        with self.telem_path.open("a", encoding="utf-8") as f:
            base_time = pd.Timestamp("2026-11-19 12:00:00+09:00")
            f.write(json.dumps({
                "entry_ts_jst": base_time.isoformat(),
                "exit_ts_jst": (base_time + pd.Timedelta(seconds=5)).isoformat(),
                "hold_sec": 5.0,
                "side": "BUY",
                "entry_px": 10000000,
                "exit_px": 10000010,
                "spread_bp": 1.2,
                "mid_mom_1s_bp": 0.1,
                "tb_200ms": 0.05,
                "ta_200ms": 0.01,
                "touch_l1_size": 0.05,
                "touch_opp_size": 0.05,
                "cancel_velocity_1s": 0.4,
                "wobi": 0.2,
                "ofi": 0.1,
                "mfe_bp": 2.5,
                "mae_bp": -0.8,
                "t_to_mfe_sec": 2.0,
                "t_to_mae_sec": 1.0,
                "realized_bp": 1.0,
                "is_win": True,
            }) + "\n")

        os.environ["DISABLE_DISCORD_NOTIFY"] = "1"
        report_new = agent.run_cycle(
            dry_run=True, notify_discord=False, apply_exit_slip=True, skip_ledger=True
        )
        self.assertNotEqual(report_new.get("verdict"), "IDLE_SKIP_NO_NEW_FILLS")
        self.assertFalse(report_new.get("skipped_search", True))
        self.assertGreater(report_new.get("total_combinations_evaluated", 0), 0)
        self.assertIn("best_candidate", report_new)

        # ACTIVE + unchanged data → full search (not idle)
        self.go_flag_path.write_text(
            "GO WOBIMM LIVE\nstatus=ACTIVE\nset=1\n", encoding="utf-8"
        )
        # Re-seed fingerprint match after new-fill report overwrite
        fp2 = probe_telemetry_fingerprint(self.telem_path)
        seeded = {
            "total_live_trades": fp2["n_trades"],
            "telemetry_fingerprint": fp2,
            "verdict": "NO_POSITIVE_OOS_CANDIDATE",
            "total_combinations_evaluated": 280,
        }
        self.report_path.write_text(
            json.dumps(seeded, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        report_active = agent.run_cycle(
            dry_run=True, notify_discord=False, apply_exit_slip=True, skip_ledger=True
        )
        self.assertNotEqual(report_active.get("verdict"), "IDLE_SKIP_NO_NEW_FILLS")
        self.assertGreater(report_active.get("total_combinations_evaluated", 0), 0)


if __name__ == "__main__":
    unittest.main()
