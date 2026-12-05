# -*- coding: utf-8 -*-
"""Tests for Entry EV Path Profiler V3 — POST-only, path join, fail-safe, governance."""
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

from scripts.research.entry_ev_v3_profiler import (  # noqa: E402
    AUTO_APPLY_LIVE,
    CLASS_NORMAL,
    CLASS_PRIME,
    CLASS_TOXIC,
    ENFORCE,
    LIVE,
    SKIP_RATE_MAX,
    WIRE,
    apply_skip_rate_cap,
    compute_raw_factors,
    fit_params,
    profile_post,
)
from scripts.research.entry_ev_observer import (  # noqa: E402
    EntryEvObserver,
    freeze_post_features,
)


class TestEntryEvV3(unittest.TestCase):
    def test_governance_lock(self) -> None:
        self.assertEqual(WIRE, "NO")
        self.assertEqual(ENFORCE, 0)
        self.assertEqual(LIVE, "OFF")
        self.assertIs(AUTO_APPLY_LIVE, False)

    def test_post_only_no_fill_leak(self) -> None:
        post = freeze_post_features(
            {
                "spread_bp": 1.2,
                "wobi_l1": 0.4,
                "ofi_1s": 0.25,
                "ofi_5s": 0.2,
                "cancel_velocity_qty_1s": 0.01,
                "book_replenish_ratio": 0.6,
                "wobi_velocity_1s": 0.02,
                "bid_depth_decay_1s": 0.0,
                "taker_trend_10s": 0.2,
                "vol_ratio_20": 2.5,
            }
        )
        # FILL-time contamination must not affect profile if not in POST freeze
        contaminated = dict(post)
        contaminated["fill_ofi_1s"] = -9.9
        contaminated["ae_1s"] = -5.0
        contaminated["fwd_max_drop_bp_2s"] = -10.0
        a = profile_post(post, "BUY")
        b = profile_post(contaminated, "BUY")
        self.assertEqual(a["entry_ofi_align"], b["entry_ofi_align"])
        self.assertEqual(a["toxic_inlet_score"], b["toxic_inlet_score"])
        self.assertEqual(a["predicted_entry_ev_bp"], b["predicted_entry_ev_bp"])
        # factors finite
        for k in (
            "entry_ofi_align",
            "book_decay_pressure",
            "toxic_cancel_exhaustion",
            "regime_trend_vr_imb",
            "toxic_inlet_score",
            "zero_mfe_pred",
            "predicted_entry_ev_bp",
        ):
            self.assertTrue(math.isfinite(float(a[k])))

    def test_four_factors_and_path_join_classes(self) -> None:
        # adverse: reverse ofi, cancel spike, hollow book
        toxic_feats = freeze_post_features(
            {
                "ofi_1s": -0.5,
                "ofi_5s": -0.4,
                "wobi_l1": -0.5,
                "cancel_velocity_qty_1s": 0.2,
                "book_replenish_ratio": 0.05,
                "wobi_velocity_1s": -0.3,
                "bid_depth_decay_1s": -0.5,
                "taker_trend_10s": -0.4,
                "vol_ratio_20": 3.0,
            }
        )
        fac = compute_raw_factors(toxic_feats, "BUY")
        self.assertLess(fac["entry_ofi_align"], 0.0)
        self.assertGreater(fac["toxic_cancel_exhaustion"], 0.0)
        self.assertGreater(fac["book_decay_pressure"], 0.0)

        # favorable
        prime_feats = freeze_post_features(
            {
                "ofi_1s": 0.4,
                "ofi_5s": 0.35,
                "wobi_l1": 0.6,
                "cancel_velocity_qty_1s": 0.0,
                "book_replenish_ratio": 0.8,
                "wobi_velocity_1s": 0.1,
                "bid_depth_decay_1s": 0.05,
                "taker_trend_10s": 0.5,
                "vol_ratio_20": 2.5,
            }
        )
        # fit params on synthetic labels for class separation
        train = []
        for i in range(40):
            train.append(
                {
                    "side": "BUY",
                    **toxic_feats,
                    "realized_pnl_bp": -3.0,
                    "zero_mfe": True,
                    "hit_order": "HIT_MAE_4_FIRST",
                    "mfe_bp": 0.1,
                }
            )
        for i in range(40):
            train.append(
                {
                    "side": "BUY",
                    **prime_feats,
                    "realized_pnl_bp": 4.0,
                    "zero_mfe": False,
                    "hit_order": "HIT_MFE_5_FIRST",
                    "mfe_bp": 6.0,
                }
            )
        params = fit_params(train)
        tox = profile_post(toxic_feats, "BUY", params)
        prm = profile_post(prime_feats, "BUY", params)
        self.assertGreater(tox["toxic_inlet_score"], prm["toxic_inlet_score"])
        self.assertLess(tox["predicted_entry_ev_bp"], prm["predicted_entry_ev_bp"])
        self.assertIn(tox["inlet_class"], (CLASS_TOXIC, CLASS_NORMAL))
        self.assertIn(prm["inlet_class"], (CLASS_PRIME, CLASS_NORMAL))
        # path join fields present as predictions
        self.assertGreaterEqual(tox["zero_mfe_pred"], 0.0)
        self.assertLessEqual(tox["zero_mfe_pred"], 1.0)

    def test_skip_rate_cap_failsafe(self) -> None:
        rows = []
        for i in range(100):
            rows.append(
                {
                    "v3_toxic_gate": True,
                    "toxic_inlet_score": 0.5 + i * 0.001,
                    "inlet_class": CLASS_TOXIC,
                    "realized_pnl_bp": -1.0,
                }
            )
        capped = apply_skip_rate_cap(rows, max_rate=SKIP_RATE_MAX)
        skip_n = sum(1 for r in capped if r.get("v3_toxic_gate"))
        self.assertLessEqual(skip_n, int(math.floor(100 * SKIP_RATE_MAX)))
        self.assertLessEqual(skip_n / 100.0, SKIP_RATE_MAX + 1e-12)

    def test_observer_does_not_alter_pin_or_orders(self) -> None:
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
            obs = EntryEvObserver(path=Path(td) / "obs.jsonl")
            tid = obs.on_post(
                source="UNIFIED",
                strategy_id="MS_TEST",
                side="BUY",
                features=freeze_post_features(
                    {
                        "ofi_1s": -0.3,
                        "ofi_5s": -0.2,
                        "cancel_velocity_qty_1s": 0.1,
                        "book_replenish_ratio": 0.1,
                        "wobi_l1": -0.2,
                    }
                ),
                posted=True,
                now=1_000.0,
            )
            self.assertTrue(tid)
            rows = [json.loads(l) for l in (Path(td) / "obs.jsonl").read_text().splitlines()]
            post = rows[0]
            self.assertEqual(post["event"], "POST_SNAPSHOT")
            self.assertIn("toxic_inlet_score", post)
            self.assertIn("inlet_class", post)
            # SHADOW only — posted flag recorded, no order mutation API
            self.assertTrue(post.get("posted"))
        after = rules_path.read_text(encoding="utf-8")
        self.assertEqual(before, after)
        self.assertTrue(any("ML_INVENTORY_HAZARD" in str(r.get("rule_id")) for r in pinned))


if __name__ == "__main__":
    unittest.main()
