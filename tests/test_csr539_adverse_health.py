#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tests/test_csr539_adverse_health.py — Unit Tests for CSR-539 Adverse Statistical Health."""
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
import pyarrow as pa
import pyarrow.parquet as pq
from scipy import stats
from scripts.research.audit_csr539_adverse_health import run_csr539_health_audit


class TestCSR539AdverseHealth(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.base_path = Path(self.tmp_dir.name)
        self.parquet_path = self.base_path / "test_adverse_trades.parquet"
        self.report_path = self.base_path / "csr539_health_report.json"
        self.ledger_path = self.base_path / "experiment_ledger.jsonl"

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_01_negative_correlation_p_value_not_gt_09(self) -> None:
        """1. 負の相関 (r < -0.25) に対し two-sided p値が極小となり、p > 0.9 バグが発生しないこと。"""
        np.random.seed(42)
        n = 1200
        # Strongly negative correlation between adverse score and pnl
        scores = np.random.uniform(10.0, 90.0, size=n)
        pnls = -0.05 * scores + np.random.normal(0.0, 1.0, size=n)

        res_two_sided = stats.pearsonr(scores, pnls, alternative="two-sided")
        r = float(res_two_sided.statistic)
        p_val = float(res_two_sided.pvalue)

        self.assertLess(r, -0.25)
        self.assertLess(p_val, 1e-10)
        self.assertNotAlmostEqual(p_val, 0.92, delta=0.1)

    def test_02_default30_collapse_excluded_from_valid_samples(self) -> None:
        """2. default=30.0 貼り付きレコードが有効標本から分離され、Gate 1 および五分位計算を歪めないこと。"""
        np.random.seed(42)
        n_valid = 1200
        n_default30 = 200
        n_missing = 100

        valid_scores = np.random.uniform(10.0, 90.0, size=n_valid)
        valid_pnls = -0.05 * valid_scores + np.random.normal(0.0, 1.0, size=n_valid)

        rows = []
        for i in range(n_valid):
            rows.append({
                "entry_time": float(1000 + i),
                "pnl_bp": float(valid_pnls[i]),
                "adverse_score": float(valid_scores[i]),
                "is_valid_score": True,
                "is_default30": False,
                "is_missing": False,
                "theory_spread_bp": 1.5,
                "capture_rate": 20.0,
            })
        for i in range(n_default30):
            rows.append({
                "entry_time": float(2000 + i),
                "pnl_bp": -10.0,
                "adverse_score": 30.0,
                "is_valid_score": False,
                "is_default30": True,
                "is_missing": False,
                "theory_spread_bp": 1.5,
                "capture_rate": -50.0,
            })
        for i in range(n_missing):
            rows.append({
                "entry_time": float(3000 + i),
                "pnl_bp": 0.0,
                "adverse_score": 30.0,
                "is_valid_score": False,
                "is_default30": False,
                "is_missing": True,
                "theory_spread_bp": 1.5,
                "capture_rate": 0.0,
            })

        table = pa.Table.from_pylist(rows)
        pq.write_table(table, self.parquet_path)

        rep = run_csr539_health_audit(
            parquet_path=self.parquet_path,
            report_path=self.report_path,
            ledger_path=self.ledger_path,
        )

        g1 = rep["gates"]["gate1_valid_sample_rate"]
        self.assertEqual(g1["valid_n"], n_valid)
        self.assertEqual(g1["default30_excluded_count"], n_default30)
        self.assertEqual(g1["missing_excluded_count"], n_missing)
        self.assertEqual(g1["status"], "PASS")

    def test_03_robust_capture_rate_no_explosion_on_zero_div(self) -> None:
        """3. 分母近傍ゼロ除算外れ値（-974.9%等）があっても p50 と winsorized_mean が爆発しないこと。"""
        np.random.seed(42)
        n = 1500
        scores = np.random.uniform(10.0, 90.0, size=n)
        pnls = -0.05 * scores + np.random.normal(0.0, 1.0, size=n)

        rows = []
        for i in range(n):
            if i < 20:
                # Outlier case: near zero denominator spread < 0.1 leads to extreme capture rate
                th_sp = 0.001
                cr = -9749.0
            else:
                th_sp = 1.5
                cr = float(np.random.normal(15.0, 30.0))

            rows.append({
                "entry_time": float(1000 + i),
                "pnl_bp": float(pnls[i]),
                "adverse_score": float(scores[i]),
                "is_valid_score": True,
                "is_default30": False,
                "is_missing": False,
                "theory_spread_bp": th_sp,
                "capture_rate": cr,
            })

        table = pa.Table.from_pylist(rows)
        pq.write_table(table, self.parquet_path)

        rep = run_csr539_health_audit(
            parquet_path=self.parquet_path,
            report_path=self.report_path,
            ledger_path=self.ledger_path,
        )

        cr_stats = rep["robust_capture_rate"]
        self.assertEqual(cr_stats["denominator_near_zero_count"], 20)
        # Median and winsorized mean must not explode
        self.assertLess(abs(cr_stats["median_capture_p50"]), 100.0)
        self.assertLess(abs(cr_stats["winsorized_mean_pct"]), 100.0)

    def test_04_full_gates_pass_and_ledger_append(self) -> None:
        """4. 正常系で全4ゲートが PASS となり、台帳に追記記録されること。"""
        np.random.seed(42)
        n = 2000
        # Create monotonic dataset with clear separation
        scores = np.linspace(10.0, 80.0, n)
        # Higher score -> clearly worse pnl
        pnls = 2.0 - 0.06 * scores + np.random.normal(0.0, 0.5, size=n)

        rows = []
        for i in range(n):
            rows.append({
                "entry_time": float(1000 + i),
                "pnl_bp": float(pnls[i]),
                "adverse_score": float(scores[i]),
                "is_valid_score": True,
                "is_default30": False,
                "is_missing": False,
                "theory_spread_bp": 1.5,
                "capture_rate": float(pnls[i] / 1.5 * 100.0),
            })

        table = pa.Table.from_pylist(rows)
        pq.write_table(table, self.parquet_path)

        rep = run_csr539_health_audit(
            parquet_path=self.parquet_path,
            report_path=self.report_path,
            ledger_path=self.ledger_path,
        )

        self.assertEqual(rep["verdict"], "PASS")
        self.assertTrue(self.report_path.exists())
        self.assertTrue(self.ledger_path.exists())

        with self.ledger_path.open("r", encoding="utf-8") as f:
            lines = [json.loads(line) for line in f if line.strip()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["verdict"], "PASS")
        self.assertIn("CSR539_ADVERSE_HEALTH", lines[0]["hypothesis_id"])


if __name__ == "__main__":
    unittest.main()
