#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_sentinel_stale_clone_gates.py — Audit 5–7 + BASE↔PROT exclusion."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

VENV_SITE = (
    ROOT
    / "venv"
    / "lib"
    / f"python{sys.version_info.major}.{sys.version_info.minor}"
    / "site-packages"
)
if VENV_SITE.exists() and str(VENV_SITE) not in sys.path:
    sys.path.insert(0, str(VENV_SITE))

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

os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

from scripts.research.audit_agent_work import (  # noqa: E402
    check_sentinel_and_elite_integrity,
)
from scripts.research.unified_critic_sentinel import (  # noqa: E402
    UnifiedCriticSentinel,
    is_legitimate_base_prot_pair,
)

JST = timezone(timedelta(hours=9))


class TestLegitimatePairHelper(unittest.TestCase):
    def test_base_prot_and_mlb_excluded(self) -> None:
        self.assertTrue(is_legitimate_base_prot_pair("VR1", "VR1_PROT"))
        self.assertTrue(is_legitimate_base_prot_pair("VR1_PROT", "VR1"))
        self.assertTrue(is_legitimate_base_prot_pair("MS1_D1xS10", "MS1_D1xS10_PROT"))
        self.assertTrue(is_legitimate_base_prot_pair("MS1x2_PROT", "MS1x2_PROT_MLB"))
        self.assertFalse(is_legitimate_base_prot_pair("MS1x2_PROT", "CH_CLONE_X"))
        self.assertFalse(is_legitimate_base_prot_pair("VR1", "MS1x2"))


