# -*- coding: utf-8 -*-
"""Tests for Entry-Aware Exit — no entry veto; regime-threshold switching; PIN intact."""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path("/home/azureuser/antigravity")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

from antigravity.quant_pipeline.distilled_policy import (  # noqa: E402
    AUTO_APPLY_LIVE,
    ENFORCE,
    LIVE,
    WIRE,
    decide_ih_exit_mode,
    decide_ih_exit_mode_for_regime,
    thresholds_for_entry_regime,
)


class _FakeLUT:
    hazard_valid = True

    def evaluate_inventory_hazard(self, hold_sec, drawdown_bp, mfe_recovery_bp):
        # High hazard when drawdown large
        p = 0.80 if float(drawdown_bp) >= 2.0 else 0.40
        return {
            "hazard_valid": True,
            "p_hardstop": p,
            "exit_p_threshold": 0.65,
        }


class TestEntryAwareExit(unittest.TestCase):
    def test_governance_lock(self) -> None:
        self.assertEqual(WIRE, "NO")
        self.assertEqual(ENFORCE, 0)
        self.assertEqual(LIVE, "OFF")
        self.assertIs(AUTO_APPLY_LIVE, False)

    def test_entry_skip_n_always_zero_in_oos_artifact(self) -> None:
        p = ROOT / "data" / "audit" / "entry_aware_exit_oos.json"
        self.assertTrue(p.exists())
        doc = json.loads(p.read_text(encoding="utf-8"))
        for name, pol in (doc.get("policies") or {}).items():
            self.assertEqual(int(pol.get("Skip_N", -1)), 0, msg=name)
        self.assertFalse(bool((doc.get("wire_decision") or {}).get("lane_b_wire")))

    def test_thresholds_by_regime(self) -> None:
        fav = thresholds_for_entry_regime("FAVORABLE")
        neu = thresholds_for_entry_regime("NEUTRAL")
        tox = thresholds_for_entry_regime("TOXIC_INLET")
        self.assertEqual(fav["min_hold_sec"], 15.0)
        self.assertEqual(fav["exit_p_threshold"], 0.72)
        self.assertIsNone(fav["contev_maker_lt"])
        self.assertEqual(neu["min_hold_sec"], 10.0)
        self.assertEqual(neu["exit_p_threshold"], 0.65)
        self.assertEqual(tox["min_hold_sec"], 5.0)
        self.assertEqual(tox["exit_p_threshold"], 0.55)
        self.assertEqual(tox["contev_maker_lt"], 0.3)

    def test_regime_switches_exit_mode(self) -> None:
        lut = _FakeLUT()
        # hold=12, mild dd → p=0.40; ContEV with mfe=0 → -1.4
        # FAVORABLE: min_hold=15 → None
        m_f, _, _ = decide_ih_exit_mode_for_regime(
            12.0, 0.5, 0.0, "FAVORABLE", lut=lut
        )
        self.assertIsNone(m_f)
        # NEUTRAL: hold>=10, p=0.40 < 0.65, ContEV<0 → MAKER
        m_n, _, _ = decide_ih_exit_mode_for_regime(
            12.0, 0.5, 0.0, "NEUTRAL", lut=lut
        )
        self.assertEqual(m_n, "MAKER")
        # TOXIC: hold=6 (>=5), p=0.80 >= 0.55 → CROSS
        m_t, _, _ = decide_ih_exit_mode_for_regime(
            6.0, 3.0, 0.0, "TOXIC_INLET", lut=lut
        )
        self.assertEqual(m_t, "CROSS")
        # Standard path unchanged API
        m_s, _, _ = decide_ih_exit_mode(12.0, 0.5, 0.0, lut=lut)
        self.assertEqual(m_s, "MAKER")

    def test_pin_intact(self) -> None:
        rules_path = ROOT / "data" / "config" / "active_shadow_rules.json"
        doc = json.loads(rules_path.read_text(encoding="utf-8"))
        pinned = [
            r
            for r in (doc.get("active_rules") or [])
            if isinstance(r, dict)
            and (
                r.get("shadow_lane_pin")
                or str(r.get("rule_id") or "").startswith("ML_INVENTORY_HAZARD")
            )
        ]
        self.assertGreaterEqual(len(pinned), 1)
        self.assertTrue(
            any("ML_INVENTORY_HAZARD_20261123_085100" in str(r.get("rule_id")) for r in pinned)
        )


if __name__ == "__main__":
    unittest.main()
