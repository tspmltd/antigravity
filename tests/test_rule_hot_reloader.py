#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_rule_hot_reloader.py — Unit Tests for RuleHotReloader."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False, "GOVERNANCE_VIOLATION"

from scripts.unified.rule_hot_reloader import RuleHotReloader


class TestRuleHotReloader(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.config_path = Path(self.tmp_dir.name) / "test_active_rules.json"

        self.valid_base_doc = {
            "schema_version": "1.0",
            "target_env": "UNIFIED_DRYRUN_SHADOW",
            "governance_lock": {
                "WIRE": "NO",
                "ENFORCE": 0,
                "LIVE": "OFF",
                "AUTO_APPLY_LIVE": False,
            },
            "updated_at_jst": "2026-11-13T13:48:00+09:00",
            "active_rules": [
                {
                    "rule_id": "VETO_QUEUE_DECAY_15PCT",
                    "rule_type": "ENTRY_VETO",
                    "enabled": True,
                    "condition": {
                        "feature": "bid_depth_decay_1s",
                        "op": "<=",
                        "threshold": -0.15,
                    },
                    "evidence": {
                        "oos_n": 100,
                        "p_value": 0.001,
                        "net_delta_bp": 12.5,
                    },
                }
            ],
        }

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _write_json(self, doc: dict) -> None:
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(doc, f)

    def test_01_valid_rule_loaded_successfully(self) -> None:
        """1. 初回ロードで有効ルール（oos_n >= 30, p < 0.05, net_delta_bp > 0）が正しく読み込まれること。"""
        self._write_json(self.valid_base_doc)
        reloader = RuleHotReloader(self.config_path)
        self.assertEqual(len(reloader.active_veto_rules), 1)
        self.assertEqual(reloader.active_veto_rules[0]["rule_id"], "VETO_QUEUE_DECAY_15PCT")
        self.assertEqual(reloader.active_veto_rules[0]["threshold"], -0.15)

    def test_02_invalid_evidence_rules_rejected(self) -> None:
        """2. oos_n < 30 または p >= 0.05 の不正ルールが自動的に弾かれること。"""
        doc = dict(self.valid_base_doc)
        doc["active_rules"] = [
            # Invalid oos_n (< 30)
            {
                "rule_id": "REJECT_N_LOW",
                "enabled": True,
                "condition": {"feature": "spread_bp", "op": ">=", "threshold": 2.5},
                "evidence": {"oos_n": 29, "p_value": 0.01, "net_delta_bp": 5.0},
            },
            # Invalid p_value (>= 0.05)
            {
                "rule_id": "REJECT_P_HIGH",
                "enabled": True,
                "condition": {"feature": "spread_bp", "op": ">=", "threshold": 2.5},
                "evidence": {"oos_n": 50, "p_value": 0.05, "net_delta_bp": 5.0},
            },
            # Invalid net_delta_bp (<= 0)
            {
                "rule_id": "REJECT_NET_DELTA_ZERO",
                "enabled": True,
                "condition": {"feature": "spread_bp", "op": ">=", "threshold": 2.5},
                "evidence": {"oos_n": 50, "p_value": 0.01, "net_delta_bp": 0.0},
            },
        ]
        self._write_json(doc)
        reloader = RuleHotReloader(self.config_path)
        self.assertEqual(len(reloader.active_veto_rules), 0)

    def test_03_governance_tampering_fail_closed(self) -> None:
        """3. LIVE != 'OFF' または AUTO_APPLY_LIVE == True に改ざんされた JSON を検知した際、読み込みを拒否し直前の正常ルールを維持すること（Fail-Closed）。"""
        self._write_json(self.valid_base_doc)
        reloader = RuleHotReloader(self.config_path, check_interval_sec=0.0)
        self.assertEqual(len(reloader.active_veto_rules), 1)

        # Tampering LIVE = ON
        tampered_doc = dict(self.valid_base_doc)
        tampered_doc["governance_lock"] = {
            "WIRE": "YES",
            "ENFORCE": 1,
            "LIVE": "ON",
            "AUTO_APPLY_LIVE": True,
        }
        time.sleep(0.01)
        self._write_json(tampered_doc)

        res = reloader.maybe_reload(now_ts=time.time() + 10.0)
        self.assertFalse(res)
        # Verify previous state preserved
        self.assertEqual(len(reloader.active_veto_rules), 1)
        self.assertEqual(reloader.active_veto_rules[0]["rule_id"], "VETO_QUEUE_DECAY_15PCT")

    def test_04_corrupted_json_fail_closed(self) -> None:
        """4. 壊れた JSON（構文エラー）でも例外で落ちず直前状態を維持すること。"""
        self._write_json(self.valid_base_doc)
        reloader = RuleHotReloader(self.config_path, check_interval_sec=0.0)
        self.assertEqual(len(reloader.active_veto_rules), 1)

        time.sleep(0.01)
        with open(self.config_path, "w", encoding="utf-8") as f:
            f.write("{ INVALID JSON CORRUPTED ...")

        res = reloader.maybe_reload(now_ts=time.time() + 10.0)
        self.assertFalse(res)
        self.assertEqual(len(reloader.active_veto_rules), 1)

    def test_05_mtime_unmodified_skips_reload(self) -> None:
        """5. mtime 未変更時はファイルを再読込せずスキップすること。"""
        self._write_json(self.valid_base_doc)
        reloader = RuleHotReloader(self.config_path, check_interval_sec=0.0)
        self.assertEqual(len(reloader.active_veto_rules), 1)

        # Immediate call with same mtime
        res = reloader.maybe_reload(now_ts=time.time() + 10.0)
        self.assertFalse(res)

    def test_06_evaluate_shadow_veto_accuracy(self) -> None:
        """6. evaluate_shadow_veto が閾値条件通り (True, rule_id) / (False, "") を返すこと。"""
        self._write_json(self.valid_base_doc)
        reloader = RuleHotReloader(self.config_path)

        # Triggered (decay <= -0.15)
        hit, rule = reloader.evaluate_shadow_veto({"bid_depth_decay_1s": -0.20})
        self.assertTrue(hit)
        self.assertEqual(rule, "VETO_QUEUE_DECAY_15PCT")

        # Boundary Triggered (decay == -0.15)
        hit, rule = reloader.evaluate_shadow_veto({"bid_depth_decay_1s": -0.15})
        self.assertTrue(hit)
        self.assertEqual(rule, "VETO_QUEUE_DECAY_15PCT")

        # Not triggered (decay > -0.15)
        hit, rule = reloader.evaluate_shadow_veto({"bid_depth_decay_1s": -0.10})
        self.assertFalse(hit)
        self.assertEqual(rule, "")

        # Missing feature
        hit, rule = reloader.evaluate_shadow_veto({"other_feature": 1.0})
        self.assertFalse(hit)
        self.assertEqual(rule, "")


if __name__ == "__main__":
    unittest.main()
