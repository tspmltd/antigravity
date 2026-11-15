#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_autonomous_3h_reviewer.py — Unit tests for 3h autonomous review."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

from scripts.research import autonomous_3h_reviewer as rev  # noqa: E402


class TestAutonomous3hReviewer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.rules = self.base / "active_shadow_rules.json"
        self.lut = self.base / "distilled_policy_lut.json"
        self.audit = self.base / "autonomous_3h_review.jsonl"
        self.epoch = self.base / "unified_ab_epoch.json"
        self.rules.write_text(
            json.dumps(
                {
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
                            "rule_id": "ML_INVENTORY_HAZARD_TEST",
                            "rule_type": "EXIT_HAZARD",
                            "enabled": True,
                            "conditions": [
                                {"feature": "hold_sec", "op": ">=", "threshold": 10.0}
                            ],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        self.lut.write_text(
            json.dumps(
                {
                    "governance_lock": {
                        "WIRE": "NO",
                        "ENFORCE": 0,
                        "LIVE": "OFF",
                        "AUTO_APPLY_LIVE": False,
                    },
                    "reservation_skew": {
                        "default_offset_adjust_bp": -0.25,
                        "table": {"0:0": {"offset_adjust_bp": -0.5}},
                    },
                    "inventory_hazard": {
                        "default_p_hardstop": 0.2,
                        "exit_p_threshold": 0.65,
                        "table": {"1:1:1": {"p_hardstop": 0.8}},
                    },
                    "entry_veto_enabled": False,
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_01_governance_immutable(self) -> None:
        self.assertEqual(rev.WIRE, "NO")
        self.assertEqual(rev.ENFORCE, 0)
        self.assertEqual(rev.LIVE, "OFF")
        self.assertIs(rev.AUTO_APPLY_LIVE, False)
        rev._assert_gov()

    def test_02_degraded_ab_triggers_lut_rollback(self) -> None:
        ab = {
            "n": 40,
            "n_cum": 40,
            "delta_bp_3h": -35.0,
            "cum_delta_bp": -40.0,
            "line": "UNIFIED A/B 3h: N=40 | 3h Δ=-35.00bp | Cum Δ=-40.00bp | LIVE=OFF",
            "wr_hold_diffs": {},
            "window_start_jst": "2026-11-15T09:00:00+09:00",
            "window_end_jst": "2026-11-15T12:00:00+09:00",
        }
        cf = {
            "rules": [
                {
                    "rule_id": "ML_INVENTORY_HAZARD_TEST",
                    "trig": 5,
                    "saved_bp": 1.0,
                    "bad_skip": 0,
                    "bad_skip_pct": 0.0,
                }
            ]
        }
        # patch epoch path via reset call inside cycle — pass lut via maybe path
        # Use run_review_cycle with overrides; patch LUT/rules paths by monkeypatch module consts
        rec = rev.run_review_cycle(
            rules_path=self.rules,
            lut_path=self.lut,
            audit_path=self.audit,
            epoch_path=self.epoch,
            ab_override=ab,
            cf_override=cf,
            retrain=False,
            restart_sync=False,
            send_discord=False,
            dry_run=False,
            run_factory=False,
        )

        actions = [a.get("action") for a in rec.get("actions") or []]
        self.assertIn("AUTO_AB_ROLLBACK_3H", actions)
        lut = json.loads(self.lut.read_text(encoding="utf-8"))
        self.assertEqual(lut["reservation_skew"]["default_offset_adjust_bp"], 0.0)
        self.assertEqual(lut["reservation_skew"]["table"]["0:0"]["offset_adjust_bp"], 0.0)
        self.assertGreaterEqual(float(lut["inventory_hazard"]["exit_p_threshold"]), 1.0)
        self.assertEqual(lut["governance_lock"]["LIVE"], "OFF")
        self.assertIs(lut["governance_lock"]["AUTO_APPLY_LIVE"], False)
        self.assertTrue(self.epoch.exists())

    def test_03_healthy_ab_is_no_change(self) -> None:
        ab = {
            "n": 40,
            "n_cum": 40,
            "delta_bp_3h": 12.5,
            "cum_delta_bp": 50.0,
            "line": "UNIFIED A/B 3h: N=40 | 3h Δ=+12.50bp | Cum Δ=+50.00bp | LIVE=OFF",
            "wr_hold_diffs": {},
            "window_start_jst": "2026-11-15T09:00:00+09:00",
            "window_end_jst": "2026-11-15T12:00:00+09:00",
        }
        cf = {
            "rules": [
                {
                    "rule_id": "ML_INVENTORY_HAZARD_TEST",
                    "trig": 5,
                    "saved_bp": 3.0,
                    "bad_skip": 0,
                    "bad_skip_pct": 0.0,
                }
            ]
        }
        rec = rev.run_review_cycle(
            rules_path=self.rules,
            lut_path=self.lut,
            audit_path=self.audit,
            epoch_path=self.epoch,
            ab_override=ab,
            cf_override=cf,
            retrain=False,
            restart_sync=False,
            send_discord=False,
            dry_run=False,
            run_factory=False,
        )

        self.assertEqual(rec.get("action_label"), "NO_CHANGE")
        self.assertEqual(rec["actions"][0]["action"], "NO_CHANGE")
        lut = json.loads(self.lut.read_text(encoding="utf-8"))
        # unchanged treatment offsets
        self.assertEqual(lut["reservation_skew"]["default_offset_adjust_bp"], -0.25)
        self.assertEqual(rev.LIVE, "OFF")
        self.assertEqual(rev.WIRE, "NO")
        self.assertEqual(rev.ENFORCE, 0)
        self.assertIs(rev.AUTO_APPLY_LIVE, False)

    def test_04_purge_losing_cf_rule(self) -> None:
        cf = {
            "rules": [
                {
                    "rule_id": "ML_INVENTORY_HAZARD_TEST",
                    "trig": 15,
                    "saved_bp": -5.0,
                    "bad_skip": 8,
                    "bad_skip_pct": 53.3,
                }
            ]
        }
        actions = rev.purge_losing_shadow_rules(cf, self.rules)
        self.assertEqual(len(actions), 1)
        self.assertEqual(actions[0]["action"], "AUTO_PURGED_3H")
        doc = json.loads(self.rules.read_text(encoding="utf-8"))
        rule = doc["active_rules"][0]
        self.assertFalse(rule["enabled"])
        self.assertEqual(rule["status"], "AUTO_PURGED_3H")
        self.assertEqual(doc["governance_lock"]["LIVE"], "OFF")


if __name__ == "__main__":
    unittest.main()
