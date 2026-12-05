#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_prot_normal_paired_and_pruner.py — Paired PROT delta + auto-prune postmortem."""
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

from scripts.research.prot_normal_paired import (  # noqa: E402
    compute_paired_prot_normal,
    extract_complete_pairs,
    leave_top_k_net_bp,
    median_bp,
    scorecard_from_rets,
)
from scripts.research import strategy_postmortem_pruner as spp  # noqa: E402


class TestProtNormalPaired(unittest.TestCase):
    def test_01_paired_only_delta_excludes_unpaired(self) -> None:
        rows = [
            {"name": "WOBIMM4x2", "trades": 100, "pnl_bp": 50.0, "win_rate": 55.0},
            {"name": "WOBIMM4x2_PROT", "trades": 100, "pnl_bp": 40.0, "win_rate": 54.0},
            {"name": "MS1x2", "trades": 80, "pnl_bp": 20.0, "win_rate": 50.0},
            {"name": "MS1x2_PROT", "trades": 80, "pnl_bp": 25.0, "win_rate": 51.0},
            # unpaired normal / PROT / MLB must not enter paired delta
            {"name": "ORPHAN_NORM", "trades": 200, "pnl_bp": 999.0, "win_rate": 60.0},
            {"name": "ORPHAN_PROT", "trades": 200, "pnl_bp": -999.0, "win_rate": 40.0},
            {"name": "WOBIMM4x2_PROT_MLB", "trades": 50, "pnl_bp": 10.0, "win_rate": 50.0},
        ]
        pairs = extract_complete_pairs(rows)
        self.assertEqual(len(pairs), 2)
        out = compute_paired_prot_normal(rows, active_n=7, pruned_n=0)
        self.assertEqual(out["paired_n"], 2)
        # PROT: 40+25=65; Normal: 50+20=70; delta=-5
        self.assertAlmostEqual(out["prot_pnl_bp"], 65.0, places=4)
        self.assertAlmostEqual(out["norm_pnl_bp"], 70.0, places=4)
        self.assertAlmostEqual(out["defence_delta_bp"], -5.0, places=4)
        self.assertNotIn("ORPHAN", "".join(out["pair_names"]))
        self.assertIn("Active=7", out["footer"])
        self.assertIn("Pruned=0", out["footer"])
        self.assertEqual(out["LIVE"], "OFF")
        self.assertIs(out["AUTO_APPLY_LIVE"], False)

    def test_01b_ch_clones_excluded_from_pairs(self) -> None:
        rows = [
            {"name": "MS1x2", "trades": 10, "pnl_bp": 5.0, "win_rate": 50.0},
            {"name": "MS1x2_PROT", "trades": 10, "pnl_bp": 8.0, "win_rate": 55.0},
            {
                "name": "CH_CLONE_MS1X2_HIGH_CANCEL",
                "trades": 10,
                "pnl_bp": 8.0,
                "win_rate": 55.0,
            },
        ]
        out = compute_paired_prot_normal(rows)
        self.assertEqual(out["paired_n"], 1)
        self.assertAlmostEqual(out["defence_delta_bp"], 3.0, places=4)
        self.assertNotIn("CH_", "".join(out["pair_names"]))

    def test_01c_honest_scorecard_median_and_leave_top3(self) -> None:
        rets = [10.0, 8.0, 6.0, 1.0, -2.0]
        self.assertAlmostEqual(median_bp(rets), 6.0, places=4)
        # drop top3 (10,8,6) → 1 + -2 = -1
        self.assertAlmostEqual(leave_top_k_net_bp(rets, 3), -1.0, places=4)
        card = scorecard_from_rets("T", rets)
        self.assertEqual(card["n"], 5)
        self.assertAlmostEqual(card["median_bp"], 6.0, places=4)
        self.assertAlmostEqual(card["leave_top3_net_bp"], -1.0, places=4)


