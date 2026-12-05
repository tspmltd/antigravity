#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_ml_auto_trainer.py — Unit Tests for Automated ML Trainer & Distiller v2."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

VENV_SITE = ROOT / "venv" / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
if VENV_SITE.exists() and str(VENV_SITE) not in sys.path:
    sys.path.insert(0, str(VENV_SITE))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
), "GOVERNANCE_VIOLATION"

import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier
from scripts.research.ml_auto_trainer import (
    FORCE_CROSS_SLIP_BP,
    assert_no_feature_leakage,
    distill_policy_lut,
    evaluate_composite_counterfactual,
    evaluate_counterfactual,
    evaluate_inventory_hazard_family,
    extract_composite_tree_paths,
    prepare_features,
    run_training_pipeline_v2,
    score_pnl_deltas,
    _enforce_hazard_monotonicity,
)
from scripts.unified.rule_hot_reloader import RuleHotReloader


class TestMLAutoTrainer(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.tmp_dir.name)
        self.ledger_path = self.base_path / "experiment_ledger.jsonl"
        self.catalog_path = self.base_path / "rule_catalog.json"
        self.config_path = self.base_path / "active_shadow_rules.json"
        self.trade_log_path = self.base_path / "unified_ledger.jsonl"

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_01_future_leakage_assertion(self) -> None:
        """1. 未来リークカラム混入時に AssertionError で強制停止すること。"""
        # Clean features should pass
        clean_features = ["wobi_l1", "spread_bp", "micro_dev", "cancel_rate_1s"]
        assert_no_feature_leakage(clean_features)

        # Forbidden leak prefixes should fail
        leak_candidates = [
            "fwd_ret_5s",
            "y_toxic_flag",
            "label_markout",
            "realized_pnl_bp",
            "ae_max_drop",
            "mfe_bp",
            "mae_bp",
        ]
        for leak_col in leak_candidates:
            with self.assertRaises(AssertionError) as ctx:
                assert_no_feature_leakage(["wobi_l1", leak_col])
            self.assertIn("LEAKAGE_DETECTED", str(ctx.exception))

    def test_01b_score_pnl_deltas_requires_cross_cost_and_gates(self) -> None:
        self.assertEqual(FORCE_CROSS_SLIP_BP, -1.5)
        # 40 winning +1bp trades after -1.5 cost → each -0.5 → FAIL (net negative)
        sweet = np.full(40, 1.0) + FORCE_CROSS_SLIP_BP
        scored_bad = score_pnl_deltas(sweet)
        self.assertEqual(scored_bad["verdict"], "FAIL")
        # Strong positive deltas pass gates
        strong = np.full(40, 3.0)
        scored_ok = score_pnl_deltas(strong)
        self.assertEqual(scored_ok["verdict"], "PASS")
        self.assertGreater(scored_ok["leave_top3_net_bp"], 0.0)
        self.assertGreater(scored_ok["PF"], 1.2)

    def test_02_oos_n_under_30_verdict_need_more_data(self) -> None:
        """2. OOS_N < 30 の場合に PASS にならず NEED_MORE_DATA となること。"""
        n = 100
        df = pd.DataFrame({
            "wobi_l1": [0.1] * 90 + [0.8] * 10,
            "delta_mid_5s": [-2.0] * 100,
        })
        condition = {
            "feature": "wobi_l1",
            "op": ">",
            "threshold": 0.5,
        }
        oos_n, net_delta_bp, p_val, verdict = evaluate_counterfactual(condition, df, "delta_mid_5s")
        self.assertEqual(oos_n, 10)
        self.assertEqual(verdict, "NEED_MORE_DATA")

    def test_03_extracted_composite_tree_paths(self) -> None:
        """3. 決定木から深さ2〜3の複合条件パス（AND論理）が正しく抽出されること。"""
        np.random.seed(42)
        n = 300
        x1 = np.random.uniform(0, 10, n)
        x2 = np.random.uniform(0, 10, n)
        # Hazard when x1 > 5 AND x2 > 5
        y = ((x1 > 5.0) & (x2 > 5.0)).astype(int)

        clf = LGBMClassifier(max_depth=3, num_leaves=7, n_estimators=10, random_state=42, verbose=-1)
        clf.fit(pd.DataFrame({"x1": x1, "x2": x2}), y)

        paths = extract_composite_tree_paths(clf, ["x1", "x2"], max_depth=3)
        self.assertGreater(len(paths), 0)
        for conds, leaf_val, cnt in paths:
            self.assertGreaterEqual(len(conds), 2)
            self.assertLessEqual(len(conds), 3)
            for c in conds:
                self.assertIn(c["feature"], ["x1", "x2"])
                self.assertIn(c["op"], [">", ">=", "<", "<="])
                self.assertIsInstance(c["threshold"], float)

    def test_04_composite_and_hot_reloader_evaluation(self) -> None:
        """4. RuleHotReloader が複合条件（AND論理）を全一致のみ VETO 発動と評価すること。"""
        composite_rule = {
            "rule_id": "TEST_COMPOSITE_VETO",
            "rule_type": "ENTRY_VETO",
            "enabled": True,
            "conditions": [
                {"feature": "spread_bp", "op": ">", "threshold": 2.0},
                {"feature": "wobi_l1", "op": ">", "threshold": 0.5},
            ],
            "evidence": {
                "oos_n": 50,
                "p_value": 0.01,
                "net_delta_bp": 15.0,
            },
        }

        shadow_config_doc = {
            "schema_version": "1.0",
            "target_env": "UNIFIED_DRYRUN_SHADOW",
            "governance_lock": {
                "WIRE": "NO",
                "ENFORCE": 0,
                "LIVE": "OFF",
                "AUTO_APPLY_LIVE": False,
            },
            "updated_at_jst": "2026-11-13T15:00:00+09:00",
            "active_rules": [composite_rule],
        }
        with self.config_path.open("w", encoding="utf-8") as f:
            json.dump(shadow_config_doc, f)

        reloader = RuleHotReloader(self.config_path)
        self.assertEqual(len(reloader.active_veto_rules), 1)

        # Case 1: Both conditions match -> VETO triggered (True)
        hit, r_id = reloader.evaluate_shadow_veto({"spread_bp": 2.5, "wobi_l1": 0.6})
        self.assertTrue(hit)
        self.assertEqual(r_id, "TEST_COMPOSITE_VETO")

        # Case 2: Only spread_bp matches -> NOT triggered (False)
        hit, _ = reloader.evaluate_shadow_veto({"spread_bp": 2.5, "wobi_l1": 0.4})
        self.assertFalse(hit)

        # Case 3: Only wobi_l1 matches -> NOT triggered (False)
        hit, _ = reloader.evaluate_shadow_veto({"spread_bp": 1.5, "wobi_l1": 0.6})
        self.assertFalse(hit)

        # Case 4: Neither condition matches -> NOT triggered (False)
        hit, _ = reloader.evaluate_shadow_veto({"spread_bp": 1.5, "wobi_l1": 0.4})
        self.assertFalse(hit)

        # Case 5: Missing feature -> NOT triggered (False, fail-safe)
        hit, _ = reloader.evaluate_shadow_veto({"spread_bp": 2.5})
        self.assertFalse(hit)

    def test_05_hazard_skew_families_and_lut(self) -> None:
        """5. Entry Veto廃止後、InventoryHazard + ReservationSkew が台帳記録され LUT が生成されること。"""
        np.random.seed(42)
        n_samples = 400
        timestamps = np.arange(1000, 1000 + n_samples)
        cancel_v = np.abs(np.random.randn(n_samples))
        replenish = np.abs(np.random.randn(n_samples))
        micro = np.random.randn(n_samples)
        hardstop = ((cancel_v > 0.8) & (replenish < 0.5)).astype(int)
        m_adv = hardstop * 3.0 + (1 - hardstop) * 0.5
        mu = micro
        offset = 0.25 * mu - 0.35 * m_adv

        synth_df = pd.DataFrame({
            "timestamp": timestamps,
            "mid": [10000.0] * n_samples,
            "spread_bp": np.random.uniform(0.5, 3.0, n_samples),
            "micro_dev": micro,
            "cancel_velocity_qty_1s": cancel_v,
            "cancel_velocity_qty_3s": cancel_v * 0.8,
            "cancel_spike_no_taker": np.clip(cancel_v / (cancel_v + 1.0), 0, 1),
            "book_replenish_ratio": replenish,
            "queue_depletion_rate_bid": cancel_v * 0.1,
            "queue_depletion_rate_ask": cancel_v * 0.05,
            "hold_sec": np.full(n_samples, 15.0),
            "drawdown_bp": m_adv,
            "mfe_recovery_bp": np.full(n_samples, 0.4),
            "label_hardstop_proxy": hardstop,
            "label_m_adv_bp": m_adv,
            "label_mu_1s_bp": mu,
            "label_offset_adjust_bp": offset,
            "fwd_max_drop_bp_2s": m_adv,
            "fwd_max_rise_bp_2s": np.maximum(0.0, mu),
        })
        parquet_path = self.base_path / "synthetic_dataset.parquet"
        synth_df.to_parquet(parquet_path)

        import scripts.research.ml_auto_trainer as mat
        lut_path = self.base_path / "distilled_policy_lut.json"
        orig_lut = mat.LUT_PATH
        mat.LUT_PATH = lut_path
        try:
            results = run_training_pipeline_v2(
                data_path=parquet_path,
                ledger_path=self.ledger_path,
                catalog_path=self.catalog_path,
                trade_log_path=self.trade_log_path,
            )
        finally:
            mat.LUT_PATH = orig_lut

        family_names = {r["family"] for r in results}
        self.assertIn("ML_FAMILY_INVENTORY_HAZARD", family_names)
        self.assertIn("ML_FAMILY_RESERVATION_SKEW", family_names)
        self.assertNotIn("ML_FAMILY_FRESH_COMBO", family_names)
        self.assertNotIn("ML_FAMILY_VACUUM_VETO", family_names)

        self.assertTrue(lut_path.exists())
        lut = json.loads(lut_path.read_text(encoding="utf-8"))
        self.assertEqual(lut["governance_lock"]["LIVE"], "OFF")
        self.assertIs(lut["governance_lock"]["AUTO_APPLY_LIVE"], False)
        self.assertFalse(lut.get("entry_veto_enabled", True))

        self.assertTrue(self.ledger_path.exists())
        with self.ledger_path.open("r", encoding="utf-8") as f:
            ledger_lines = [json.loads(line) for line in f if line.strip()]
        self.assertEqual(len(ledger_lines), len(results))
        for entry in ledger_lines:
            self.assertIn("family", entry)
            self.assertIn("hypothesis_id", entry)
            self.assertIn("n_oos", entry)
            self.assertIn("verdict", entry)
            self.assertIn("stdout_sha256", entry)
            self.assertIs(entry.get("entry_veto_enabled"), False)



    def test_lut_max_p_and_monotonicity(self) -> None:
        """LUT calibration: lut_max_p >= 0.65 and dd-axis nondecreasing."""
        import json
        from scripts.research import ml_auto_trainer as mat
        out = self.base_path / "distilled_policy_lut.json"
        # Build synthetic snaps via monkeypatch loader
        snaps = pd.DataFrame(
            [
                {"timestamp": i, "hold_sec": h, "drawdown_bp": d, "mfe_recovery_bp": m,
                 "label_tail_loss": int(d >= 3.5 and m <= 0.5), "ret_bp": -6.0 if d >= 3.5 else 1.0, "source": "synth"}
                for i, (h, d, m) in enumerate(
                    [(12, 0.5, 2.0), (12, 1.5, 1.0), (15, 2.5, 0.5), (18, 4.0, 0.2),
                     (22, 0.5, 2.0), (22, 1.5, 1.0), (25, 2.5, 0.5), (28, 4.0, 0.2)] * 20
                )
            ]
        )
        orig = mat._load_inventory_hazard_snapshots
        mat._load_inventory_hazard_snapshots = lambda: snaps
        try:
            distill_policy_lut(
                hazard_clf=None,
                skew_reg=None,
                hazard_features=[],
                skew_features=[],
                train_df=pd.DataFrame(),
                out_path=out,
            )
        finally:
            mat._load_inventory_hazard_snapshots = orig
        doc = json.loads(out.read_text(encoding="utf-8"))
        ih = doc["inventory_hazard"]
        ps = [float(v["p_hardstop"]) for v in ih["table"].values()]
        self.assertGreaterEqual(max(ps), 0.65)
        # dd monotonicity at fixed hold/mfe bucket indices
        for i in range(4):
            for k in range(4):
                prev = -1.0
                for j in range(4):
                    p = float(ih["table"][f"{i}:{j}:{k}"]["p_hardstop"])
                    self.assertGreaterEqual(p + 1e-9, prev)
                    prev = p

    def test_enforce_hazard_monotonicity_helper(self) -> None:
        g = np.array([
            [[0.2, 0.4], [0.1, 0.3]],
            [[0.15, 0.5], [0.6, 0.2]],
        ], dtype=float)
        out = _enforce_hazard_monotonicity(g)
        self.assertTrue(np.all(out[1] >= out[0] - 1e-9))


if __name__ == "__main__":
    unittest.main()
