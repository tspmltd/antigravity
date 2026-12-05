#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TF Adverse Lead unit + CF smoke (score≥55 must not drive veto)."""
from __future__ import annotations

import json
import unittest
from pathlib import Path
from types import SimpleNamespace

from antigravity.quant_pipeline.tf_adverse_lead import (
    TfAdverseLead,
    cf_entry_vacuum_rows,
    cf_path_cut_rows,
)
from antigravity.quant_pipeline.run_dryrun_tf1a_wobi_honest import TF1AWobiHonestDryRun
from antigravity.quant_pipeline.honest_adverse_kit import HonestAdverseKit, StrategyProfile


ROOT = Path(__file__).resolve().parents[1]
TF1A_LEDGER = ROOT / "data" / "mm_research" / "tf1a_wobi_honest_dryrun" / "paired_ledger.jsonl"


class TestTfAdverseLeadUnit(unittest.TestCase):
    def test_score55_does_not_veto(self):
        lead = TfAdverseLead(entry_enabled=True)
        d = lead.evaluate_entry(vacuum_score=0.2, adverse_score=70.0)
        self.assertFalse(d.veto)
        self.assertTrue(d.score55_obs)

    def test_vacuum_vetoes(self):
        lead = TfAdverseLead(entry_enabled=True)
        d = lead.evaluate_entry(vacuum_score=0.55, adverse_score=40.0)
        self.assertTrue(d.veto)
        self.assertIn("LEAD_ENTRY_VACUUM", d.reason)

    def test_path_cut_before_hard_stop(self):
        lead = TfAdverseLead(path_enabled=True)
        d = lead.evaluate_path(
            ae_1s=-1.4, unrealized_bp=-1.2, peak_pnl_bp=0.5, hard_stop_bp=-4.0
        )
        self.assertTrue(d.cut)
        self.assertIn("lead_ae1s", d.reason)

    def test_path_no_cut_when_green_or_recovered(self):
        lead = TfAdverseLead(path_enabled=True)
        self.assertFalse(
            lead.evaluate_path(ae_1s=-1.4, unrealized_bp=0.5, peak_pnl_bp=0.5).cut
        )
        self.assertFalse(
            lead.evaluate_path(ae_1s=-1.4, unrealized_bp=-1.0, peak_pnl_bp=5.5).cut
        )

    def test_path_defers_to_hard_stop(self):
        lead = TfAdverseLead(path_enabled=True)
        d = lead.evaluate_path(
            ae_1s=-2.0, unrealized_bp=-4.2, peak_pnl_bp=0.0, hard_stop_bp=-4.0
        )
        self.assertFalse(d.cut)

    def test_trend_kit_ignores_score55(self):
        kit = HonestAdverseKit(
            lane="TF_TEST", save_dir="/tmp", profile=StrategyProfile.TREND
        )
        self.assertFalse(kit.should_veto_entry(80.0)[0])


class TestTf1aLeadExitWire(unittest.TestCase):
    def _stub(self):
        lead = TfAdverseLead(path_enabled=True, entry_enabled=True)
        obj = SimpleNamespace(
            TARGET_MIN_PROFIT_BP=TF1AWobiHonestDryRun.TARGET_MIN_PROFIT_BP,
            TRAILING_ACTIVATION_BP=TF1AWobiHonestDryRun.TRAILING_ACTIVATION_BP,
            TRAILING_STEP_BP=TF1AWobiHonestDryRun.TRAILING_STEP_BP,
            HARD_STOP_BP=TF1AWobiHonestDryRun.HARD_STOP_BP,
            PROFIT_LOCK_BP=TF1AWobiHonestDryRun.PROFIT_LOCK_BP,
            peak_pnl_bp=0.0,
            entry_ts=1.0,
            breakeven_locked=False,
            lead=lead,
            _adverse_trigger_bp=None,
            _adverse_trigger_ts=0.0,
            wobi3=SimpleNamespace(entry_price=10_000_000.0),
        )
        obj._update_trend_context = lambda mid, now: (0.0, 0.0)
        obj._active_ae_record = lambda: None
        return obj

    def test_lead_cut_fires_before_minus_4(self):
        stub = self._stub()
        mid = 10_000_000.0 * (1.0 - 1.5e-4)  # -1.5bp
        ok, tag, _, why = TF1AWobiHonestDryRun._eval_tf_exit(
            stub, mid, {"ae_1s": -1.6}, 10.0
        )
        self.assertTrue(ok)
        self.assertEqual(tag, "LEAD_ADVERSE_CUT")
        self.assertIn("lead_ae1s", why)
        self.assertEqual(stub.lead.path_cuts, 1)


@unittest.skipUnless(TF1A_LEDGER.exists(), "TF1A ledger missing")
class TestTfAdverseLeadCF(unittest.TestCase):
    def test_path_cf_positive_precision(self):
        with TF1A_LEDGER.open() as fh:
            rows = [json.loads(l) for l in fh if l.strip()]
        out = cf_path_cut_rows(rows)
        self.assertGreater(out["n_cut"], 50)
        self.assertGreaterEqual(out["precision_hs"], 0.70)
        self.assertGreater(out["delta_bp"], 0.0)

    def test_vacuum_cf_non_negative(self):
        with TF1A_LEDGER.open() as fh:
            rows = [json.loads(l) for l in fh if l.strip()]
        out = cf_entry_vacuum_rows(rows)
        self.assertGreater(out["n_base"], 50)
        self.assertGreater(out["n_veto"], 0)
        # Counterfactual delta is signed evidence, not a clamped improvement KPI.
        veto_pnl = sum(
            float(r.get("pnl_bp") or 0.0)
            for r in rows
            if r.get("entry_vacuum_score") is not None
            and float(r.get("entry_vacuum_score") or 0.0) >= out["vacuum_veto"]
        )
        self.assertAlmostEqual(out["delta_bp"], round(-veto_pnl, 3), places=3)


if __name__ == "__main__":
    unittest.main()
