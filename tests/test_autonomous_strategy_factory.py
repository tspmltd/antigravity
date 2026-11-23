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
        # Tests exercise arena mechanics with slots open (production default is 0/frozen)
        self._prev_slots = asf.MAX_ARENA_SLOTS
        self._prev_disable = asf.DISABLE_STRATEGY_FACTORY
        asf.MAX_ARENA_SLOTS = 8
        asf.DISABLE_STRATEGY_FACTORY = False

    def tearDown(self) -> None:
        asf.MAX_ARENA_SLOTS = self._prev_slots
        asf.DISABLE_STRATEGY_FACTORY = self._prev_disable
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
                "max_slots": asf.MAX_ARENA_SLOTS,
                "active": [
                    {
                        "strategy_id": s,
                        "base_strategy": "MS1x2_PROT",
                        "def_path": str(self.challengers / f"{s}.json"),
                        "status": "ACTIVE_ARENA",
                    }
                    for s in sids
                ],
                "promoted_hold": [],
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
            registry_path=self.registry,
            release_active_slot=True,
        )
        self.assertEqual(event["event"], "PROMOTED_LIVE_CANDIDATE")
        self.assertEqual(event["LIVE"], "OFF")
        self.assertEqual(event["WIRE"], "NO")
        self.assertEqual(event["ENFORCE"], 0)
        self.assertIs(event["AUTO_APPLY_LIVE"], False)

        raw = json.loads((self.challengers / f"{sid}.json").read_text(encoding="utf-8"))
        self.assertEqual(raw["status"], "PROMOTED_HOLD")
        self.assertEqual(raw["governance_lock"]["LIVE"], "OFF")
        self.assertIs(raw["governance_lock"]["AUTO_APPLY_LIVE"], False)

        reg = asf.load_arena_registry(self.registry)
        self.assertEqual(reg.get("active"), [])
        hold_ids = [h.get("strategy_id") for h in (reg.get("promoted_hold") or [])]
        self.assertIn(sid, hold_ids)
        self.assertEqual(reg["governance_lock"]["LIVE"], "OFF")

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

    def test_05_wobimm4x2_prot_parent_template(self) -> None:
        self.assertIn("WOBIMM4x2_PROT", asf.PARENT_BASE_STRATEGIES)
        self.assertIn("MS1x2_PROT", asf.PARENT_BASE_STRATEGIES)
        self.assertGreaterEqual(asf.GATE_PF_MIN, 1.30)

        pattern = {
            "pattern_id": "high_cancel_velocity_adverse",
            "feature": "cancel_velocity_qty_1s",
            "gate_op": "<=",
            "threshold": 0.5,
            "base_strategy": "WOBIMM4x2_PROT",
        }
        defn = asf.generate_challenger_def(pattern)
        self.assertEqual(defn["base_strategy"], "WOBIMM4x2_PROT")
        self.assertIn("WOBIMM4X2", defn["strategy_id"])
        self.assertTrue(defn["strategy_id"].startswith("CH_"))
        self.assertTrue(asf._reject_forbidden_structures(defn))
        self.assertEqual(defn["structure"]["order_type"], "LIMIT_MAKER_ONLY")
        self.assertIs(defn["structure"]["no_immediate_timeout_market_sl"], True)
        self.assertIs(defn["structure"]["no_thin_profit_best_passive"], True)
        self.assertEqual(defn["governance_lock"]["LIVE"], "OFF")
        self.assertIs(defn["governance_lock"]["AUTO_APPLY_LIVE"], False)
        for feat in [g["feature"] for g in defn["entry_gates"]]:
            for pfx in ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_"):
                self.assertFalse(feat.lower().startswith(pfx))

    def test_06_wobimm_oos_gate_pf_130(self) -> None:
        pattern = {
            "pattern_id": "low_book_replenish_liquidity_dry",
            "feature": "book_replenish_ratio",
            "gate_op": ">=",
            "threshold": 0.0,
            "base_strategy": "WOBIMM4x2_PROT",
        }
        defn = asf.generate_challenger_def(pattern)
        # Build chronological enriched trades for WOBIMM4x2_PROT
        enriched = []
        for i in range(80):
            enriched.append(
                {
                    "time": f"2026-11-15T10:{i:02d}:00+09:00",
                    "strategy": "WOBIMM4x2_PROT",
                    "book_replenish_ratio": 0.5,
                    "_ret_bp": 2.0 if i % 2 == 0 else -0.5,
                }
            )
        bt = asf.evaluate_gate_oos(defn, enriched)
        self.assertGreaterEqual(int(bt["oos_n"]), 30)
        if bt["verdict"] == "PASS":
            self.assertGreaterEqual(float(bt["pf"]), 1.30)
            self.assertGreater(float(bt["net_bp"]), 0.0)

    def test_07_protected_arena_not_swapped(self) -> None:
        # Seed protected + one swappable
        prot = "CH_20261115180531_HIGH_CANCEL_VELOCITY_ADV"
        weak = "CH_WEAK_SWAP_TARGET"
        self._write_challenger(prot)
        self._write_challenger(weak)
        asf.save_arena_registry(
            {
                "schema_version": "1.0",
                "max_slots": asf.MAX_ARENA_SLOTS,
                "active": [
                    {
                        "strategy_id": prot,
                        "base_strategy": "MS1x2_PROT",
                        "def_path": str(self.challengers / f"{prot}.json"),
                        "status": "ACTIVE_ARENA",
                    },
                    {
                        "strategy_id": weak,
                        "base_strategy": "MS1x2_PROT",
                        "def_path": str(self.challengers / f"{weak}.json"),
                        "status": "ACTIVE_ARENA",
                    },
                ],
                "promoted_hold": [],
            },
            self.registry,
        )
        # Fill remaining slots to force swap at MAX_ARENA_SLOTS
        fillers = []
        need = asf.MAX_ARENA_SLOTS - 2
        for i in range(need):
            sid = f"CH_FILL_{i}"
            self._write_challenger(sid)
            fillers.append(sid)
        reg = asf.load_arena_registry(self.registry)
        for sid in fillers:
            reg["active"].append(
                {
                    "strategy_id": sid,
                    "base_strategy": "MS1x2_PROT",
                    "def_path": str(self.challengers / f"{sid}.json"),
                    "status": "ACTIVE_ARENA",
                }
            )
        asf.save_arena_registry(reg, self.registry)
        self.assertEqual(
            len(asf.load_arena_registry(self.registry)["active"]), asf.MAX_ARENA_SLOTS
        )

        # weak underperforms
        self._write_ledger(weak, [-2.0] * 20)
        pattern = {
            "pattern_id": "high_queue_depletion_bid",
            "feature": "queue_depletion_rate_bid",
            "gate_op": "<=",
            "threshold": 1.0,
            "base_strategy": "WOBIMM4x2_PROT",
        }
        newbie = asf.generate_challenger_def(pattern)
        newbie["_path"] = str(self.challengers / f"{newbie['strategy_id']}.json")
        (self.challengers / f"{newbie['strategy_id']}.json").write_text(
            json.dumps({k: v for k, v in newbie.items() if not k.startswith("_")}),
            encoding="utf-8",
        )
        out = asf.phase3_adopt(
            [newbie],
            dry_run=False,
            registry_path=self.registry,
            ledger_path=self.ledger,
            challengers_dir=self.challengers,
            archived_dir=self.archived,
        )
        active_ids = {a["strategy_id"] for a in out["active"]}
        self.assertIn(prot, active_ids)
        self.assertIn(newbie["strategy_id"], active_ids)
        self.assertEqual(newbie["base_strategy"], "WOBIMM4x2_PROT")
        self.assertTrue(out.get("swapped"))
        self.assertNotIn(prot, out.get("swapped") or [])
        # unprotected victim removed; weak may remain if emptier FILL was swapped first
        for vid in out.get("swapped") or []:
            self.assertNotIn(vid, active_ids)
            self.assertFalse(asf._is_protected_arena_id(vid))

    def test_08_wobimm_parent_challenger_oos_gate(self) -> None:
        """WOBIMM4x2_PROT parent → challenger + OOS gate (N>=30, PF>=1.30, Net>0)."""
        self.assertIn("WOBIMM4x2_PROT", asf.PARENT_BASE_STRATEGIES)
        pattern = {
            "pattern_id": "vcp_volatility_contraction",
            "kind": "vcp_entry",
            "feature": "spread_bp",
            "gate_op": "<=",
            "threshold": 2.0,
            "entry_gates": [
                {
                    "feature": "spread_bp",
                    "op": "<=",
                    "threshold": 2.0,
                    "action": "ALLOW_ONLY_IF",
                },
                {
                    "feature": "cancel_velocity_qty_1s",
                    "op": "<=",
                    "threshold": 1.0,
                    "action": "ALLOW_ONLY_IF",
                },
            ],
            "base_strategy": "WOBIMM4x2_PROT",
        }
        defn = asf.generate_challenger_def(pattern)
        self.assertEqual(defn["base_strategy"], "WOBIMM4x2_PROT")
        self.assertIn("WOBIMM4X2", defn["strategy_id"])
        path = self.challengers / f"{defn['strategy_id']}.json"
        path.write_text(
            json.dumps({k: v for k, v in defn.items() if not k.startswith("_")}),
            encoding="utf-8",
        )
        self.assertTrue(path.name.startswith("CH_"))
        self.assertIn("WOBIMM4X2", path.name.upper())
        enriched = []
        for i in range(100):
            enriched.append(
                {
                    "time": f"2026-11-15T{10 + i // 60:02d}:{i % 60:02d}:00+09:00",
                    "strategy": "WOBIMM4x2_PROT",
                    "spread_bp": 1.0,
                    "cancel_velocity_qty_1s": 0.2,
                    "_ret_bp": 2.0 if i % 3 else -0.4,
                }
            )
        bt = asf.evaluate_gate_oos(defn, enriched)
        self.assertGreaterEqual(int(bt["oos_n"]), 30)
        self.assertEqual(bt["verdict"], "PASS")
        self.assertGreaterEqual(float(bt["pf"]), 1.30)
        self.assertGreater(float(bt["net_bp"]), 0.0)

    def test_09_vcp_volatility_contraction_gates_and_forbidden(self) -> None:
        self.assertIn("vcp_volatility_contraction", asf.LOSS_PATTERNS)
        tmpl = next(
            t
            for t in asf.DISCOVERY_TEMPLATES
            if t["pattern_id"] == "vcp_volatility_contraction"
        )
        self.assertEqual(tmpl["kind"], "vcp_entry")
        # Synthetic Feature Lake frame
        try:
            import pandas as pd
        except ImportError:
            self.skipTest("pandas required")
        fl = pd.DataFrame(
            {
                "spread_bp": [0.5, 1.0, 1.5, 2.0, 3.0] * 20,
                "cancel_velocity_qty_1s": [0.1, 0.2, 0.5, 1.0, 2.0] * 20,
                "book_replenish_ratio": [0.5] * 100,
                "queue_depletion_rate_bid": [0.1] * 100,
            }
        )
        patterns = asf.discover_loss_patterns(
            fl, [], parent_bases=("MS1x2_PROT", "WOBIMM4x2_PROT")
        )
        vcp = [
            p
            for p in patterns
            if p["pattern_id"] == "vcp_volatility_contraction"
        ]
        self.assertEqual(len(vcp), 2)  # both parents
        for p in vcp:
            self.assertIn(p["base_strategy"], asf.PARENT_BASE_STRATEGIES)
            feats = {g["feature"] for g in p["entry_gates"]}
            self.assertIn("spread_bp", feats)
            self.assertIn("cancel_velocity_qty_1s", feats)
            for g in p["entry_gates"]:
                self.assertEqual(g["action"], "ALLOW_ONLY_IF")
                self.assertEqual(g["op"], "<=")
            defn = asf.generate_challenger_def(p)
            self.assertEqual(defn["structure"]["order_type"], "LIMIT_MAKER_ONLY")
            for ban in (
                "market_order_abuse",
                "immediate_timeout_market_stoploss",
                "best_quote_thin_profit_passive_wait",
            ):
                self.assertIn(ban, defn["forbidden_structures_rejected"])
            blob = json.dumps(defn)
            self.assertNotIn('"order_type": "MARKET"', blob)
            self.assertTrue(asf._reject_forbidden_structures(defn))

    def test_10_vcp_breakeven_lock_exit_controls_schema(self) -> None:
        self.assertIn("vcp_breakeven_lock_exit", asf.LOSS_PATTERNS)
        pattern = {
            "pattern_id": "vcp_breakeven_lock_exit",
            "kind": "vcp_exit",
            "feature": "cancel_velocity_qty_1s",
            "gate_op": "<=",
            "threshold": 1.0,
            "entry_gates": [
                {
                    "feature": "cancel_velocity_qty_1s",
                    "op": "<=",
                    "threshold": 1.0,
                    "action": "ALLOW_ONLY_IF",
                }
            ],
            "exit_controls": {
                "breakeven_arm_mfe_bp": 1.5,
                "breakeven_floor_bp": 0.1,
                "exit_type": "PASSIVE_MAKER_LOCK",
            },
            "base_strategy": "WOBIMM4x2_PROT",
        }
        defn = asf.generate_challenger_def(pattern)
        self.assertEqual(defn["structure"]["exit_mode"], "BREAKEVEN_LOCK")
        ec = defn["exit_controls"]
        self.assertEqual(ec["exit_type"], "PASSIVE_MAKER_LOCK")
        self.assertAlmostEqual(float(ec["breakeven_arm_mfe_bp"]), 1.5)
        self.assertAlmostEqual(float(ec["breakeven_floor_bp"]), 0.1)
        self.assertEqual(defn["structure"]["order_type"], "LIMIT_MAKER_ONLY")
        self.assertIn("market_order_abuse", defn["forbidden_structures_rejected"])
        # Arena loader must accept exit_controls
        from scripts.unified.challenger_arena import ChallengerArenaReloader

        defn["status"] = "READY_FOR_ARENA"
        sid = defn["strategy_id"]
        path = self.challengers / f"{sid}.json"
        path.write_text(json.dumps(defn), encoding="utf-8")
        asf.save_arena_registry(
            {
                "schema_version": "1.0",
                "max_slots": asf.MAX_ARENA_SLOTS,
                "active": [
                    {
                        "strategy_id": sid,
                        "base_strategy": "WOBIMM4x2_PROT",
                        "def_path": str(path),
                        "status": "READY_FOR_ARENA",
                    }
                ],
                "promoted_hold": [],
            },
            self.registry,
        )
        reloader = ChallengerArenaReloader(self.registry, check_interval_sec=999)
        self.assertTrue(reloader._load())
        loaded = reloader.get(sid)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["base_strategy"], "WOBIMM4x2_PROT")
        self.assertEqual(
            loaded["exit_controls"]["exit_type"], "PASSIVE_MAKER_LOCK"
        )

    def test_11_max_arena_slots_8_and_promoted_hold_frees_active(self) -> None:
        self.assertEqual(asf.MAX_ARENA_SLOTS, 8)
        from scripts.unified import challenger_arena as ca

        self.assertEqual(ca.MAX_ARENA_SLOTS, 8)

        sids = [f"CH_PROMOTE_SLOT_{i}" for i in range(4)]
        for sid in sids:
            self._write_challenger(sid, status="ACTIVE_ARENA")
        self._write_registry(sids)
        # Promote metrics for first strategy
        sid = sids[0]
        rets = [2.0] * 70 + [-1.0] * 30  # trades=100, pf>1.35, net>50
        self._write_ledger(sid, rets)
        metrics = asf.compute_challenger_metrics(sid, ledger_path=self.ledger)
        self.assertGreaterEqual(metrics["trades"], 100)
        self.assertGreaterEqual(metrics["pf"], 1.35)
        self.assertGreater(metrics["net_bp"], 50.0)

        asf.promote_live_candidate(
            sid,
            metrics,
            dry_run=False,
            send_discord=False,
            challengers_dir=self.challengers,
            registry_path=self.registry,
            release_active_slot=True,
        )
        reg = asf.load_arena_registry(self.registry)
        self.assertEqual(reg["max_slots"], 8)
        active_ids = [a["strategy_id"] for a in (reg.get("active") or [])]
        hold_ids = [h["strategy_id"] for h in (reg.get("promoted_hold") or [])]
        self.assertNotIn(sid, active_ids)
        self.assertIn(sid, hold_ids)
        self.assertEqual(len(active_ids), 3)
        self.assertLessEqual(len(active_ids), asf.MAX_ARENA_SLOTS)
        # Free capacity for new challengers
        free = asf.MAX_ARENA_SLOTS - len(active_ids)
        self.assertEqual(free, 5)

    def test_12_promoted_hold_preserves_defs_and_governance_lock(self) -> None:
        sid = "CH_HOLD_SAFE_GOV"
        path = self._write_challenger(sid, status="ACTIVE_ARENA")
        self._write_registry([sid])
        before_raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(before_raw["governance_lock"]["LIVE"], "OFF")

        asf.move_to_promoted_hold(
            sid,
            {"trades": 120, "pf": 1.5, "net_bp": 80.0},
            dry_run=False,
            registry_path=self.registry,
            challengers_dir=self.challengers,
        )
        self.assertTrue(path.exists())
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(raw["status"], "PROMOTED_HOLD")
        self.assertEqual(raw["governance_lock"]["LIVE"], "OFF")
        self.assertEqual(raw["governance_lock"]["WIRE"], "NO")
        self.assertEqual(raw["governance_lock"]["ENFORCE"], 0)
        self.assertIs(raw["governance_lock"]["AUTO_APPLY_LIVE"], False)
        self.assertFalse((self.archived / f"{sid}.json").exists())

        reg = asf.load_arena_registry(self.registry)
        self.assertEqual(reg["governance_lock"]["LIVE"], "OFF")
        self.assertEqual(reg["governance_lock"]["WIRE"], "NO")
        self.assertEqual(int(reg["governance_lock"]["ENFORCE"]), 0)
        self.assertIs(reg["governance_lock"]["AUTO_APPLY_LIVE"], False)
        self.assertEqual(reg.get("active"), [])
        self.assertEqual(reg["promoted_hold"][0]["status"], "PROMOTED_HOLD")
        self.assertEqual(reg["promoted_hold"][0]["strategy_id"], sid)

        # Unified DRYRUN reloader still sees PROMOTED_HOLD defs
        from scripts.unified.challenger_arena import ChallengerArenaReloader

        reloader = ChallengerArenaReloader(self.registry, check_interval_sec=999)
        self.assertTrue(reloader._load())
        loaded = reloader.get(sid)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["status"], "PROMOTED_HOLD")
        self.assertEqual(asf.LIVE, "OFF")
        self.assertEqual(asf.WIRE, "NO")
        self.assertEqual(asf.ENFORCE, 0)
        self.assertIs(asf.AUTO_APPLY_LIVE, False)


if __name__ == "__main__":
    unittest.main()
