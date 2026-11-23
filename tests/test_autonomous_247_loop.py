#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_autonomous_247_loop.py — Unit Tests for Autonomous 24/7 Sync Controller."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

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

from scripts.research.autonomous_247_loop import sync_ledger_to_shadow_rules
from scripts.unified.rule_hot_reloader import RuleHotReloader


class TestAutonomous247Loop(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.tmp_dir.name)
        self.ledger_path = self.base_path / "experiment_ledger.jsonl"
        self.config_path = self.base_path / "active_shadow_rules.json"
        self.mm_research_dir = self.base_path / "mm_research"
        self.mm_research_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _write_ledger(self, records: list) -> None:
        with self.ledger_path.open("w", encoding="utf-8") as f:
            for rec in records:
                f.write(json.dumps(rec) + "\n")

    def test_01_pass_records_exported_to_active_rules(self) -> None:
        """1. experiment_ledger.jsonl の PASS（oos_n >= 30, p < 0.05, net_delta_bp > 0）レコードのみが active_shadow_rules.json に自動出力されること。"""
        records = [
            {
                "verdict": "PASS",
                "hypothesis_id": "RULE_VALID_01",
                "oos_n": 50,
                "p_value": 0.01,
                "net_delta_bp": 2.5,
                "leave_top3_net_bp": 1.0,
                "PF": 1.5,
                "condition": {
                    "feature": "cancel_spike_no_taker",
                    "op": ">",
                    "threshold": 0.30,
                },
            }
        ]
        self._write_ledger(records)

        updated, summary = sync_ledger_to_shadow_rules(
            ledger_path=self.ledger_path,
            config_path=self.config_path,
            mm_research_dir=self.mm_research_dir,
        )

        self.assertTrue(updated)
        self.assertEqual(summary["status"], "UPDATED")
        self.assertEqual(summary["active_rules_count"], 1)

        with self.config_path.open("r", encoding="utf-8") as f:
            doc = json.load(f)

        self.assertEqual(len(doc["active_rules"]), 1)
        r = doc["active_rules"][0]
        self.assertEqual(r["rule_id"], "RULE_VALID_01")
        self.assertTrue(r["enabled"])
        self.assertEqual(r["condition"]["feature"], "cancel_spike_no_taker")
        self.assertEqual(r["condition"]["op"], ">")
        self.assertEqual(r["condition"]["threshold"], 0.30)
        self.assertEqual(r["evidence"]["oos_n"], 50)
        self.assertEqual(r["evidence"]["p_value"], 0.01)
        self.assertEqual(r["evidence"]["net_delta_bp"], 2.5)

    def test_02_fail_and_under_threshold_excluded(self) -> None:
        """2. FAIL や oos_n = 29 のレコードが絶対に active_shadow_rules.json に入らないこと。"""
        records = [
            # FAIL verdict
            {
                "verdict": "FAIL",
                "hypothesis_id": "RULE_FAIL",
                "oos_n": 100,
                "p_value": 0.001,
                "net_delta_bp": 5.0,
                "condition": {"feature": "spread_bp", "op": ">=", "threshold": 2.0},
            },
            # oos_n = 29 (< 30)
            {
                "verdict": "PASS",
                "hypothesis_id": "RULE_N_29",
                "oos_n": 29,
                "p_value": 0.001,
                "net_delta_bp": 5.0,
                "condition": {"feature": "spread_bp", "op": ">=", "threshold": 2.0},
            },
            # p_value = 0.05 (>= 0.05)
            {
                "verdict": "PASS",
                "hypothesis_id": "RULE_P_005",
                "oos_n": 100,
                "p_value": 0.05,
                "net_delta_bp": 5.0,
                "condition": {"feature": "spread_bp", "op": ">=", "threshold": 2.0},
            },
            # net_delta_bp = 0.0 (<= 0)
            {
                "verdict": "PASS",
                "hypothesis_id": "RULE_NET_ZERO",
                "oos_n": 100,
                "p_value": 0.01,
                "net_delta_bp": 0.0,
                "condition": {"feature": "spread_bp", "op": ">=", "threshold": 2.0},
            },
            # net_delta_bp = -1.5 (< 0)
            {
                "verdict": "PASS",
                "hypothesis_id": "RULE_NET_NEG",
                "oos_n": 100,
                "p_value": 0.01,
                "net_delta_bp": -1.5,
                "condition": {"feature": "spread_bp", "op": ">=", "threshold": 2.0},
            },
        ]
        self._write_ledger(records)

        updated, summary = sync_ledger_to_shadow_rules(
            ledger_path=self.ledger_path,
            config_path=self.config_path,
            mm_research_dir=self.mm_research_dir,
        )

        with self.config_path.open("r", encoding="utf-8") as f:
            doc = json.load(f)

        self.assertEqual(len(doc["active_rules"]), 0)
        self.assertEqual(summary["active_rules_count"], 0)

    def test_02b_missing_l3_pf_blocks_stale_sweet_pass(self) -> None:
        """Legacy sweet PASS without L3/PF must not auto-promote."""
        records = [
            {
                "verdict": "PASS",
                "hypothesis_id": "RULE_STALE_SWEET",
                "oos_n": 100,
                "p_value": 0.001,
                "net_delta_bp": 50.0,
                # intentionally omit leave_top3_net_bp / PF
                "condition": {"feature": "spread_bp", "op": ">=", "threshold": 2.0},
            }
        ]
        self._write_ledger(records)
        _, summary = sync_ledger_to_shadow_rules(
            ledger_path=self.ledger_path,
            config_path=self.config_path,
            mm_research_dir=self.mm_research_dir,
        )
        with self.config_path.open("r", encoding="utf-8") as f:
            doc = json.load(f)
        self.assertEqual(len(doc.get("active_rules") or []), 0)
        self.assertEqual(summary["active_rules_count"], 0)

    def test_03_no_change_preserves_mtime(self) -> None:
        """3. ルール内容に変化がない2回目の実行では active_shadow_rules.json の mtime が更新されないこと。"""
        records = [
            {
                "verdict": "PASS",
                "hypothesis_id": "RULE_STATIC",
                "oos_n": 80,
                "p_value": 0.005,
                "net_delta_bp": 4.2,
                "leave_top3_net_bp": 1.5,
                "PF": 1.8,
                "condition": {"feature": "wobi_l1", "op": "<", "threshold": -0.2},
            }
        ]
        self._write_ledger(records)

        # First run creates file
        updated1, _ = sync_ledger_to_shadow_rules(
            ledger_path=self.ledger_path,
            config_path=self.config_path,
            mm_research_dir=self.mm_research_dir,
        )
        self.assertTrue(updated1)
        mtime_first = self.config_path.stat().st_mtime_ns

        time.sleep(0.05)

        # Second run with identical ledger
        updated2, summary2 = sync_ledger_to_shadow_rules(
            ledger_path=self.ledger_path,
            config_path=self.config_path,
            mm_research_dir=self.mm_research_dir,
        )
        self.assertFalse(updated2)
        self.assertEqual(summary2["status"], "NO_CHANGE")
        mtime_second = self.config_path.stat().st_mtime_ns

        self.assertEqual(mtime_first, mtime_second)

    def test_04_integration_with_rule_hot_reloader(self) -> None:
        """4. 出力された active_shadow_rules.json を Step 1 の RuleHotReloader でそのまま正常にロード・評価できること（結合確認）。"""
        records = [
            {
                "verdict": "PASS",
                "hypothesis_id": "VETO_INTEGRATION_TEST",
                "oos_n": 60,
                "p_value": 0.002,
                "net_delta_bp": 8.0,
                "leave_top3_net_bp": 2.0,
                "PF": 1.5,
                "condition": {
                    "feature": "cancel_spike_no_taker",
                    "op": ">",
                    "threshold": 0.30,
                },
            }
        ]
        self._write_ledger(records)

        sync_ledger_to_shadow_rules(
            ledger_path=self.ledger_path,
            config_path=self.config_path,
            mm_research_dir=self.mm_research_dir,
        )

        reloader = RuleHotReloader(config_path=self.config_path)
        self.assertEqual(len(reloader.active_veto_rules), 1)

        # Triggered veto (> 0.30)
        hit, rule_id = reloader.evaluate_shadow_veto({"cancel_spike_no_taker": 0.45})
        self.assertTrue(hit)
        self.assertEqual(rule_id, "VETO_INTEGRATION_TEST")

        # Not triggered (<= 0.30)
        hit, rule_id = reloader.evaluate_shadow_veto({"cancel_spike_no_taker": 0.20})
        self.assertFalse(hit)
        self.assertEqual(rule_id, "")

    def test_05_governance_lock_invariant(self) -> None:
        """5. 出力 JSON の governance_lock が常に LIVE='OFF', AUTO_APPLY_LIVE=false であること。"""
        records = [
            {
                "verdict": "PASS",
                "hypothesis_id": "RULE_GOV_CHECK",
                "oos_n": 40,
                "p_value": 0.02,
                "net_delta_bp": 1.2,
                "leave_top3_net_bp": 0.5,
                "PF": 1.5,
                "condition": {"feature": "spread_bp", "op": ">=", "threshold": 3.0},
            }
        ]
        self._write_ledger(records)

        sync_ledger_to_shadow_rules(
            ledger_path=self.ledger_path,
            config_path=self.config_path,
            mm_research_dir=self.mm_research_dir,
        )

        with self.config_path.open("r", encoding="utf-8") as f:
            doc = json.load(f)

        self.assertEqual(doc["target_env"], "UNIFIED_DRYRUN_SHADOW")
        gov = doc["governance_lock"]
        self.assertEqual(gov["LIVE"], "OFF")
        self.assertIs(gov["AUTO_APPLY_LIVE"], False)
        self.assertEqual(gov["WIRE"], "NO")
        self.assertEqual(gov["ENFORCE"], 0)

    def test_06_degradation_auto_rollback(self) -> None:
        """6. 実測で >=30サンプルかつ net_delta_bp < -0.5 となったルールが自動的に disabled_rules に移されること。"""
        records = [
            {
                "verdict": "PASS",
                "hypothesis_id": "RULE_DEGRADED",
                "oos_n": 50,
                "p_value": 0.01,
                "net_delta_bp": 3.0,
                "leave_top3_net_bp": 1.0,
                "PF": 1.5,
                "condition": {"feature": "spread_bp", "op": ">=", "threshold": 2.5},
            }
        ]
        self._write_ledger(records)

        # Write audit log indicating degradation (30 samples, net_delta_bp = -0.8)
        audit_file = self.mm_research_dir / "shadow_audit.jsonl"
        with audit_file.open("w", encoding="utf-8") as f:
            for _ in range(30):
                f.write(json.dumps({"rule_id": "RULE_DEGRADED", "net_delta_bp": -0.8}) + "\n")

        updated, summary = sync_ledger_to_shadow_rules(
            ledger_path=self.ledger_path,
            config_path=self.config_path,
            mm_research_dir=self.mm_research_dir,
        )

        with self.config_path.open("r", encoding="utf-8") as f:
            doc = json.load(f)

        self.assertEqual(len(doc["active_rules"]), 0)
        self.assertEqual(len(doc.get("disabled_rules", [])), 1)
        disabled_rule = doc["disabled_rules"][0]
        self.assertEqual(disabled_rule["rule_id"], "RULE_DEGRADED")
        self.assertFalse(disabled_rule["enabled"])
        self.assertEqual(disabled_rule["reason"], "DEGRADATION_ROLLBACK")

    def test_07_catalog_fallback_promotes_rule(self) -> None:
        """7. ledger レコードに condition がない場合、rule_catalog.json から補完して自動昇格できること。"""
        # Ledger record without condition
        records = [
            {
                "verdict": "PASS",
                "hypothesis_id": "RULE_WITHOUT_COND",
                "oos_n": 75,
                "p_value": 0.003,
                "net_delta_bp": 9.5,
                "leave_top3_net_bp": 3.0,
                "PF": 2.0,
            }
        ]
        self._write_ledger(records)

        # Catalog with condition for RULE_WITHOUT_COND
        catalog_path = self.base_path / "test_rule_catalog.json"
        cat_data = {
            "catalog": {
                "RULE_WITHOUT_COND": {
                    "rule_type": "ENTRY_VETO",
                    "condition": {
                        "feature": "fake_cancel_only",
                        "op": "==",
                        "threshold": 1.0,
                    },
                }
            }
        }
        with catalog_path.open("w", encoding="utf-8") as f:
            json.dump(cat_data, f)

        updated, summary = sync_ledger_to_shadow_rules(
            ledger_path=self.ledger_path,
            config_path=self.config_path,
            mm_research_dir=self.mm_research_dir,
            catalog_path=catalog_path,
        )

        self.assertTrue(updated)
        self.assertEqual(summary["active_rules_count"], 1)

        with self.config_path.open("r", encoding="utf-8") as f:
            doc = json.load(f)

        self.assertEqual(len(doc["active_rules"]), 1)
        r = doc["active_rules"][0]
        self.assertEqual(r["rule_id"], "RULE_WITHOUT_COND")
        self.assertEqual(r["condition"]["feature"], "fake_cancel_only")
        self.assertEqual(r["condition"]["threshold"], 1.0)

    def test_07_prefix_feature_dedupe_keeps_latest_and_admits_inventory(self) -> None:
        """Timestamp clones of same prefix/features collapse; InventoryHazard gets a slot."""
        vacuum_conds = [
            {"feature": "bid_depth_decay_1s", "op": "<=", "threshold": 0.0463},
            {"feature": "wobi_velocity_1s", "op": "<=", "threshold": -0.009},
            {"feature": "bid_depth_decay_1s", "op": ">", "threshold": -0.0751},
        ]
        inv_conds = [
            {"feature": "hold_sec", "op": ">=", "threshold": 15.0},
            {"feature": "drawdown_bp", "op": ">=", "threshold": 2.0},
            {"feature": "mfe_recovery_bp", "op": "<=", "threshold": 0.5},
        ]
        records = []
        for ts in (
            "20261113_150725",
            "20261113_204823",
            "20261114_024824",
            "20261114_084827",
            "20261114_144829",
        ):
            records.append(
                {
                    "verdict": "PASS",
                    "hypothesis_id": f"ML_VACUUM_VETO_{ts}",
                    "oos_n": 3448,
                    "p_value": 0.00053,
                    "net_delta_bp": 1285.5918,
                    "leave_top3_net_bp": 10.0,
                    "PF": 2.0,
                    "features": ["bid_depth_decay_1s", "wobi_velocity_1s"],
                    "conditions": vacuum_conds,
                }
            )
        records.append(
            {
                "verdict": "PASS",
                "hypothesis_id": "ML_INVENTORY_HAZARD_20261114_144829",
                "oos_n": 94,
                "p_value": 1.34e-24,
                "net_delta_bp": 203.7249,
                "leave_top3_net_bp": 5.0,
                "PF": 1.8,
                "features": ["hold_sec", "drawdown_bp", "mfe_recovery_bp"],
                "conditions": inv_conds,
            }
        )
        self._write_ledger(records)
        # empty critic rejected
        rej = self.base_path / "critic_rejected_rules.json"
        rej.write_text(json.dumps({"schema_version": "1.0", "rejected_rules": {}}), encoding="utf-8")

        updated, summary = sync_ledger_to_shadow_rules(
            ledger_path=self.ledger_path,
            config_path=self.config_path,
            mm_research_dir=self.mm_research_dir,
            max_rules=5,
            critic_rejected_path=rej,
        )
        self.assertTrue(updated)
        with self.config_path.open("r", encoding="utf-8") as f:
            doc = json.load(f)
        ids = [r["rule_id"] for r in doc["active_rules"]]
        vacuum_ids = [i for i in ids if i.startswith("ML_VACUUM_VETO")]
        inv_ids = [i for i in ids if i.startswith("ML_INVENTORY_HAZARD")]
        self.assertEqual(len(vacuum_ids), 1, ids)
        self.assertEqual(vacuum_ids[0], "ML_VACUUM_VETO_20261114_144829")
        self.assertEqual(inv_ids, ["ML_INVENTORY_HAZARD_20261114_144829"])
        self.assertEqual(summary["active_rules_count"], 2)


if __name__ == "__main__":
    unittest.main()
