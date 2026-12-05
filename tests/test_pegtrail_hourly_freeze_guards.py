#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests: PegTrail BRAKED N=0 + Sentinel STALE_REPORT_FREEZE."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

VENV_SITE = ROOT / "venv" / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
if VENV_SITE.exists() and str(VENV_SITE) not in sys.path:
    sys.path.insert(0, str(VENV_SITE))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

from bots.apex_micro import run_shadow_hourly as rsh  # noqa: E402
from scripts.research.unified_critic_sentinel import UnifiedCriticSentinel  # noqa: E402


class TestPegTrailHourlyBraked(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.out = self.base / "apex"
        self.out.mkdir(parents=True)
        self.rules = self.base / "active_alpha_rules.json"
        self.rules.write_text(
            json.dumps(
                {
                    "LIVE": "OFF",
                    "entry_enabled": False,
                    "entry_enabled_reason": "auto-brake test",
                    "exit": {
                        "trail_arm_bp": 5.5,
                        "trail_drop_bp": 1.75,
                        "tp_bp": 12.0,
                        "sl_bp": -4.5,
                        "max_hold_ms": 200000,
                    },
                }
            ),
            encoding="utf-8",
        )
        self.hourly = self.out / "shadow_hourly.jsonl"
        self.state = self.out / "shadow_hourly_state.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_braked_never_returns_stale_scores(self) -> None:
        with patch.object(rsh, "RULES", self.rules), patch.object(
            rsh, "OUT_DIR", self.out
        ), patch.object(rsh, "HOURLY_LOG", self.hourly), patch.object(
            rsh, "STATE", self.state
        ), patch.object(rsh, "assert_live_blocked", lambda *_a, **_k: None):
            row = rsh.run_hourly(Path("/nonexistent.parquet"))
        self.assertEqual(row["n"], 0)
        self.assertIsNone(row["pf"])
        self.assertEqual(row["net_bp"], 0.0)
        self.assertEqual(row["status"], "BRAKED")
        self.assertEqual(row["verdict"], "BRAKED")
        self.assertFalse(row["entry_enabled"])
        self.assertIn("window_start_jst", row)
        self.assertIn("window_end_jst", row)
        self.assertEqual(row["sample_count"], 0)
        # Must not echo historical frozen constants
        self.assertNotEqual(row.get("n"), 52)
        text = self.hourly.read_text(encoding="utf-8")
        self.assertIn('"status": "BRAKED"', text)
        self.assertNotIn("0.9264", text)

    def test_entry_true_zero_trades_is_zero_signal_not_braked(self) -> None:
        self.rules.write_text(
            json.dumps(
                {
                    "LIVE": "OFF",
                    "entry_enabled": True,
                    "entry_enabled_reason": "test unbraked",
                    "exit": {
                        "trail_arm_bp": 5.5,
                        "trail_drop_bp": 1.75,
                        "tp_bp": 12.0,
                        "sl_bp": -4.5,
                        "max_hold_ms": 200000,
                    },
                }
            ),
            encoding="utf-8",
        )
        with patch.object(rsh, "RULES", self.rules), patch.object(
            rsh, "OUT_DIR", self.out
        ), patch.object(rsh, "HOURLY_LOG", self.hourly), patch.object(
            rsh, "STATE", self.state
        ), patch.object(rsh, "assert_live_blocked", lambda *_a, **_k: None), patch.object(
            rsh, "_load_live_window", return_value=(__import__("pandas").DataFrame(), "EMPTY")
        ), patch.object(
            rsh, "_load_fallback_parquet", return_value=(__import__("pandas").DataFrame(), "EMPTY")
        ):
            row = rsh.run_hourly(Path("/nonexistent.parquet"))
        self.assertEqual(row["n"], 0)
        self.assertTrue(row["entry_enabled"])
        self.assertEqual(row["status"], "ZERO_SIGNAL")
        self.assertNotEqual(row["status"], "BRAKED")


class TestStaleReportFreeze(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.shadow = self.base / "shadow_hourly.jsonl"
        self.digest = self.base / "digest_history.jsonl"
        self.ledger = self.base / "unified_ledger.jsonl"
        self.snap = self.base / "unified_hourly_boundary.jsonl"
        self.rejected = self.base / "critic_rejected_rules.json"
        self.active = self.base / "active_shadow_rules.json"
        self.gov = self.base / "gov.json"
        self.fim = self.base / "fim.json"
        self.slog = self.base / "sentinel.jsonl"
        self.dataset = self.base / "ds.parquet"
        self.rejected.write_text("{}", encoding="utf-8")
        self.active.write_text(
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
        self.gov.write_text("{}", encoding="utf-8")
        # empty dataset for critic path
        import pandas as pd

        pd.DataFrame(
            {
                "timestamp": [1, 2, 3],
                "mid_price": [1.0, 1.0, 1.0],
                "delta_mid_5s": [0.0, 0.0, 0.0],
            }
        ).to_parquet(self.dataset)
        frozen = {
            "ts_jst": "2026-11-13T17:00:00+09:00",
            "n": 52,
            "pf": 0.9264,
            "net_bp": -12.3819,
            "window": {"tmin": 1794534501180, "tmax": 1794538101180, "rows": 3549},
        }
        frozen2 = dict(frozen)
        frozen2["ts_jst"] = "2026-11-13T18:00:00+09:00"
        with self.shadow.open("w", encoding="utf-8") as f:
            f.write(json.dumps(frozen) + "\n")
            f.write(json.dumps(frozen2) + "\n")
        self.ledger.write_text("", encoding="utf-8")
        self.snap.write_text("", encoding="utf-8")
        self.digest.write_text("", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_freeze_detector_fires(self) -> None:
        sentinel = UnifiedCriticSentinel(
            ledger_path=self.base / "experiment_ledger.jsonl",
            rejected_path=self.rejected,
            active_rules_path=self.active,
            gov_baseline_path=self.gov,
            fim_baseline_path=self.fim,
            sentinel_log_path=self.slog,
            dataset_path=self.dataset,
            shadow_hourly_path=self.shadow,
            digest_history_path=self.digest,
            unified_ledger_path=self.ledger,
            unified_hour_snap_path=self.snap,
        )
        (self.base / "experiment_ledger.jsonl").write_text("", encoding="utf-8")
        res = sentinel.audit_stale_report_freeze()
        self.assertGreaterEqual(res["freeze_count"], 1)
        cats = [a["category"] for a in sentinel.alerts]
        self.assertIn("STALE_REPORT_FREEZE", cats)


if __name__ == "__main__":
    unittest.main()