class TestPostmortemPruner(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.ledger = self.base / "unified_ledger.jsonl"
        self.fix_dir = self.base / "docs" / "fix"
        self.csr = self.base / "docs" / "csr" / "CSR_PRUNE_POSTMORTEM.jsonl"
        self.pruned_reg = self.base / "pruned_registry.json"
        self.exp = self.base / "experiment_ledger.jsonl"
        self.failed_sig = self.base / "failed_structure_signatures.jsonl"
        self.lifecycle = self.base / "strategy_lifecycle.jsonl"
        self.fix_dir.mkdir(parents=True)
        (self.base / "docs" / "csr").mkdir(parents=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_trades(self, strategy: str, rets: list) -> None:
        with self.ledger.open("a", encoding="utf-8") as f:
            for i, r in enumerate(rets):
                f.write(
                    json.dumps(
                        {
                            "time": f"2026-11-16T10:{i % 60:02d}:00+09:00",
                            "entry_time": f"2026-11-16T10:{i % 60:02d}:00+09:00",
                            "strategy": strategy,
                            "ret_bp": r,
                            "hold_s": 10.0 if r > 0 else 40.0,
                            "mfe_bp": abs(r) * 0.5,
                            "mae_bp": abs(r) * 0.2 if r < 0 else 0.1,
                        }
                    )
                    + "\n"
                )

    def test_02_prune_writes_fix_csr_ledger(self) -> None:
        # Underwater: 120 trades, net << -20
        # wins 40 * +1 = 40; losses 80 * -1 = -80; net=-40; wr=33.3%
        rets = [1.0] * 40 + [-1.0] * 80
        sid = "MS1_D3xS10_BAD"
        self._write_trades(sid, rets)
        # Add decoy profitable names so top-6 protect doesn't cover BAD if many exist
        for i in range(8):
            self._write_trades(f"TOP_OK_{i}", [2.0] * 100)

        out = spp.run_postmortem_prune(
            dry_run=False,
            ledger_path=self.ledger,
            feature_lake_dir=self.base / "no_fl",
            fix_dir=self.fix_dir,
            csr_jsonl=self.csr,
            pruned_registry=self.pruned_reg,
            experiment_ledger=self.exp,
            failed_sig_ledger=self.failed_sig,
            lifecycle_ledger=self.lifecycle,
            update_live_defs=False,
            join_features=False,
        )
        self.assertIn(sid, out.get("pruned") or [])
        fixes = list(self.fix_dir.glob(f"FIX_PRUNE_*_{sid}.md"))
        self.assertEqual(len(fixes), 1)
        md = fixes[0].read_text(encoding="utf-8")
        self.assertIn(sid, md)
        self.assertIn("avg_win_bp", md)
        self.assertIn("failed_signature", md)
        self.assertTrue(self.csr.exists())
        csr_line = self.csr.read_text(encoding="utf-8").strip().splitlines()[-1]
        csr = json.loads(csr_line)
        self.assertEqual(csr["csr_type"], "CSR_PRUNE_POSTMORTEM")
        self.assertEqual(csr["strategy_id"], sid)
        self.assertEqual(csr["LIVE"], "OFF")
        exp_line = self.exp.read_text(encoding="utf-8").strip().splitlines()[-1]
        exp = json.loads(exp_line)
        self.assertEqual(exp["status"], "PRUNED")
        self.assertEqual(exp["verdict"], "FAIL")
        reg = json.loads(self.pruned_reg.read_text(encoding="utf-8"))
        self.assertEqual(reg["governance_lock"]["LIVE"], "OFF")
        self.assertIs(reg["governance_lock"]["AUTO_APPLY_LIVE"], False)
        ids = [r["strategy_id"] for r in reg["pruned"]]
        self.assertIn(sid, ids)
        self.assertEqual(spp.LIVE, "OFF")
        self.assertIs(spp.AUTO_APPLY_LIVE, False)

    def test_03_protect_low_trades_and_top_strategies(self) -> None:
        # Low sample underwater — must NOT prune
        self._write_trades("LOW_SAMPLE_BAD", [-5.0] * 50)
        # Top performers
        for i in range(6):
            self._write_trades(f"ELITE_{i}", [3.0] * 120)
        # Another underwater with enough trades but should still be candidate;
        # ensure elites protected even if somehow underwater metrics misread
        elite_scores = {
            f"ELITE_{i}": spp.compute_strategy_scorecard(
                [{"ret_bp": 3.0} for _ in range(120)]
            )
            for i in range(6)
        }
        elite_scores["LOW_SAMPLE_BAD"] = spp.compute_strategy_scorecard(
            [{"ret_bp": -5.0} for _ in range(50)]
        )
        protect = spp.protected_ids(elite_scores, top_n=6)
        self.assertIn("LOW_SAMPLE_BAD", protect)
        for i in range(6):
            self.assertIn(f"ELITE_{i}", protect)
        self.assertFalse(spp.meets_prune_criteria(elite_scores["LOW_SAMPLE_BAD"]))
        for i in range(6):
            self.assertFalse(spp.meets_prune_criteria(elite_scores[f"ELITE_{i}"]))

        out = spp.run_postmortem_prune(
            dry_run=False,
            ledger_path=self.ledger,
            feature_lake_dir=self.base / "no_fl",
            fix_dir=self.fix_dir,
            csr_jsonl=self.csr,
            pruned_registry=self.pruned_reg,
            experiment_ledger=self.exp,
            failed_sig_ledger=self.failed_sig,
            lifecycle_ledger=self.lifecycle,
            update_live_defs=False,
            join_features=False,
        )
        self.assertNotIn("LOW_SAMPLE_BAD", out.get("pruned") or [])
        for i in range(6):
            self.assertNotIn(f"ELITE_{i}", out.get("pruned") or [])
        self.assertEqual(list(self.fix_dir.glob("FIX_PRUNE_*.md")), [])


if __name__ == "__main__":
    unittest.main()
