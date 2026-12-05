#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_unified_critic_sentinel.py — Unit Tests for AGY x CURSOR Unified Critic Sentinel."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

VENV_SITE = ROOT / "venv" / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
if VENV_SITE.exists() and str(VENV_SITE) not in sys.path:
    sys.path.insert(0, str(VENV_SITE))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
), "GOVERNANCE_VIOLATION"

import numpy as np
import pandas as pd
from scripts.research.autonomous_247_loop import sync_ledger_to_shadow_rules
from scripts.research.governance_v2_gates import (
    VERDICT_VERIFIED_PASS_V2,
    make_valid_v2_pass_record,
)
from scripts.research.unified_critic_sentinel import UnifiedCriticSentinel


class TestUnifiedCriticSentinel(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.tmp_dir.name)
        self.ledger_path = self.base_path / "experiment_ledger.jsonl"
        self.rejected_path = self.base_path / "critic_rejected_rules.json"
        self.active_rules_path = self.base_path / "active_shadow_rules.json"
        self.gov_baseline_path = self.base_path / "governance_baseline_hashes.json"
        self.fim_baseline_path = self.base_path / "fim_baseline.json"
        self.sentinel_log_path = self.base_path / "sentinel_audit_log.jsonl"
        self.dataset_path = self.base_path / "test_dataset.parquet"
        self.mm_research_dir = self.base_path / "mm_research"
        self.mm_research_dir.mkdir(parents=True, exist_ok=True)
        self.shadow_hourly_path = self.base_path / "shadow_hourly.jsonl"
        self.digest_history_path = self.base_path / "hourly_rd_digest_history.jsonl"
        self.unified_ledger_path = self.base_path / "unified_ledger.jsonl"
        self.unified_hour_snap_path = self.base_path / "unified_hourly_boundary.jsonl"
        self.shadow_hourly_path.write_text("", encoding="utf-8")
        self.digest_history_path.write_text("", encoding="utf-8")
        self.unified_ledger_path.write_text("", encoding="utf-8")
        self.unified_hour_snap_path.write_text("", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _make_sentinel(self, **kwargs) -> UnifiedCriticSentinel:
        defaults = dict(
            ledger_path=self.ledger_path,
            rejected_path=self.rejected_path,
            active_rules_path=self.active_rules_path,
            gov_baseline_path=self.gov_baseline_path,
            fim_baseline_path=self.fim_baseline_path,
            sentinel_log_path=self.sentinel_log_path,
            dataset_path=self.dataset_path,
            shadow_hourly_path=self.shadow_hourly_path,
            digest_history_path=self.digest_history_path,
            unified_ledger_path=self.unified_ledger_path,
            unified_hour_snap_path=self.unified_hour_snap_path,
        )
        defaults.update(kwargs)
        return UnifiedCriticSentinel(**defaults)

    def _create_mock_services(self) -> MagicMock:
        def mock_run(cmd, *args, **kwargs):
            mock_res = MagicMock()
            if "is-active" in cmd:
                mock_res.stdout = "active\n"
            elif "MemoryCurrent" in cmd:
                mock_res.stdout = "MemoryCurrent=10485760\n"  # 10MB
            else:
                mock_res.stdout = ""
            return mock_res
        return mock_run

    def test_01_cherry_picking_detection_and_rejection(self) -> None:
        """1. 前期だけ大勝ち・後期大負けのチェリーピッキングルールを REJECTED_BY_CRITIC として弾くこと。"""
        # Create dataset where feature > 2.0 has positive markouts in first half, negative in second half
        np.random.seed(42)
        n = 200
        timestamps = np.arange(1000, 1000 + n)
        feat_vals = np.array([3.0] * n)  # triggers every time
        # Early half: markouts = -5.0 (good skip -> positive net delta)
        # Late half: markouts = +10.0 (bad skip -> heavy negative net delta < -10)
        markouts = np.array([-5.0] * 100 + [10.0] * 100)

        df = pd.DataFrame({
            "timestamp": timestamps,
            "mid_price": [10000.0] * n,
            "test_feature": feat_vals,
            "delta_mid_5s": markouts,
            "markout_5s_bp": markouts,
        })
        df.to_parquet(self.dataset_path)

        # Write candidate rule claiming PASS into ledger
        rule_record = {
            "hypothesis_id": "CHERRY_PICKED_RULE_01",
            "verdict": "PASS",
            "n_oos": 100,
            "p_value": 0.01,
            "net_delta_bp": 50.0,
            "stdout_sha256": "abcdef12",
            "conditions": [{"feature": "test_feature", "op": ">", "threshold": 2.0}],
        }
        with self.ledger_path.open("w", encoding="utf-8") as f:
            f.write(json.dumps(rule_record) + "\n")

        # Initial active rules
        with self.active_rules_path.open("w", encoding="utf-8") as f:
            json.dump({
                "target_env": "UNIFIED_DRYRUN_SHADOW",
                "governance_lock": {"WIRE": "NO", "ENFORCE": 0, "LIVE": "OFF", "AUTO_APPLY_LIVE": False},
                "active_rules": [],
            }, f)

        sentinel = self._make_sentinel()

        with patch("subprocess.run", side_effect=self._create_mock_services()):
            res = sentinel.execute_and_log()

        # Rule must be rejected
        self.assertTrue(self.rejected_path.exists())
        with self.rejected_path.open("r", encoding="utf-8") as f:
            rej_data = json.load(f)
        self.assertIn("CHERRY_PICKED_RULE_01", rej_data["rejected_rules"])
        self.assertEqual(rej_data["rejected_rules"]["CHERRY_PICKED_RULE_01"]["reason"], "CHERRY_PICKING_OVERFIT")

    def test_02_autonomous_loop_blocks_rejected_rules(self) -> None:
        """2. 失格ルールが autonomous_247_loop.py によって active_shadow_rules.json から自動除外されること。"""
        # Register a rule as rejected in critic_rejected_rules.json
        rej_doc = {
            "schema_version": "1.0",
            "rejected_rules": {
                "REJECTED_RULE_X": {
                    "rule_id": "REJECTED_RULE_X",
                    "reason": "CHERRY_PICKING_OVERFIT",
                    "details": "Lost heavily in late half",
                }
            }
        }
        with self.rejected_path.open("w", encoding="utf-8") as f:
            json.dump(rej_doc, f)

        # Ledger: rejected VERIFIED_PASS_V2 + good VERIFIED_PASS_V2
        ledger_lines = [
            make_valid_v2_pass_record(
                hypothesis_id="REJECTED_RULE_X",
                verdict=VERDICT_VERIFIED_PASS_V2,
                oos_n=100,
                n_oos=100,
                p_value=0.01,
                adjusted_p_value=0.01,
                oos_net_bp=50.0,
                net_delta_bp=50.0,
                leave_top3_net_bp=20.0,
                oos_pf=1.5,
                PF=1.5,
                stdout_sha256="12345678",
                conditions=[{"feature": "feat_a", "op": ">", "threshold": 1.0}],
                condition={"feature": "feat_a", "op": ">", "threshold": 1.0},
            ),
            make_valid_v2_pass_record(
                hypothesis_id="GOOD_VALID_RULE",
                verdict=VERDICT_VERIFIED_PASS_V2,
                oos_n=100,
                n_oos=100,
                p_value=0.01,
                adjusted_p_value=0.01,
                oos_net_bp=25.0,
                net_delta_bp=25.0,
                leave_top3_net_bp=12.0,
                oos_pf=1.4,
                PF=1.4,
                stdout_sha256="87654321",
                conditions=[{"feature": "feat_b", "op": "<", "threshold": 0.5}],
                condition={"feature": "feat_b", "op": "<", "threshold": 0.5},
            ),
        ]
        with self.ledger_path.open("w", encoding="utf-8") as f:
            for l in ledger_lines:
                f.write(json.dumps(l) + "\n")

        # Initial empty active rules
        with self.active_rules_path.open("w", encoding="utf-8") as f:
            json.dump({
                "target_env": "UNIFIED_DRYRUN_SHADOW",
                "governance_lock": {"WIRE": "NO", "ENFORCE": 0, "LIVE": "OFF", "AUTO_APPLY_LIVE": False},
                "active_rules": [],
                "disabled_rules": [],
            }, f)

        updated, summary = sync_ledger_to_shadow_rules(
            ledger_path=self.ledger_path,
            config_path=self.active_rules_path,
            mm_research_dir=self.mm_research_dir,
            critic_rejected_path=self.rejected_path,
        )

        self.assertTrue(updated)
        with self.active_rules_path.open("r", encoding="utf-8") as f:
            cfg = json.load(f)

        active_ids = [r["rule_id"] for r in cfg["active_rules"]]
        disabled_ids = [r["rule_id"] for r in cfg["disabled_rules"]]

        # REJECTED_RULE_X must NOT be active, and must be in disabled_rules
        self.assertNotIn("REJECTED_RULE_X", active_ids)
        self.assertIn("REJECTED_RULE_X", disabled_ids)
        self.assertIn("GOOD_VALID_RULE", active_ids)

    def test_03_governance_tampering_live_on_generates_critical(self) -> None:
        """3. active_shadow_rules.json の LIVE != 'OFF' 改ざんを検知して CRITICAL を出すこと。"""
        # Tampered config: LIVE = "ON"
        tampered_config = {
            "target_env": "UNIFIED_DRYRUN_SHADOW",
            "governance_lock": {
                "WIRE": "YES",  # Breached!
                "ENFORCE": 1,
                "LIVE": "ON",   # Breached!
                "AUTO_APPLY_LIVE": True,
            },
            "active_rules": [],
        }
        with self.active_rules_path.open("w", encoding="utf-8") as f:
            json.dump(tampered_config, f)

        sentinel = self._make_sentinel()

        with patch("subprocess.run", side_effect=self._create_mock_services()):
            res = sentinel.execute_and_log()

        self.assertEqual(res["status"], "CRITICAL_ALERT")
        categories = [a["category"] for a in res["alerts"]]
        self.assertIn("CRITICAL_GOVERNANCE_BREACH", categories)

    def test_04_sentinel_all_clear_on_valid_system(self) -> None:
        """4. 正常系で SENTINEL_ALL_CLEAR を返すこと。"""
        rule_record = make_valid_v2_pass_record(
            hypothesis_id="CLEAN_VALID_RULE",
            verdict=VERDICT_VERIFIED_PASS_V2,
            oos_n=150,
            n_oos=150,
            p_value=0.001,
            adjusted_p_value=0.001,
            oos_net_bp=30.0,
            net_delta_bp=30.0,
            stdout_sha256="aabbccdd",
            conditions=[{"feature": "valid_feat", "op": ">", "threshold": 0.5}],
            condition={"feature": "valid_feat", "op": ">", "threshold": 0.5},
        )
        with self.ledger_path.open("w", encoding="utf-8") as f:
            f.write(json.dumps(rule_record) + "\n")

        with self.active_rules_path.open("w", encoding="utf-8") as f:
            json.dump({
                "target_env": "UNIFIED_DRYRUN_SHADOW",
                "governance_lock": {
                    "WIRE": "NO",
                    "ENFORCE": 0,
                    "LIVE": "OFF",
                    "AUTO_APPLY_LIVE": False,
                },
                "quarantine": {"legacy_pre_honest": True, "promotion_gate": "v2"},
                "active_rules": [
                    {
                        "rule_id": "CLEAN_VALID_RULE",
                        "rule_type": "ENTRY_VETO",
                        "enabled": True,
                        "conditions": [{"feature": "valid_feat", "op": ">", "threshold": 0.5}],
                        "evidence": {"oos_n": 150, "p_value": 0.001, "net_delta_bp": 30.0},
                    }
                ],
            }, f)

        sentinel = self._make_sentinel()

        with patch("subprocess.run", side_effect=self._create_mock_services()):
            res = sentinel.execute_and_log()

        self.assertTrue(str(res["status"]).startswith("SENTINEL_ALL_CLEAR"))
        self.assertEqual(res["alert_count"], 0)
        self.assertEqual(res.get("new_alert_count"), 0)
        self.assertTrue(self.sentinel_log_path.exists())

    def test_05_known_rejected_discord_dedup_and_new_alert_fires(self) -> None:
        """5. 既知失格の2回目以降は Discord 抑止、新規 v2 Gate 違反は即座に送信されること。"""
        old_bad = make_valid_v2_pass_record(
            hypothesis_id="OLD_FABRICATED_PASS",
            train_pf=0.5,
            oos_pf=0.5,
            PF=0.5,
            plateau_3x3_pass=False,
        )
        with self.rejected_path.open("w", encoding="utf-8") as f:
            json.dump({
                "schema_version": "1.0",
                "rejected_rules": {
                    "OLD_FABRICATED_PASS": {
                        "rule_id": "OLD_FABRICATED_PASS",
                        "reason": "REJECTED_BY_CRITIC",
                        "details": "train_pf fail",
                        "notified": True,
                    }
                },
            }, f)

        with self.ledger_path.open("w", encoding="utf-8") as f:
            f.write(json.dumps(old_bad) + "\n")

        with self.active_rules_path.open("w", encoding="utf-8") as f:
            json.dump({
                "target_env": "UNIFIED_DRYRUN_SHADOW",
                "governance_lock": {
                    "WIRE": "NO",
                    "ENFORCE": 0,
                    "LIVE": "OFF",
                    "AUTO_APPLY_LIVE": False,
                },
                "quarantine": {"legacy_pre_honest": True, "promotion_gate": "v2"},
                "active_rules": [],
            }, f)

        sentinel = self._make_sentinel()

        mock_discord = MagicMock()
        with patch("subprocess.run", side_effect=self._create_mock_services()), \
             patch(
                 "scripts.research.discord_notifier.send_sentinel_emergency_alert",
                 mock_discord,
             ):
            res1 = sentinel.execute_and_log(notify_discord=True)

        self.assertTrue(res1["status"].startswith("SENTINEL_ALL_CLEAR"))
        self.assertEqual(res1["new_alert_count"], 0)
        self.assertEqual(mock_discord.call_count, 0)

        new_bad = make_valid_v2_pass_record(
            hypothesis_id="NEW_FABRICATED_PASS",
            exec_model="mid_markout",
        )
        with self.ledger_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(new_bad) + "\n")

        with patch("subprocess.run", side_effect=self._create_mock_services()), \
             patch(
                 "scripts.research.discord_notifier.send_sentinel_emergency_alert",
                 mock_discord,
             ):
            res2 = sentinel.execute_and_log(notify_discord=True)

        self.assertEqual(res2["status"], "CRITICAL_ALERT")
        self.assertEqual(res2["new_alert_count"], 1)
        self.assertEqual(mock_discord.call_count, 1)
        with self.rejected_path.open("r", encoding="utf-8") as f:
            rej = json.load(f)["rejected_rules"]
        self.assertIn("NEW_FABRICATED_PASS", rej)
        self.assertEqual(rej["NEW_FABRICATED_PASS"].get("reason"), "REJECTED_BY_CRITIC")
        self.assertTrue(rej["NEW_FABRICATED_PASS"].get("notified") is True)

        with patch("subprocess.run", side_effect=self._create_mock_services()), \
             patch(
                 "scripts.research.discord_notifier.send_sentinel_emergency_alert",
                 mock_discord,
             ):
            res3 = sentinel.execute_and_log(notify_discord=True)

        self.assertTrue(res3["status"].startswith("SENTINEL_ALL_CLEAR"))
        self.assertEqual(res3["new_alert_count"], 0)
        self.assertEqual(mock_discord.call_count, 1)

    def test_06_live_ev_and_null_p_pass_legacy_quarantine_no_fabrication(self) -> None:
        """Pre-v2 LiveEV / null-p PASS → LEGACY_PRE_HONEST, not CRITIC_STATISTICAL_FABRICATION."""
        records = [
            {
                "hypothesis_id": "LIVE_EV_MOM_ALIGNED_COMBO_EC25_IH10_TR15",
                "agent_name": "LiveEVResearchAgent",
                "verdict": "PASS",
                "gate_verdict": "PASS_EV_CANDIDATE",
                "oos_n": 40,
                "p_value": 0.9469,
                "net_delta_bp": 148.2174,
                "stdout_sha256": "6d864168",
            },
            {
                "hypothesis_id": "HC1S_IH15_COMBO_GO_LIVE_176",
                "verdict": "PASS",
                "oos_n": 176,
                "p_value": None,
                "net_delta_bp": 107.4017,
                "stdout_sha256": "a0f6f863",
            },
            {
                "hypothesis_id": "RESIDUAL_146_CHASE_IH5_TRAIL",
                "verdict": "PASS",
                "oos_n": 73,
                "p_value": None,
                "net_delta_bp": 139.8,
                "stdout_sha256": "96c018db",
                "note": "veto_chase+ih5+trail",
            },
        ]
        with self.ledger_path.open("w", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r) + "\n")
        with self.active_rules_path.open("w", encoding="utf-8") as f:
            json.dump(
                {
                    "target_env": "UNIFIED_DRYRUN_SHADOW",
                    "governance_lock": {
                        "WIRE": "NO",
                        "ENFORCE": 0,
                        "LIVE": "OFF",
                        "AUTO_APPLY_LIVE": False,
                    },
                    "quarantine": {"legacy_pre_honest": True, "promotion_gate": "v2"},
                    "active_rules": [],
                },
                f,
            )
        with self.rejected_path.open("w", encoding="utf-8") as f:
            json.dump(
                {
                    "schema_version": "1.0",
                    "rejected_rules": {
                        "LIVE_EV_MOM_ALIGNED_COMBO_EC25_IH10_TR15": {
                            "rule_id": "LIVE_EV_MOM_ALIGNED_COMBO_EC25_IH10_TR15",
                            "reason": "CRITIC_STATISTICAL_FABRICATION",
                            "notified": False,
                        }
                    },
                },
                f,
            )

        sentinel = self._make_sentinel()
        with patch("subprocess.run", side_effect=self._create_mock_services()):
            res = sentinel.execute_and_log(notify_discord=False)

        self.assertTrue(str(res["status"]).startswith("SENTINEL_ALL_CLEAR"))
        self.assertEqual(res.get("new_alert_count"), 0)
        cats = [a.get("category") for a in res.get("alerts") or []]
        self.assertNotIn("CRITIC_STATISTICAL_FABRICATION", cats)
        with self.rejected_path.open("r", encoding="utf-8") as f:
            rej = json.load(f)["rejected_rules"]
        self.assertEqual(
            rej["LIVE_EV_MOM_ALIGNED_COMBO_EC25_IH10_TR15"]["reason"],
            "LEGACY_PRE_HONEST",
        )


if __name__ == "__main__":
    unittest.main()
