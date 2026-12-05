#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Phase A: IH pin / LUT collapse / daily separation / shadow eval log."""
from __future__ import annotations

import json
import math
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False

from scripts.research.unified_critic_sentinel import UnifiedCriticSentinel
from scripts.unified.rule_hot_reloader import RuleHotReloader, append_shadow_eval_event
from scripts.research.shadow_counterfactual_1h import format_cf_line as cf_format


JST = timezone(timedelta(hours=9))


class TestPhaseAIhInstruments(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_01_format_badskip_pct_zero_trig(self) -> None:
        line = cf_format(
            "InventoryHazard",
            "ML_INVENTORY_HAZARD_X",
            {
                "triggered_count": 0,
                "saved_bp": 0.0,
                "remaining_net_bp": -1.5,
                "bad_skip_count": 0,
            },
        )
        self.assertIn("BadSkip%=0.0% (n=0)", line)
        self.assertIn("Remaining Net=", line)
        self.assertIn("Saved=", line)

    def test_02_hot_reloader_loads_pin_without_evidence(self) -> None:
        cfg = self.base / "active_shadow_rules.json"
        log = self.base / "unified_shadow_eval.jsonl"
        doc = {
            "schema_version": "1.0",
            "target_env": "UNIFIED_DRYRUN_SHADOW",
            "governance_lock": {
                "WIRE": "NO",
                "ENFORCE": 0,
                "LIVE": "OFF",
                "AUTO_APPLY_LIVE": False,
            },
            "active_rules": [
                {
                    "rule_id": "ML_INVENTORY_HAZARD_20261123_085100",
                    "rule_type": "EXIT_HAZARD",
                    "enabled": True,
                    "shadow_lane_pin": True,
                    "enforce": 0,
                    "conditions": [
                        {"feature": "hold_sec", "op": ">=", "threshold": 10.0},
                        {"feature": "p_hardstop", "op": ">=", "threshold": 0.65},
                    ],
                }
            ],
        }
        cfg.write_text(json.dumps(doc), encoding="utf-8")
        reloader = RuleHotReloader(cfg, eval_log_path=log)
        self.assertEqual(len(reloader.active_observe_rules), 1)
        self.assertEqual(len(reloader.active_veto_rules), 0)
        self.assertTrue(log.exists())
        row = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(row["event"], "RULE_HOT_RELOAD")
        self.assertIn("ML_INVENTORY_HAZARD_20261123_085100", row["inventory_hazard_ids"])

    def test_03_sentinel_lut_collapse_and_pin_drop(self) -> None:
        lut = self.base / "distilled_policy_lut.json"
        rules = self.base / "active_shadow_rules.json"
        eval_log = self.base / "unified_shadow_eval.jsonl"
        # collapsed LUT
        lut.write_text(
            json.dumps(
                {
                    "governance_lock": {
                        "WIRE": "NO",
                        "ENFORCE": 0,
                        "LIVE": "OFF",
                        "AUTO_APPLY_LIVE": False,
                    },
                    "inventory_hazard": {
                        "exit_p_threshold": 0.65,
                        "table_n": 4,
                        "calibration": {"lut_max_p": 0.0001, "method": "test"},
                        "table": {
                            "0:0:0": {"p_hardstop": 0.0001},
                            "0:0:1": {"p_hardstop": 0.0001},
                            "0:1:0": {"p_hardstop": 0.0001},
                            "0:1:1": {"p_hardstop": 0.0001},
                        },
                    },
                }
            ),
            encoding="utf-8",
        )
        rules.write_text(
            json.dumps(
                {
                    "target_env": "UNIFIED_DRYRUN_SHADOW",
                    "governance_lock": {
                        "WIRE": "NO",
                        "ENFORCE": 0,
                        "LIVE": "OFF",
                        "AUTO_APPLY_LIVE": False,
                    },
                    "active_rules": [],
                }
            ),
            encoding="utf-8",
        )
        # stale eval log (3h old)
        eval_log.write_text("{}\n", encoding="utf-8")
        old = (datetime.now(JST) - timedelta(hours=3)).timestamp()
        import os

        os.utime(eval_log, (old, old))

        s = UnifiedCriticSentinel(active_rules_path=rules)
        res = s.audit_ih_instrument_health(lut_path=lut, shadow_eval_path=eval_log)
        self.assertFalse(res["ok"])
        cats = {a["category"] for a in s.alerts}
        self.assertIn("LUT_COLLAPSE_DETECTED", cats)
        self.assertIn("SHADOW_PIN_DROPPED", cats)
        self.assertIn("SHADOW_EVAL_STALLED", cats)

    def test_04_sentinel_healthy_instruments(self) -> None:
        lut = self.base / "distilled_policy_lut.json"
        rules = self.base / "active_shadow_rules.json"
        eval_log = self.base / "unified_shadow_eval.jsonl"
        table = {
            f"{i}:{j}:{k}": {"p_hardstop": round(0.05 + (i * 16 + j * 4 + k) * (0.87 / 63.0), 4)}
            for i in range(4)
            for j in range(4)
            for k in range(4)
        }
        ps = [v["p_hardstop"] for v in table.values()]
        self.assertGreaterEqual(max(ps), 0.50)
        lut.write_text(
            json.dumps(
                {
                    "governance_lock": {
                        "WIRE": "NO",
                        "ENFORCE": 0,
                        "LIVE": "OFF",
                        "AUTO_APPLY_LIVE": False,
                    },
                    "inventory_hazard": {
                        "exit_p_threshold": 0.65,
                        "table_n": 64,
                        "calibration": {"lut_max_p": max(ps), "method": "test"},
                        "table": table,
                    },
                }
            ),
            encoding="utf-8",
        )
        rules.write_text(
            json.dumps(
                {
                    "target_env": "UNIFIED_DRYRUN_SHADOW",
                    "governance_lock": {
                        "WIRE": "NO",
                        "ENFORCE": 0,
                        "LIVE": "OFF",
                        "AUTO_APPLY_LIVE": False,
                    },
                    "active_rules": [
                        {
                            "rule_id": "ML_INVENTORY_HAZARD_20261123_085100",
                            "enabled": True,
                            "shadow_lane_pin": True,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        append_shadow_eval_event({"event": "TEST_HEARTBEAT"}, path=eval_log)
        s = UnifiedCriticSentinel(active_rules_path=rules)
        res = s.audit_ih_instrument_health(lut_path=lut, shadow_eval_path=eval_log)
        self.assertTrue(res["ok"])
        self.assertEqual(res["pinned_count"], 1)
        self.assertGreaterEqual(float(res["lut_max_p"]), 0.50)


if __name__ == "__main__":
    unittest.main()
