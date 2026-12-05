# -*- coding: utf-8 -*-
"""Tests for Entry EV observer — POST freeze, path outcome, LUT/CF, governance."""
from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path("/home/azureuser/antigravity")
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

from scripts.research.entry_ev_observer import (  # noqa: E402
    AUTO_APPLY_LIVE,
    ENFORCE,
    LIVE,
    WIRE,
    EntryEvObserver,
    freeze_post_features,
)
from scripts.research.build_entry_ev_lut import build_lut, join_traces  # noqa: E402
from scripts.research.entry_ev_counterfactual_1h import run_cf  # noqa: E402
from datetime import datetime, timedelta, timezone  # noqa: E402

JST = timezone(timedelta(hours=9))


class TestEntryEvObserver(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.td = Path(self.tmp.name)
        self.obs_path = self.td / "entry_ev_observations.jsonl"
        self.obs = EntryEvObserver(path=self.obs_path)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_governance_lock(self) -> None:
        self.assertEqual(WIRE, "NO")
        self.assertEqual(ENFORCE, 0)
        self.assertEqual(LIVE, "OFF")
        self.assertIs(AUTO_APPLY_LIVE, False)

    def test_post_snapshot_not_overwritten_by_fill(self) -> None:
        post_feats = freeze_post_features(
            {
                "spread_bp": 1.5,
                "wobi_l1": 0.3,
                "ofi_1s": 0.2,
                "ofi_5s": 0.1,
                "cancel_velocity_qty_1s": 0.0,
                "book_replenish_ratio": 0.5,
                "queue_depletion_rate": 0.1,
                "ret15_bp": 0.0,
                "ret60_bp": 0.0,
                "micro_dev_bp": 0.05,
            }
        )
        tid = self.obs.on_post(
            source="UNIFIED",
            strategy_id="MS1x2_PROT",
            side="BUY",
            features=post_feats,
            posted=True,
            now=1_000.0,
        )
        # mutate caller's dict after POST — frozen must stay
        post_feats["ofi_1s"] = 9.99
        frozen = self.obs.frozen_features("UNIFIED", "MS1x2_PROT")
        self.assertIsNotNone(frozen)
        self.assertEqual(frozen["ofi_1s"], 0.2)

        self.obs.on_fill_result(
            source="UNIFIED",
            strategy_id="MS1x2_PROT",
            filled=True,
            now=1_001.0,
            entry_px=10_000_000.0,
            current_ofi_1s=-0.5,  # fill-time ofi differs
        )
        frozen2 = self.obs.frozen_features("UNIFIED", "MS1x2_PROT")
        self.assertEqual(frozen2["ofi_1s"], 0.2)

        rows = [json.loads(l) for l in self.obs_path.read_text().splitlines() if l.strip()]
        post_row = next(r for r in rows if r["event"] == "POST_SNAPSHOT")
        fill_row = next(r for r in rows if r["event"] == "FILL_RESULT")
        self.assertEqual(post_row["trace_id"], tid)
        self.assertEqual(post_row["ofi_1s"], 0.2)
        self.assertEqual(fill_row["post_features_frozen"]["ofi_1s"], 0.2)
        self.assertNotEqual(fill_row["post_to_fill_ofi_delta"], 0.0)

    def test_path_outcome_mfe_mae_hit_order(self) -> None:
        self.obs.on_post(
            source="TF",
            strategy_id="TF_BB_REENTRY_900",
            side="BUY",
            features=freeze_post_features({"spread_bp": 1.0, "ofi_1s": 0.0, "ofi_5s": 0.0, "wobi_l1": 0.0}),
            now=2_000.0,
        )
        self.obs.on_fill_result(
            source="TF",
            strategy_id="TF_BB_REENTRY_900",
            filled=True,
            now=2_001.0,
            entry_px=10_000_000.0,
            current_ofi_1s=0.0,
        )
        # path: +6bp first (MFE5), then -5 later
        self.obs.on_mark(source="TF", strategy_id="TF_BB_REENTRY_900", mid=10_006_000.0, now=2_003.0)
        self.obs.on_mark(source="TF", strategy_id="TF_BB_REENTRY_900", mid=9_995_000.0, now=2_010.0)
        self.obs.on_path_outcome(
            source="TF",
            strategy_id="TF_BB_REENTRY_900",
            realized_pnl_bp=-2.0,
            now=2_040.0,
            mid=9_998_000.0,
        )
        rows = [json.loads(l) for l in self.obs_path.read_text().splitlines() if l.strip()]
        path = next(r for r in rows if r["event"] == "PATH_OUTCOME")
        self.assertEqual(path["hit_order"], "HIT_MFE_5_FIRST")
        self.assertFalse(path["zero_mfe"])
        self.assertGreaterEqual(path["mfe_bp"], 5.0)
        self.assertLessEqual(path["mae_bp"], -4.0)
        self.assertIsNotNone(path["ae_1s"])
        self.assertEqual(path["realized_pnl_bp"], -2.0)
        self.assertGreaterEqual(path["hold_sec"], 30.0)

    def test_hit_mae_first_and_zero_mfe(self) -> None:
        self.obs.on_post(
            source="UNIFIED",
            strategy_id="VR1",
            side="BUY",
            features=freeze_post_features({"spread_bp": 2.0}),
            now=3_000.0,
        )
        self.obs.on_fill_result(
            source="UNIFIED",
            strategy_id="VR1",
            filled=True,
            now=3_001.0,
            entry_px=10_000_000.0,
        )
        # only slight adverse, never +0.5
        self.obs.on_mark(source="UNIFIED", strategy_id="VR1", mid=9_999_800.0, now=3_002.0)
        self.obs.on_path_outcome(
            source="UNIFIED",
            strategy_id="VR1",
            realized_pnl_bp=-0.2,
            now=3_020.0,
            mid=9_999_800.0,
        )
        path = [
            json.loads(l)
            for l in self.obs_path.read_text().splitlines()
            if '"PATH_OUTCOME"' in l
        ][-1]
        self.assertTrue(path["zero_mfe"])
        self.assertEqual(path["hit_order"], "OTHER")

    def test_build_lut_and_cf_metrics(self) -> None:
        # synthesize posts across toxic/favorable cells via ofi/wobi/spread
        now0 = datetime.now(JST).replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
        base = now0.timestamp() + 10
        # toxic-ish: adverse fill pnl
        for i in range(6):
            feats = freeze_post_features(
                {
                    "spread_bp": 2.5,
                    "wobi_l1": -0.3,
                    "ofi_1s": 0.2,
                    "ofi_5s": -0.2,  # flip → unstable
                    "book_replenish_ratio": 0.2,
                }
            )
            tid = self.obs.on_post(
                source="UNIFIED",
                strategy_id="TOX",
                side="BUY",
                features=feats,
                now=base + i,
            )
            self.obs.on_fill_result(
                source="UNIFIED",
                strategy_id="TOX",
                filled=True,
                now=base + i + 0.5,
                entry_px=1e7,
            )
            self.obs.on_path_outcome(
                source="UNIFIED",
                strategy_id="TOX",
                realized_pnl_bp=-2.0,
                now=base + i + 5,
                mid=1e7,
            )
        # favorable-ish
        for i in range(6):
            feats = freeze_post_features(
                {
                    "spread_bp": 0.5,
                    "wobi_l1": 0.4,
                    "ofi_1s": 0.3,
                    "ofi_5s": 0.2,
                    "book_replenish_ratio": 0.6,
                }
            )
            self.obs.on_post(
                source="UNIFIED",
                strategy_id="FAV",
                side="BUY",
                features=feats,
                now=base + 20 + i,
            )
            self.obs.on_fill_result(
                source="UNIFIED",
                strategy_id="FAV",
                filled=True,
                now=base + 20.5 + i,
                entry_px=1e7,
            )
            self.obs.on_path_outcome(
                source="UNIFIED",
                strategy_id="FAV",
                realized_pnl_bp=2.0,
                now=base + 25 + i,
                mid=1e7,
            )

        events = [
            json.loads(l) for l in self.obs_path.read_text().splitlines() if l.strip()
        ]
        traces = join_traces(events, version="v2")
        lut = build_lut(traces, prior=5.0, version="v2")
        self.assertGreaterEqual(lut["n_cells"], 27)
        self.assertTrue(all(math.isfinite(c["entry_ev_bp"]) for c in lut["table"].values()))

        lut_path = self.td / "distilled_entry_ev_lut.json"
        lut_path.write_text(json.dumps(lut), encoding="utf-8")

        # Force toxic tag on cells that had toxic posts for CF
        for ck, cell in lut["table"].items():
            if cell.get("n_post", 0) > 0 and cell.get("entry_ev_bp", 0) < 0:
                cell["regime_tag"] = "TOXIC_TAIL"
            elif cell.get("n_post", 0) > 0 and cell.get("entry_ev_bp", 0) > 0:
                cell["regime_tag"] = "STRONG_FAVORABLE"
        lut_path.write_text(json.dumps(lut), encoding="utf-8")

        start = now0
        end = now0 + timedelta(hours=1)
        cf = run_cf(
            hour_start=start,
            hour_end=end,
            obs_path=self.obs_path,
            lut_path=lut_path,
        )
        self.assertIn("Pass_N", cf)
        self.assertIn("Skip_N", cf)
        self.assertIn("Net_Delta_bp", cf)
        self.assertIn("Remaining_Net_bp", cf)
        self.assertGreaterEqual(cf["Pass_N"] + cf["Skip_N"], 12)
        # toxic skips of -2bp → GoodSkip > 0
        self.assertGreaterEqual(cf["Skip_N"], 1)
        self.assertGreaterEqual(cf["GoodSkip_bp"], 0.0)

    def test_exit_pin_untouched(self) -> None:
        rules_path = ROOT / "data" / "config" / "active_shadow_rules.json"
        self.assertTrue(rules_path.exists())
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
        # observer path must not rewrite rules
        self.obs.on_post(
            source="UNIFIED",
            strategy_id="X",
            side="BUY",
            features=freeze_post_features({}),
            now=time.time(),
        )
        after = rules_path.read_text(encoding="utf-8")
        self.assertEqual(before, after)
        pin_ids = [str(r.get("rule_id")) for r in pinned]
        self.assertTrue(any("ML_INVENTORY_HAZARD" in x for x in pin_ids))


if __name__ == "__main__":
    unittest.main()
