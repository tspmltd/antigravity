#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/research/audit_csr539_adverse_health.py — CSR-539 Adverse Statistical Health Audit.

Verifies:
  Gate 1: Valid sample rate (valid_N >= 1,000, valid_rate >= 50%)
  Gate 2: Negative correlation significance (Pearson r < -0.10, Spearman rho < -0.10, two-sided p < 0.01)
  Gate 3: Quintile monotonicity (Score 0-20 expected PnL > Score 60-80 expected PnL)
  Gate 4: Chronological OOS reproducibility (Train 70% and Test 30% both hold)
  Robust Capture Rate: p10, p25, p50, p75, p90, winsorized mean (excluding zero-denominator)

Governance Lock:
  WIRE = "NO"
  ENFORCE = 0
  LIVE = "OFF"
  AUTO_APPLY_LIVE = False
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

VENV_SITE = ROOT / "venv" / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
if VENV_SITE.exists() and str(VENV_SITE) not in sys.path:
    sys.path.insert(0, str(VENV_SITE))

import duckdb
import numpy as np
from scipy import stats

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

JST = timezone(timedelta(hours=9))
DEFAULT_PARQUET_PATH = ROOT / "data" / "audit" / "adverse_trades_csr539.parquet"
DEFAULT_REPORT_PATH = ROOT / "data" / "audit" / "csr539_health_report.json"
DEFAULT_LEDGER_PATH = ROOT / "data" / "audit" / "experiment_ledger.jsonl"


