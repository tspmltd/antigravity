# -*- coding: utf-8 -*-
"""Tests for PositionEV_Evaluator — 3-exit profiles, SHADOW-only, governance."""
from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path("/home/azureuser/antigravity")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

from scripts.research.position_ev_evaluator import (  # noqa: E402
    ACTION_FLATTEN_HARD,
    ACTION_FLATTEN_SOFT,
    ACTION_HOLD,
    AUTO_APPLY_LIVE,
    ENFORCE,
    EXIT_PROF_TF_REVERSAL,
    EXIT_PROF_TF_TREND,
    EXIT_PROF_UNIFIED_MM,
    LIVE,
    WIRE,
    LiveFeatures,
    PositionEV_Evaluator,
    adjudicate_tf_reversal,
    adjudicate_tf_trend,
    adjudicate_unified_mm,
    flatten_px,
    state_vector,
)


class TestPositionEVEvaluator(unittest.TestCase):
    def test_governance_lock(self) -> None:
        self.assertEqual(WIRE, "NO")
        self.assertEqual(ENFORCE, 0)
        self.assertEqual(LIVE, "OFF")
        self.assertIs(AUTO_APPLY_LIVE, False)

    def test_metrics_and_profile_sensitivity(self) -> None:
        live = LiveFeatures(
            ofi_1s=-0.4,
            wobi_l1=-0.3,
            cancel_velocity_qty_1s=0.12,
            book_replenish_ratio=0.1,
            bid_depth_decay_1s=-0.4,
            ask_depth_decay_1s=0.0,
            spread_bp=1.5,
            mid=10_000_000.0,
            bb=9_999_000.0,
            ba=10_001_000.0,
        )
        st = state_vector(
            side="BUY",
            hold_sec=25.0,
            unrealized_pnl_bp=-1.5,
            mfe_bp=2.0,
            mae_bp=-1.5,
            live=live,
        )
        self.assertTrue(math.isfinite(st["drawdown_from_mfe_bp"]))
        self.assertTrue(st["wall_collapsed"] or st["cancel_spike_active"])

        # UNIFIED_MM: needs wall + cont_ev < -2
        self.assertEqual(
            adjudicate_unified_mm(st, cont_ev_bp=-1.0, p_hardstop=0.5), ACTION_HOLD
        )
        self.assertEqual(
            adjudicate_unified_mm({**st, "wall_collapsed": True}, cont_ev_bp=-2.5, p_hardstop=0.5),
            ACTION_FLATTEN_HARD,
        )

        # TF_TREND: soft when cont_ev<0 after 15s (no wall / low p)
        st_soft = {
            **st,
            "wall_collapsed": False,
            "cancel_spike_active": False,
            "hold_sec": 20.0,
        }
        self.assertEqual(
            adjudicate_tf_trend(st_soft, cont_ev_bp=-0.1, p_hardstop=0.2),
            ACTION_FLATTEN_SOFT,
        )
        self.assertEqual(
            adjudicate_tf_trend(st_soft, cont_ev_bp=0.5, p_hardstop=0.7),
            ACTION_FLATTEN_HARD,
        )

        # TF_REVERSAL: hold unless p>=0.75 after 60s
        st_early = {**st, "hold_sec": 30.0}
        self.assertEqual(
            adjudicate_tf_reversal(st_early, cont_ev_bp=-5.0, p_hardstop=0.9), ACTION_HOLD
        )
        st_late = {**st, "hold_sec": 90.0}
        self.assertEqual(
            adjudicate_tf_reversal(st_late, cont_ev_bp=-5.0, p_hardstop=0.8),
            ACTION_FLATTEN_HARD,
        )

        # never MARKET: soft/hard use book sides
        soft = flatten_px("BUY", 100.0, 101.0, ACTION_FLATTEN_SOFT)
        hard = flatten_px("BUY", 100.0, 101.0, ACTION_FLATTEN_HARD)
        self.assertEqual(soft, 101.0)  # sell at ask (passive)
        self.assertEqual(hard, 100.0)  # sell at bid (cross)

    def test_evaluator_logs_without_mutating_rules(self) -> None:
        rules_path = ROOT / "data" / "config" / "active_shadow_rules.json"
        before = rules_path.read_text(encoding="utf-8")
        doc = json.loads(before)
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

        with tempfile.TemporaryDirectory() as td:
            traj = Path(td) / "traj.jsonl"
            lut = Path(td) / "lut.json"
            lut.write_text(
                json.dumps(
                    {
                        "prior": 5.0,
                        "table": {
                            "1:1:1:0": {
                                "n": 20,
                                "cont_ev_bp": -2.5,
                                "p_hardstop": 0.7,
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            ev = PositionEV_Evaluator(lut_path=lut, traj_path=traj)
            ev.on_fill(
                source="UNIFIED",
                strategy_id="MS1x2_PROT",
                side="BUY",
                entry_px=10_000_000.0,
                now=1_000.0,
                group="UNIFIED",
            )
            out = ev.on_tick(
                source="UNIFIED",
                strategy_id="MS1x2_PROT",
                mid=9_998_000.0,
                now=1_025.0,
                bb=9_997_000.0,
                ba=9_999_000.0,
                m={"recent_ofi": -0.3, "wobi": -0.2},
                flow={"cancel_spread": 0.1, "own_refill_ratio": 0.1},
            )
            self.assertIsNotNone(out)
            self.assertIn("cont_ev_bp", out)
            self.assertIn("p_hardstop", out)
            self.assertIn("wall_collapsed", out)
            self.assertIn(EXIT_PROF_UNIFIED_MM, out["decisions"])
            self.assertIn(EXIT_PROF_TF_TREND, out["decisions"])
            self.assertIn(EXIT_PROF_TF_REVERSAL, out["decisions"])
            self.assertTrue(traj.exists())
            rows = [json.loads(l) for l in traj.read_text().splitlines() if l.strip()]
            self.assertEqual(rows[0]["event"], "POS_EV_TICK")
            # SHADOW: decisions recorded but evaluator returns no order instructions
            self.assertNotIn("order", out)
            self.assertNotIn("target_side", out)
            ev.on_close(source="UNIFIED", strategy_id="MS1x2_PROT")

        after = rules_path.read_text(encoding="utf-8")
        self.assertEqual(before, after)
        self.assertTrue(any("ML_INVENTORY_HAZARD" in str(r.get("rule_id")) for r in pinned))


if __name__ == "__main__":
    unittest.main()