class TestSentinelStaleCloneGates(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.head = self.base / "head_of_agent"
        self.head.mkdir(parents=True)
        self.digest = self.base / "digest.jsonl"
        self.digest.write_text("", encoding="utf-8")
        self.unified = self.base / "unified_ledger.jsonl"
        self.unified.write_text("", encoding="utf-8")
        self.arena = self.base / "arena_registry.json"
        self.arena.write_text(
            json.dumps(
                {
                    "governance_lock": {
                        "WIRE": "NO",
                        "ENFORCE": 0,
                        "LIVE": "OFF",
                        "AUTO_APPLY_LIVE": False,
                    },
                    "active": [],
                    "promoted_hold": [],
                    "max_slots": 0,
                }
            ),
            encoding="utf-8",
        )
        self.now = datetime(2026, 11, 21, 21, 0, tzinfo=JST)  # Saturday
        # Fresh daily artifacts
        for name in (
            "latest_daily_report.json",
            "latest_daily_metrics.json",
            "latest_improvements.json",
        ):
            (self.head / name).write_text(
                json.dumps(
                    {
                        "ts_jst": (self.now - timedelta(hours=2)).isoformat(),
                        "title": name,
                        "fields": [],
                    }
                ),
                encoding="utf-8",
            )

        self.sentinel_log = self.base / "sentinel_audit_log.jsonl"
        self.fim = self.base / "fim.json"
        self.ledger = self.base / "experiment_ledger.jsonl"
        self.ledger.write_text("", encoding="utf-8")
        self.rejected = self.base / "critic_rejected_rules.json"
        self.rejected.write_text("{}", encoding="utf-8")
        self.active = self.base / "active_shadow_rules.json"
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
                    "rules": [],
                }
            ),
            encoding="utf-8",
        )
        self.gov = self.base / "gov.json"
        self.gov.write_text("{}", encoding="utf-8")
        self.shadow = self.base / "shadow_hourly.jsonl"
        self.shadow.write_text("", encoding="utf-8")
        self.snap = self.base / "unified_hourly_boundary.jsonl"
        self.snap.write_text("", encoding="utf-8")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _sentinel(self, **kwargs) -> UnifiedCriticSentinel:
        defaults = dict(
            ledger_path=self.ledger,
            rejected_path=self.rejected,
            active_rules_path=self.active,
            gov_baseline_path=self.gov,
            fim_baseline_path=self.fim,
            sentinel_log_path=self.sentinel_log,
            shadow_hourly_path=self.shadow,
            digest_history_path=self.digest,
            unified_ledger_path=self.unified,
            unified_hour_snap_path=self.snap,
            head_of_agent_dir=self.head,
            arena_registry_path=self.arena,
            integrity_window_hours=3.0,
        )
        defaults.update(kwargs)
        return UnifiedCriticSentinel(**defaults)

    def _write_fill(
        self,
        strategy: str,
        i: int,
        *,
        ret_bp: float = 1.0,
        sim_model: str = "liveparity_v1",
        hours_ago: float = 1.0,
    ) -> None:
        t0 = self.now - timedelta(hours=hours_ago, minutes=i)
        t1 = t0 + timedelta(seconds=30)
        from scripts.research.unified_critic_sentinel import SIM_MODEL_VERSION_REQUIRED

        row = {
            "time": t1.isoformat(),
            "entry_time": t0.isoformat(),
            "exit_time": t1.isoformat(),
            "strategy": strategy,
            "side": "BUY",
            "entry_px": 100.0 + i * 0.01,
            "exit_px": 100.0 + i * 0.01 + 0.001,
            "ret_bp": ret_bp,
            "sim_model": sim_model,
            "sim_model_version": SIM_MODEL_VERSION_REQUIRED,
        }
        with self.unified.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")

    def test_a_stale_daily_triggers(self) -> None:
        stale_path = self.head / "latest_daily_report.json"
        stale_path.write_text(
            json.dumps(
                {
                    "ts_jst": (self.now - timedelta(hours=48)).isoformat(),
                    "title": "old",
                }
            ),
            encoding="utf-8",
        )
        # force mtime old
        old = (self.now - timedelta(hours=48)).timestamp()
        os.utime(stale_path, (old, old))
        s = self._sentinel()
        out = s.audit_head_digest_freshness(now=self.now)
        self.assertGreaterEqual(out["stale_count"], 1)
        cats = [a["category"] for a in s.alerts]
        self.assertIn("STALE_HEAD_OF_AGENT", cats)

    def test_a_fresh_daily_clear(self) -> None:
        s = self._sentinel()
        out = s.audit_head_digest_freshness(now=self.now)
        self.assertEqual(out["stale_count"], 0)
        self.assertEqual(out["clone_count"], 0)

    def test_a_clone_digest_body(self) -> None:
        body = {
            "unified_1h": {
                "trades_count": 40,
                "pnl_jpy": 12.0,
                "window_start_jst": "2026-11-21T18:00:00+09:00",
                "window_end_jst": "2026-11-21T19:00:00+09:00",
            },
            "pegtrail": {"n": 0, "net_bp": 0.0},
            "dry_run": False,
        }
        rows = [
            {**body, "ts_jst": "2026-11-21T19:00:00+09:00"},
            {**body, "ts_jst": "2026-11-21T20:00:00+09:00"},
        ]
        with self.digest.open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        s = self._sentinel()
        out = s.audit_head_digest_freshness(now=self.now)
        self.assertEqual(out["clone_count"], 1)
        self.assertIn("CLONE_DIGEST_BODY", [a["category"] for a in s.alerts])

    def test_a_liveev_idle_not_in_scope(self) -> None:
        """Idle LiveEV short notify artifacts must not trip Head/digest gate."""
        idle = self.base / "latest_ev_research_report.json"
        idle.write_text(
            json.dumps(
                {
                    "ts_jst": (self.now - timedelta(hours=50)).isoformat(),
                    "skipped_search": True,
                    "verdict": "IDLE_LIVE_STOPPED",
                }
            ),
            encoding="utf-8",
        )
        s = self._sentinel()
        out = s.audit_head_digest_freshness(now=self.now)
        self.assertEqual(out["stale_count"], 0)
        self.assertEqual(out["clone_count"], 0)

    def test_b_base_prot_identical_fills_clear(self) -> None:
        """BASE↔BASE_PROT with 25 identical fills must NOT raise CLONE_INFLATION."""
        for i in range(25):
            # identical identity for VR1 and VR1_PROT
            t0 = self.now - timedelta(hours=1, minutes=i)
            t1 = t0 + timedelta(seconds=20)
            for strat in ("VR1", "VR1_PROT"):
                row = {
                    "time": t1.isoformat(),
                    "entry_time": t0.isoformat(),
                    "exit_time": t1.isoformat(),
                    "strategy": strat,
                    "side": "BUY",
                    "entry_px": 150.0,
                    "exit_px": 150.01,
                    "ret_bp": 0.67,
                    "sim_model": "liveparity_v1",
                }
                with self.unified.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(row) + "\n")
        s = self._sentinel()
        out = s.audit_clone_inflation(now=self.now)
        self.assertEqual(out["clone_pairs"], [])
        self.assertNotIn("CLONE_INFLATION", [a["category"] for a in s.alerts])

    def test_b_ch_clone_of_parent_alerts(self) -> None:
        for i in range(25):
            t0 = self.now - timedelta(hours=1, minutes=i)
            t1 = t0 + timedelta(seconds=20)
            for strat in ("MS1x2_PROT", "CH_20261120_MS1X2_HIGH_CANCEL"):
                row = {
                    "time": t1.isoformat(),
                    "entry_time": t0.isoformat(),
                    "exit_time": t1.isoformat(),
                    "strategy": strat,
                    "side": "BUY",
                    "entry_px": 200.0 + i,
                    "exit_px": 200.1 + i,
                    "ret_bp": 1.25,
                    "sim_model": "liveparity_v1",
                }
                with self.unified.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(row) + "\n")
        s = self._sentinel()
        out = s.audit_clone_inflation(now=self.now)
        self.assertGreaterEqual(len(out["clone_pairs"]), 1)
        cats = [a["category"] for a in s.alerts]
        self.assertIn("CLONE_INFLATION", cats)
        self.assertIn("UNAUTHORIZED_CH_RESURRECT", cats)

    def test_b_arena_active_ch_alerts(self) -> None:
        self.arena.write_text(
            json.dumps(
                {
                    "active": [
                        {
                            "strategy_id": "CH_FAKE_ACTIVE",
                            "status": "ACTIVE_ARENA",
                        }
                    ],
                    "promoted_hold": [],
                }
            ),
            encoding="utf-8",
        )
        s = self._sentinel()
        s.audit_clone_inflation(now=self.now)
        self.assertIn(
            "UNAUTHORIZED_CH_RESURRECT", [a["category"] for a in s.alerts]
        )

    def test_c_sim_model_regression(self) -> None:
        self._write_fill("VR1_PROT", 0, sim_model="legacy_sweet_v0")
        self._write_fill("VR1_PROT", 1, sim_model="liveparity_v1")
        s = self._sentinel()
        out = s.audit_sim_model_integrity(now=self.now)
        self.assertGreaterEqual(out["bad_count"], 1)
        self.assertIn("SIM_MODEL_REGRESSION", [a["category"] for a in s.alerts])

    def test_c_sim_model_ok(self) -> None:
        for i in range(5):
            self._write_fill("VR1_PROT", i, sim_model="liveparity_v1")
        s = self._sentinel()
        out = s.audit_sim_model_integrity(now=self.now)
        self.assertEqual(out["bad_count"], 0)
        self.assertEqual(s.alerts, [])

    @patch("scripts.research.unified_critic_sentinel.subprocess.run")
    def test_execute_all_clear_on_clean_fixture(self, mock_run) -> None:
        def _run(cmd, *a, **k):
            m = MagicMock()
            if "is-active" in cmd:
                m.stdout = "active\n"
            elif "MemoryCurrent" in cmd:
                m.stdout = "MemoryCurrent=10485760\n"
            else:
                m.stdout = ""
            return m

        mock_run.side_effect = _run
        for i in range(5):
            self._write_fill("VR1", i)
            self._write_fill("VR1_PROT", i)  # legitimate pair, may share fills
        # Make PROT fills identical intentionally — still clear via exclusion
        s = self._sentinel()
        # empty fim targets ok
        with patch.object(
            UnifiedCriticSentinel,
            "audit_file_integrity_monitoring",
            return_value={"monitored_file_count": 0, "unauthorized_changes": []},
        ), patch.object(
            UnifiedCriticSentinel,
            "audit_critic_verification",
            return_value={
                "ledger_scanned": 0,
                "pass_verified": 0,
                "rejected_count": 0,
                "governance_tampered": False,
            },
        ), patch.object(
            UnifiedCriticSentinel,
            "audit_cross_report_parity",
            return_value={"mismatches": [], "mismatch_count": 0, "recomputed": {}, "reported": None},
        ):
            res = s.execute_and_log(notify_discord=False, now=self.now)
        self.assertTrue(
            str(res["status"]).startswith("SENTINEL_ALL_CLEAR"),
            msg=f"status={res.get('status')} alerts={res.get('alerts')}",
        )
        self.assertEqual(res["alert_count"], 0)


class TestGateE(unittest.TestCase):
    def test_gate_e_passes_on_repo(self) -> None:
        violations = check_sentinel_and_elite_integrity(ROOT)
        self.assertEqual(violations, [], msg=str(violations))


if __name__ == "__main__":
    unittest.main()
