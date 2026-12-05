#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Unit tests for MS1 EXIT_LEAD_LONG_V2O3 kit."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from antigravity.quant_pipeline.ms1_exit_lead import (
    ExitLeadLongV2O3,
    help_bp,
    help_bp_slip,
    load_long_v2o3,
    micro_skew_bp,
    scores_from_book,
    summarize_cf,
    v2o3_fires,
)


class TestMs1ExitLead(unittest.TestCase):
    def test_load_long_v2o3_from_repo(self) -> None:
        spec = load_long_v2o3()
        self.assertEqual(spec.name, "EXIT_LEAD_LONG_V2O3")
        self.assertEqual(len(spec.features), 3)
        self.assertEqual(len(spec.thresholds), 3)
        self.assertIn("score_cancel_asym", spec.features)
        self.assertIn("score_neg_micro", spec.features)
        self.assertIn("score_t01_skew", spec.features)

    def test_micro_skew_and_scores(self) -> None:
        # bid-heavy micro → positive skew → neg scores negative
        skew = micro_skew_bp(100.0, 101.0, 10.0, 1.0)
        self.assertGreater(skew, 0.0)
        sc = scores_from_book(
            bb=100.0, ba=101.0, bb_sz=10.0, ba_sz=1.0, cancel_bid=0.5, cancel_ask=0.1
        )
        self.assertAlmostEqual(sc["score_cancel_asym"], 0.4)
        self.assertAlmostEqual(sc["score_neg_micro"], -skew)
        self.assertAlmostEqual(sc["score_t01_skew"], sc["score_neg_micro"])

    def test_v2o3_fire_logic(self) -> None:
        spec = load_long_v2o3()
        # force fail
        low = {f: spec.thresholds[i] - 1.0 for i, f in enumerate(spec.features)}
        ok, why = v2o3_fires(low, spec)
        self.assertFalse(ok)
        self.assertIn("FAIL", why)
        # force pass
        high = {f: spec.thresholds[i] + 1.0 for i, f in enumerate(spec.features)}
        ok2, why2 = v2o3_fires(high, spec)
        self.assertTrue(ok2)
        self.assertIn("FIRE", why2)

    def test_cooldown(self) -> None:
        lead = ExitLeadLongV2O3.from_json()
        # inject scores above thr
        lead.last_scores = {
            f: thr + 1.0 for f, thr in zip(lead.spec.features, lead.spec.thresholds)
        }
        ok1, _, _ = lead.try_fire(100.0)
        self.assertTrue(ok1)
        ok2, why2, _ = lead.try_fire(101.0)  # within 5s
        self.assertFalse(ok2)
        self.assertIn("COOLDOWN", why2)
        ok3, _, _ = lead.try_fire(106.0)
        self.assertTrue(ok3)
        self.assertEqual(lead.n_fires, 2)

    def test_update_cancel_flow(self) -> None:
        lead = ExitLeadLongV2O3.from_json()
        lead.update(1.0, {100.0: 1.0}, {101.0: 1.0})
        sc = lead.update(2.0, {100.0: 0.4}, {101.0: 1.0})  # bid cancel 0.6
        self.assertAlmostEqual(sc["score_cancel_asym"], 0.6)

    def test_help_and_scorecard(self) -> None:
        self.assertAlmostEqual(help_bp(1.0, -2.0), 3.0)
        self.assertAlmostEqual(help_bp_slip(1.0, -2.0, slip_bp=1.0), 2.0)
        rows = [
            {
                "closed": True,
                "help_bp": 2.0,
                "help_bp_slip": 1.0,
                "baseline_pnl_bp": -1.0,
                "n_fire_total": 1,
            },
            {
                "closed": True,
                "help_bp": -3.0,
                "help_bp_slip": -4.0,
                "baseline_pnl_bp": 5.0,
                "n_fire_total": 2,
            },
        ]
        s = summarize_cf(rows)
        self.assertEqual(s["n_closed"], 2)
        self.assertAlmostEqual(s["mean_help_bp"], -0.5)
        self.assertAlmostEqual(s["false_cut_rate"], 0.5)
        self.assertFalse(s["active_exit_ready"])
        self.assertFalse(s["economic_pass"])

    def test_load_rejects_bad_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "bad.json"
            p.write_text(json.dumps({"long_adverse": {"composite_v2o3": {}}}), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_long_v2o3(p)


if __name__ == "__main__":
    unittest.main()