def run_csr539_health_audit(
    parquet_path: Optional[Path | str] = None,
    report_path: Optional[Path | str] = None,
    ledger_path: Optional[Path | str] = None,
) -> Dict[str, Any]:
    """Execute CSR-539 statistical integrity audit on Parquet dataset via DuckDB."""
    assert (
        WIRE == "NO"
        and ENFORCE == 0
        and LIVE == "OFF"
        and AUTO_APPLY_LIVE is False
    ), "GOVERNANCE_VIOLATION"

    p_parquet = Path(parquet_path) if parquet_path else DEFAULT_PARQUET_PATH
    p_report = Path(report_path) if report_path else DEFAULT_REPORT_PATH
    p_ledger = Path(ledger_path) if ledger_path else DEFAULT_LEDGER_PATH

    if not p_parquet.exists():
        raise FileNotFoundError(f"Parquet dataset not found at {p_parquet}")

    # Single-thread and 1GB memory limit per governance rules
    conn = duckdb.connect(":memory:")
    conn.execute("SET threads TO 1; SET memory_limit = '1GB';")

    # 1. Gate 1: Sample counts and validity rate
    counts = conn.execute(f"""
        SELECT 
            COUNT(*) as total_n,
            COUNT(CASE WHEN is_valid_score THEN 1 END) as valid_n,
            COUNT(CASE WHEN is_default30 THEN 1 END) as default30_n,
            COUNT(CASE WHEN is_missing THEN 1 END) as missing_n
        FROM '{p_parquet.resolve()}'
    """).fetchone()

    total_n = int(counts[0])
    valid_n = int(counts[1])
    default30_n = int(counts[2])
    missing_n = int(counts[3])
    valid_rate = (valid_n / total_n) if total_n > 0 else 0.0

    gate1_pass = (valid_n >= 1000) and (valid_rate >= 0.50)

    # 2. Gate 2: Fetch valid subset for Pearson and Spearman two-sided correlation
    valid_df = conn.execute(f"""
        SELECT entry_time, adverse_score, pnl_bp
        FROM '{p_parquet.resolve()}'
        WHERE is_valid_score = true
        ORDER BY entry_time ASC
    """).fetchdf()

    scores = valid_df["adverse_score"].astype(float).values
    pnls = valid_df["pnl_bp"].astype(float).values

    if len(scores) >= 3:
        res_pearson = stats.pearsonr(scores, pnls, alternative="two-sided")
        pearson_r = float(res_pearson.statistic)
        pearson_p = float(res_pearson.pvalue)

        res_spearman = stats.spearmanr(scores, pnls, alternative="two-sided")
        spearman_rho = float(res_spearman.statistic)
        spearman_p = float(res_spearman.pvalue)
    else:
        pearson_r, pearson_p, spearman_rho, spearman_p = 0.0, 1.0, 0.0, 1.0

    gate2_pass = (
        pearson_r < -0.10
        and spearman_rho < -0.10
        and pearson_p < 0.01
        and spearman_p < 0.01
    )

    # 3. Gate 3: Quintiles Monotonicity
    bins_data = conn.execute(f"""
        SELECT 
            CASE 
                WHEN adverse_score < 20.0 THEN '0-20'
                WHEN adverse_score < 40.0 THEN '20-40'
                WHEN adverse_score < 60.0 THEN '40-60'
                WHEN adverse_score < 80.0 THEN '60-80'
                ELSE '80-100'
            END as bin_name,
            COUNT(*) as bin_count,
            AVG(pnl_bp) as avg_pnl_bp
        FROM '{p_parquet.resolve()}'
        WHERE is_valid_score = true
        GROUP BY 1
        ORDER BY 1
    """).fetchall()

    quintiles: Dict[str, Dict[str, float]] = {}
    for b_name, b_cnt, b_avg in bins_data:
        quintiles[b_name] = {
            "count": int(b_cnt),
            "avg_pnl_bp": round(float(b_avg), 4),
        }

    pnl_0_20 = quintiles.get("0-20", {}).get("avg_pnl_bp", 0.0)
    pnl_60_80 = quintiles.get("60-80", {}).get("avg_pnl_bp", 0.0)
    pnl_diff_sweet_vs_toxic = round(pnl_0_20 - pnl_60_80, 4)

    gate3_pass = (pnl_0_20 > pnl_60_80)

    # 4. Gate 4: Chronological Train 70% / OOS Test 30% Reproducibility
    split_idx = int(len(scores) * 0.70)
    train_scores, train_pnls = scores[:split_idx], pnls[:split_idx]
    test_scores, test_pnls = scores[split_idx:], pnls[split_idx:]

    if len(train_scores) >= 3 and len(test_scores) >= 3:
        r_tr = float(stats.pearsonr(train_scores, train_pnls, alternative="two-sided").statistic)
        rho_tr = float(stats.spearmanr(train_scores, train_pnls, alternative="two-sided").statistic)
        r_te = float(stats.pearsonr(test_scores, test_pnls, alternative="two-sided").statistic)
        rho_te = float(stats.spearmanr(test_scores, test_pnls, alternative="two-sided").statistic)

        pnl_tr_0_20 = np.mean(train_pnls[train_scores < 20.0]) if np.any(train_scores < 20.0) else 0.0
        pnl_tr_60_80 = np.mean(train_pnls[(train_scores >= 60.0) & (train_scores < 80.0)]) if np.any((train_scores >= 60.0) & (train_scores < 80.0)) else 0.0

        pnl_te_0_20 = np.mean(test_pnls[test_scores < 20.0]) if np.any(test_scores < 20.0) else 0.0
        pnl_te_60_80 = np.mean(test_pnls[(test_scores >= 60.0) & (test_scores < 80.0)]) if np.any((test_scores >= 60.0) & (test_scores < 80.0)) else 0.0

        gate4_pass = (
            r_tr < 0.0
            and rho_tr < 0.0
            and pnl_tr_0_20 > pnl_tr_60_80
            and r_te < 0.0
            and rho_te < 0.0
            and pnl_te_0_20 > pnl_te_60_80
        )
    else:
        r_tr, rho_tr, r_te, rho_te = 0.0, 0.0, 0.0, 0.0
        pnl_tr_0_20, pnl_tr_60_80, pnl_te_0_20, pnl_te_60_80 = 0.0, 0.0, 0.0, 0.0
        gate4_pass = False

    # 5. Robust Capture Rate Statistics (excluding denominator near-zero < 0.1bp)
    cr_res = conn.execute(f"""
        SELECT 
            COUNT(CASE WHEN theory_spread_bp < 0.1 THEN 1 END) as near_zero_div_n,
            COUNT(CASE WHEN theory_spread_bp >= 0.1 AND capture_rate IS NOT NULL THEN 1 END) as valid_cr_n
        FROM '{p_parquet.resolve()}'
    """).fetchone()

    near_zero_div_n = int(cr_res[0])
    valid_cr_n = int(cr_res[1])

    cr_vals_df = conn.execute(f"""
        SELECT capture_rate
        FROM '{p_parquet.resolve()}'
        WHERE theory_spread_bp >= 0.1 AND capture_rate IS NOT NULL
    """).fetchdf()

    if len(cr_vals_df) > 0:
        cr_arr = cr_vals_df["capture_rate"].astype(float).values
        p10, p25, p50, p75, p90 = np.percentile(cr_arr, [10, 25, 50, 75, 90])
        lo_w, hi_w = np.percentile(cr_arr, [1, 99])
        wins_mean = float(np.mean(np.clip(cr_arr, lo_w, hi_w)))
        raw_mean = float(np.mean(cr_arr))
    else:
        p10 = p25 = p50 = p75 = p90 = wins_mean = raw_mean = 0.0

    conn.close()

    overall_verdict = "PASS" if (gate1_pass and gate2_pass and gate3_pass and gate4_pass) else "FAIL"

    now_jst = datetime.now(JST)
    hypothesis_id = f"CSR539_ADVERSE_HEALTH_{now_jst.strftime('%Y%m%d_%H%M%S')}"
    stdout_sha256 = hashlib.sha256(
        f"{hypothesis_id}_{overall_verdict}_{valid_n}_{pearson_r:.4f}_{pnl_diff_sweet_vs_toxic:.2f}".encode("utf-8")
    ).hexdigest()[:8]

    report: Dict[str, Any] = {
        "schema_version": "1.0",
        "csr": "CSR-539",
        "hypothesis_id": hypothesis_id,
        "updated_at_jst": now_jst.isoformat(),
        "governance_lock": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "gates": {
            "gate1_valid_sample_rate": {
                "total_n": total_n,
                "valid_n": valid_n,
                "default30_excluded_count": default30_n,
                "missing_excluded_count": missing_n,
                "valid_rate": round(valid_rate, 4),
                "threshold_min_valid_n": 1000,
                "threshold_min_valid_rate": 0.50,
                "status": "PASS" if gate1_pass else "FAIL",
            },
            "gate2_negative_correlation": {
                "pearson_r": round(pearson_r, 4),
                "pearson_p_two_sided": pearson_p,
                "spearman_rho": round(spearman_rho, 4),
                "spearman_p_two_sided": spearman_p,
                "threshold_max_r": -0.10,
                "threshold_max_rho": -0.10,
                "threshold_max_p": 0.01,
                "status": "PASS" if gate2_pass else "FAIL",
            },
            "gate3_quintile_monotonicity": {
                "quintiles": quintiles,
                "pnl_0_20_bp": pnl_0_20,
                "pnl_60_80_bp": pnl_60_80,
                "difference_bp": pnl_diff_sweet_vs_toxic,
                "status": "PASS" if gate3_pass else "FAIL",
            },
            "gate4_temporal_oos_reproducibility": {
                "train_70pct": {
                    "n": len(train_scores),
                    "pearson_r": round(r_tr, 4),
                    "spearman_rho": round(rho_tr, 4),
                    "pnl_0_20_bp": round(float(pnl_tr_0_20), 4),
                    "pnl_60_80_bp": round(float(pnl_tr_60_80), 4),
                },
                "test_30pct_oos": {
                    "n": len(test_scores),
                    "pearson_r": round(r_te, 4),
                    "spearman_rho": round(rho_te, 4),
                    "pnl_0_20_bp": round(float(pnl_te_0_20), 4),
                    "pnl_60_80_bp": round(float(pnl_te_60_80), 4),
                },
                "status": "PASS" if gate4_pass else "FAIL",
            },
        },
        "robust_capture_rate": {
            "valid_cr_count": valid_cr_n,
            "denominator_near_zero_count": near_zero_div_n,
            "raw_mean_pct": round(raw_mean, 2),
            "winsorized_mean_pct": round(wins_mean, 2),
            "median_capture_p50": round(float(p50), 2),
            "p10": round(float(p10), 2),
            "p25": round(float(p25), 2),
            "p50": round(float(p50), 2),
            "p75": round(float(p75), 2),
            "p90": round(float(p90), 2),
        },
        "verdict": overall_verdict,
        "council_wiring_recommendation": (
            "RISK_VETO_SIZE_EXIT_READY_PENDING_HUMAN_APPROVAL (Direction prediction uncertified)"
            if overall_verdict == "PASS" else "BLOCKED"
        ),
        "stdout_sha256": stdout_sha256,
    }

    p_report.parent.mkdir(parents=True, exist_ok=True)
    tmp_report = p_report.parent / f".{p_report.name}.tmp"
    with tmp_report.open("w", encoding="utf-8") as f:
        json.dump(report, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_report, p_report)

    # Append to experiment_ledger.jsonl (mode="a")
    p_ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger_entry = {
        "ts_jst": now_jst.isoformat(),
        "hypothesis_id": hypothesis_id,
        "family": "CSR539_ADVERSE_HEALTH_AUDIT",
        "features": ["adverse_score", "capture_rate_pct"],
        "features_used_n": 2,
        "n_oos": len(test_scores),
        "p_value": pearson_p,
        "net_delta_bp": pnl_diff_sweet_vs_toxic,
        "verdict": overall_verdict,
        "condition": {"feature": "adverse_score", "op": ">=", "threshold": 60.0},
        "conditions": [
            {"feature": "adverse_score", "op": ">=", "threshold": 60.0}
        ],
        "note": f"CSR-539 Statistical Integrity Audit (ValidN={valid_n}, Pearson r={pearson_r:.4f})",
        "stdout_sha256": stdout_sha256,
    }
    with p_ledger.open("a", encoding="utf-8") as f:
        f.write(json.dumps(ledger_entry, ensure_ascii=False) + "\n")

    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="CSR-539 Adverse Statistical Health Audit")
    parser.add_argument("--parquet-path", type=str, default=None)
    parser.add_argument("--report-path", type=str, default=None)
    parser.add_argument("--ledger-path", type=str, default=None)
    args = parser.parse_args()

    assert (
        WIRE == "NO"
        and ENFORCE == 0
        and LIVE == "OFF"
        and AUTO_APPLY_LIVE is False
    ), "GOVERNANCE_VIOLATION"

    print(f"[GOVERNANCE] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}")

    rep = run_csr539_health_audit(
        parquet_path=args.parquet_path,
        report_path=args.report_path,
        ledger_path=args.ledger_path,
    )

    g1 = rep["gates"]["gate1_valid_sample_rate"]
    g2 = rep["gates"]["gate2_negative_correlation"]
    g3 = rep["gates"]["gate3_quintile_monotonicity"]
    g4 = rep["gates"]["gate4_temporal_oos_reproducibility"]
    cr = rep["robust_capture_rate"]

    print(f"[CSR539_GATE_1] Total={g1['total_n']} Valid={g1['valid_n']} ({g1['valid_rate']:.2%}) Default30Excluded={g1['default30_excluded_count']} MissingExcluded={g1['missing_excluded_count']} Status={g1['status']}")
    print(f"[CSR539_GATE_2] Pearson_r={g2['pearson_r']:.4f} (p={g2['pearson_p_two_sided']:.4e}) Spearman_rho={g2['spearman_rho']:.4f} (p={g2['spearman_p_two_sided']:.4e}) Status={g2['status']}")
    print(f"[CSR539_GATE_3] PnL_0_20={g3['pnl_0_20_bp']:.2f}bp PnL_60_80={g3['pnl_60_80_bp']:.2f}bp Diff={g3['difference_bp']:+.2f}bp Status={g3['status']}")
    print(f"[CSR539_GATE_4] Train_r={g4['train_70pct']['pearson_r']:.4f} Test_r={g4['test_30pct_oos']['pearson_r']:.4f} Status={g4['status']}")
    print(f"[CSR539_CAPTURE_RATE] NearZeroDivCount={cr['denominator_near_zero_count']} ValidCRCount={cr['valid_cr_count']} RawMean={cr['raw_mean_pct']:.2f}% WinsorizedMean={cr['winsorized_mean_pct']:.2f}% p50={cr['median_capture_p50']:.2f}%")
    print(f"[CSR539_RESULT] Hypothesis={rep['hypothesis_id']} Verdict={rep['verdict']} SHA256={rep['stdout_sha256']}")


if __name__ == "__main__":
    main()
