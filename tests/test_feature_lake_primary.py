#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for Feature Lake primary features + distilled LUT + Unified A/B Δbp."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
import sys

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

from scripts.ml_pipeline.feature_primary import (  # noqa: E402
    compute_book_replenish_ratio,
    compute_cancel_velocity_features,
    compute_l2_structure_features,
    compute_queue_depletion_rate,
    infer_cancel_and_refill,
    safe_div,
)
from antigravity.quant_pipeline.distilled_policy import DistilledPolicyLUT  # noqa: E402
from scripts.research.unified_ab_metrics import compute_ab_delta  # noqa: E402


class TestFeaturePrimary(unittest.TestCase):
    def test_cancel_velocity_no_nan_zero_div(self) -> None:
        events = [(100.0, 0.5), (100.5, 0.25), (101.0, 0.1)]
        takers = [(100.2, 0.05)]
        out = compute_cancel_velocity_features(events, takers, now=101.0)
        for k, v in out.items():
            self.assertEqual(v, v)  # not NaN
            self.assertIsInstance(v, float)
        self.assertGreaterEqual(out["cancel_velocity_qty_1s"], 0.0)
        self.assertGreaterEqual(out["cancel_spike_no_taker"], 0.0)
        self.assertLessEqual(out["cancel_spike_no_taker"], 1.0)

    def test_book_replenish_zero_trade(self) -> None:
        out = compute_book_replenish_ratio(refill_qty=1.0, traded_qty=0.0, cancel_qty=0.0)
        self.assertEqual(out["book_replenish_ratio"], 0.0)
        self.assertEqual(out["book_regen_vs_evaporate"], 0.0)
        out2 = compute_book_replenish_ratio(1.0, 2.0, 2.0)
        self.assertAlmostEqual(out2["book_replenish_ratio"], 0.5)
        self.assertAlmostEqual(out2["liquidity_evaporate_tail"], 0.5)

    def test_queue_depletion_and_infer(self) -> None:
        qd = compute_queue_depletion_rate(1.0, 0.5, 1.0, 0.8, 0.5, 0.1, -0.2)
        self.assertAlmostEqual(qd["queue_depletion_rate_bid"], 1.0)
        self.assertEqual(qd["queue_depletion_rate_bid"], qd["queue_depletion_rate_bid"])
        c, r, t = infer_cancel_and_refill({100.0: 1.0}, {100.0: 0.4}, exec_size_same_side=0.3)
        self.assertAlmostEqual(c, 0.3)
        self.assertAlmostEqual(t, 0.3)
        self.assertEqual(safe_div(1.0, 0.0), 0.0)

    def test_l2_wall_vacuum_queue(self) -> None:
        # tip@100, thick wall 3 ticks behind @97
        bids = {100.0: 0.01, 99.0: 0.0, 98.0: 0.0, 97.0: 0.5}
        asks = {101.0: 0.02, 102.0: 0.0, 103.0: 0.4}
        out = compute_l2_structure_features(bids, asks, tick_jpy=1.0, band_ticks=10)
        self.assertGreaterEqual(out["l2_wall_bid_sz"], 0.5)
        self.assertAlmostEqual(out["l2_wall_bid_ticks_off"], 3.0)
        self.assertGreater(out["l2_vacuum_bid"], 0.0)
        self.assertAlmostEqual(out["l2_queue_ahead_bid"], 0.01)
        self.assertAlmostEqual(out["l2_queue_ahead_ask"], 0.02)
        self.assertGreater(out["l2_front_of_wall_bid_px"], 0.0)


class TestDistilledLUTGovernance(unittest.TestCase):
    def test_lut_governance_assert_and_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "distilled_policy_lut.json"
            doc = {
                "governance_lock": {
                    "WIRE": "NO",
                    "ENFORCE": 0,
                    "LIVE": "OFF",
                    "AUTO_APPLY_LIVE": False,
                },
                "reservation_skew": {
                    "default_offset_adjust_bp": 0.0,
                    "mu_edges": [-1.0, 0.0, 1.0],
                    "madv_edges": [0.5, 1.5, 3.0],
                    "table": {"1:1": {"offset_adjust_bp": -0.25}},
                },
                "inventory_hazard": {
                    "default_p_hardstop": 0.0,
                    "exit_p_threshold": 0.65,
                    "hold_edges": [10.0, 20.0, 30.0],
                    "dd_edges": [1.0, 2.0, 3.5],
                    "mfe_rec_edges": [0.5, 1.0, 2.0],
                    "table": {"1:2:0": {"p_hardstop": 0.8}},
                },
            }
            p.write_text(json.dumps(doc), encoding="utf-8")
            lut = DistilledPolicyLUT(p)
            self.assertEqual(lut.doc["governance_lock"]["LIVE"], "OFF")
            self.assertIs(lut.doc["governance_lock"]["AUTO_APPLY_LIVE"], False)
            adj = lut.offset_adjust_bp(0.0, 1.0)
            self.assertIsInstance(adj, float)
            hit, p_h = lut.should_hazard_exit(15.0, 2.5, 0.2)
            self.assertTrue(hit)
            self.assertGreaterEqual(p_h, 0.65)


class TestUnifiedABDelta(unittest.TestCase):
    def test_ab_delta_aggregation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ledger = Path(td) / "unified_ledger.jsonl"
            JST = timezone(timedelta(hours=9))
            t0 = datetime(2026, 11, 15, 10, 30, tzinfo=JST)
            rows = [
                {"strategy": "WOBIMM4x2_PROT", "ret_bp": 1.0, "time": t0.isoformat()},
                {"strategy": "WOBIMM4x2_PROT_MLB", "ret_bp": 1.5, "time": t0.isoformat()},
                {"strategy": "MS1x2_PROT", "ret_bp": 2.0, "time": t0.isoformat()},
                {"strategy": "MS1x2_PROT_MLB", "ret_bp": 1.0, "time": t0.isoformat(),
                 "exit_tag": "ML_INVENTORY_HAZARD_EXIT|x"},
            ]
            with ledger.open("w", encoding="utf-8") as f:
                for r in rows:
                    f.write(json.dumps(r) + "\n")
            start = datetime(2026, 11, 15, 10, 0, tzinfo=JST)
            end = datetime(2026, 11, 15, 11, 0, tzinfo=JST)
            out = compute_ab_delta(ledger, start, end)
            # Δ = (1.5-1.0) + (1.0-2.0) = -0.5
            self.assertAlmostEqual(out["h1"]["delta_bp"], -0.5, places=4)
            self.assertIn("UNIFIED A/B", out["line"])
            self.assertIn("LIVE=OFF", out["line"])
            self.assertEqual(out["governance_lock"]["ENFORCE"], 0)
            # Empty Lane B → paired delta 0 (no A-cum artifact)
            ledger2 = Path(td) / "ledger2.jsonl"
            with ledger2.open("w", encoding="utf-8") as f:
                f.write(json.dumps({"strategy": "WOBIMM4x2_PROT", "ret_bp": 9.0, "time": t0.isoformat()}) + "\n")
            out2 = compute_ab_delta(ledger2, start, end)
            self.assertEqual(out2["h1"]["delta_bp"], 0.0)


if __name__ == "__main__":
    unittest.main()
