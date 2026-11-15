#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_autonomous_strategy_factory.py — Retirement / LIVE-candidate locks."""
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

from scripts.research import autonomous_strategy_factory as asf  # noqa: E402


class TestAutonomousStrategyFactory(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.challengers = self.base / "challengers"
        self.archived = self.base / "archived"
        self.challengers.mkdir(parents=True)
        self.archived.mkdir(parents=True)
        self.registry = self.base / "arena_registry.json"
        self.ledger = self.base / "unified_ledger.jsonl"
        self.lifecycle = self.base / "strategy_lifecycle.jsonl"

        # Patch module paths
        asf.CHALLENGERS_DIR = self.challengers
        asf.ARCHIVED_DIR = self.archived
        asf.ARENA_REGISTRY = self.registry
        asf.LIFECYCLE_LEDGER = self.lifecycle
        asf.UNIFIED_LEDGER = self.ledger

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_challenger(self, sid: str, status: str = "ACTIVE_ARENA") -> Path:
        path = self.challengers / f"{sid}.json"
        defn = {
            "strategy_id": sid,
            "status": status,
            "base_strategy": "MS1x2_PROT",
            "forbidden_structures_rejected": list(asf.FORBIDDEN_STRUCTURES),
            "structure": {
                "order_type": "LIMIT_MAKER_ONLY",
                "exit_mode": "PROT_RESTING_OR_CAP",
                "no_immediate_timeout_market_sl": True,
                "no_thin_profit_best_passive": True,
            },
            "entry_gates": [
                {"feature": "cancel_velocity_qty_1s", "op": "<=", "threshold": 0.1}
            ],
            "governance_lock": {
                "WIRE": "NO",
                "ENFORCE": 0,
                "LIVE": "OFF",
                "AUTO_APPLY_LIVE": False,
            },
        }
        path.write_text(json.dumps(defn), encoding="utf-8")
        return path

    def _write_registry(self, sids: list) -> None:
        asf.save_arena_registry(
            {
                "schema_version": "1.0",
                "max_slots": 4,
                "active": [
                    {
                        "strategy_id": s,
                        "base_strategy": "MS1x2_PROT",
                        "def_path": str(self.challengers / f"{s}.json"),
                        "status": "ACTIVE_ARENA",
                    }
                    for s in sids
                ],
            },
            self.registry,
        )

    def _write_ledger(self, strategy_id: str, rets: list) -> None:
        with self.ledger.open("w", encoding="utf-8") as f:
            for i, r in enumerate(rets):
                f.write(
                    json.dumps(
                        {
                            "time": f"2026-11-15T12:{i:02d}:00+09:00",
                            "strategy": strategy_id,
                            "ret_bp": r,
                        }
                    )
                    + "\n"
                )

    def test_01_governance_immutable(self) -> None:
        self.assertEqual(asf.WIRE, "NO")
        self.assertEqual(asf.ENFORCE, 0)
        self.assertEqual(asf.LIVE, "OFF")
        self.assertIs(asf.AUTO_APPLY_LIVE, False)
        asf._assert_gov()

    def test_02_retire_underperformer_to_archived(self) -> None:
        sid = "CH_TEST_RETIRE_UNDER"
        self._write_challenger(sid)
        self._write_registry([sid])
        # 50 trades, PF < 1.05, Net < 0
        rets = [-1.0] * 30 + [0.5] * 20  # net=-20, pf=10/30=0.333
        self._write_ledger(sid, rets)

        metrics = asf.compute_challenger_metrics(sid, ledger_path=self.ledger)
        self.assertGreaterEqual(metrics["trades"], 50)
        self.assertLess(metrics["pf"], 1.05)

        asf.retire_challenger(
            sid,
            metrics,
            dry_run=False,
            challengers_dir=self.challengers,
            archived_dir=self.archived,
            registry_path=self.registry,
        )
        self.assertTrue((self.archived / f"{sid}.json").exists())
        self.assertFalse((self.challengers / f"{sid}.json").exists())
        reg = asf.load_arena_registry(self.registry)
        self.assertEqual(reg.get("active"), [])
        life = self.lifecycle.read_text(encoding="utf-8")
        self.assertIn("RETIRED", life)
        self.assertIn(sid, life)

    def test_03_promote_candidate_keeps_live_off(self) -> None:
        sid = "CH_TEST_PROMOTE_OK"
        self._write_challenger(sid)
        self._write_registry([sid])
        # 100 trades, PF >= 1.35, Net > 50
        # wins: 70 * 2 = 140; losses: 30 * -1 = -30; pf=140/30≈4.67; net=110
        rets = [2.0] * 70 + [-1.0] * 30
        self._write_ledger(sid, rets)

        metrics = asf.compute_challenger_metrics(sid, ledger_path=self.ledger)
        self.assertGreaterEqual(metrics["trades"], 100)
        self.assertGreaterEqual(metrics["pf"], 1.35)
        self.assertGreater(metrics["net_bp"], 50.0)

        event = asf.promote_live_candidate(
            sid,
            metrics,
            dry_run=False,
            send_discord=False,
            challengers_dir=self.challengers,
        )
        self.assertEqual(event["event"], "PROMOTED_LIVE_CANDIDATE")
        self.assertEqual(event["LIVE"], "OFF")
        self.assertEqual(event["WIRE"], "NO")
        self.assertEqual(event["ENFORCE"], 0)
        self.assertIs(event["AUTO_APPLY_LIVE"], False)

        raw = json.loads((self.challengers / f"{sid}.json").read_text(encoding="utf-8"))
        self.assertEqual(raw["status"], "PROMOTED_LIVE_CANDIDATE")
        self.assertEqual(raw["governance_lock"]["LIVE"], "OFF")
        self.assertIs(raw["governance_lock"]["AUTO_APPLY_LIVE"], False)

        # Module-level locks unchanged
        self.assertEqual(asf.LIVE, "OFF")
        self.assertEqual(asf.WIRE, "NO")
        self.assertEqual(asf.ENFORCE, 0)
        self.assertIs(asf.AUTO_APPLY_LIVE, False)

    def test_04_forbidden_structure_rejected(self) -> None:
        bad = {
            "strategy_id": "CH_BAD",
            "forbidden_structures_rejected": [],
            "structure": {"order_type": "MARKET"},
        }
        self.assertFalse(asf._reject_forbidden_structures(bad))


if __name__ == "__main__":
    unittest.main()
