#!/usr/bin/env python3
"""CSR-582 — PEG_v3 Terminal Research Directive.

Promotion REJECT · Optimization CLOSED · PEG_v4 PROHIBITED.
Terminal binary after Maker Entry ablation + Aging CF + Metric audit
+ Opportunity attribution: KEEP_COMPONENT | ARCHIVE_PEG.

Extends CSR-575 / CSR-578. WIRE=NO · ENFORCE=0 · AUTO_APPLY=OFF.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "mm_research" / "daily"
JST = timezone(timedelta(hours=9))


def build() -> dict:
    return {
        "csr": 582,
        "ts_jst": datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S%z"),
        "title": "PEG_v3 Terminal Research Directive",
        "extends": [575, 578],
        "status": {
            "Promotion": "REJECT",
            "Optimization": "CLOSED",
            "PEG_v4": "PROHIBITED",
            "WIRE": "NO",
            "ENFORCE": 0,
            "AUTO_APPLY": "OFF",
            "Economic_PASS": "NO",
            "CAPTURE_VALID": False,
        },
        "context_snapshot": {
            "note": "PEG_v3 package vs Baseline gap at ~18:00 JST",
            "baseline_gap_bp_reported": -303.63,
            "salvage_hypothesis": "Maker Entry component only; not PEG_v3 package",
        },
        "lake": {
            "streams": ["orderbook_micro", "fusion_log", "execution_log"],
            "teacher": "FusionDecisionLog.realized_pnl post-hoc join",
            "add_keys": [
                "run_id",
                "candidate_id",
                "execution_id",
                "exit_reason",
                "failure_class",
            ],
        },
        "p0": {
            "run_integrity": {
                "run_boundary": "2026-10-05T15:49 JST restart → new run_id",
                "required_fields": ["run_id", "candidate_id", "execution_id"],
                "forbid": "mix run-local counters with rolling24h metrics",
            },
            "baseline_attribution": {
                "baseline_fields": [
                    "timestamp",
                    "side",
                    "baseline_entry",
                    "baseline_exit",
                    "baseline_realized_bp",
                ],
                "peg_fields": [
                    "eligible",
                    "filter_reason",
                    "order_posted",
                    "fill",
                    "fill_latency",
                    "entry_price",
                    "exit_price",
                    "exit_reason",
                    "realized_bp",
                ],
                "failure_class": [
                    "FILTERED",
                    "NO_POST",
                    "NO_FILL",
                    "BAD_ENTRY",
                    "AGING_EXIT",
                    "OTHER_EXIT",
                ],
            },
            "failure_type": {
                "OPPORTUNITY_LOSS": "Baseline profitable · PEG no trade",
                "REALIZED_LOSS": "PEG trades · PEG realized_bp < 0",
                "forbid": "mix OPPORTUNITY_LOSS and REALIZED_LOSS in one metric",
            },
            "aging_cf": {
                "for": "AgingExit all rows",
                "fields": [
                    "actual_exit_bp",
                    "cf_plus_1s",
                    "cf_plus_3s",
                    "cf_plus_5s",
                    "cf_plus_10s",
                    "cf_plus_30s",
                    "baseline_exit_cf",
                ],
                "metric": "aging_incremental_bp = actual_exit_bp - baseline_exit_cf",
                "forbid": "evaluate_by_count",
            },
            "metric_audit": {
                "CAPTURE_VALID": False,
                "capture_store": [
                    "formula_version",
                    "numerator",
                    "denominator",
                    "raw_value",
                    "sample_n",
                ],
                "AE_3s": ["reported", "recomputed", "difference"],
                "ToxicAvoidance": [
                    "formula_version",
                    "raw_components",
                    "sample_n",
                ],
            },
        },
        "p1": {
            "maker_entry_ablation": {
                "CTRL": "Baseline Entry + Baseline Exit",
                "ARM": "Maker Entry + Baseline Exit",
                "compare": [
                    "eligible_n",
                    "posted_n",
                    "fill_n",
                    "fill_rate",
                    "entry_advantage_bp",
                    "AE_1s",
                    "AE_3s",
                    "MAE",
                    "MFE",
                    "realized_bp",
                    "opportunity_cost",
                ],
                "note": "Exclude exit-system effects; measure Maker Entry alone",
            }
        },
        "na_tracks": {
            "BE3": {"exits": 0, "status": "N/A", "forbid": "parameter_search"},
            "FakeLiqPEG": {
                "skip": 0,
                "status": "N/A",
                "note": "Distinct from Council FakeBO",
                "forbid": "threshold_change",
            },
        },
        "terminal_decision": {
            "after": [
                "Maker Entry ablation",
                "Aging CF",
                "Metric audit",
                "Opportunity attribution",
            ],
            "binary": ["KEEP_COMPONENT", "ARCHIVE_PEG"],
            "forbid_after": "return_to_parameter_search",
        },
        "forbid": [
            "PEG_v4",
            "threshold_search",
            "parameter_tuning",
            "promotion",
            "PASS_from_AE_or_Capture",
            "cross_run_sum",
            "mix_run_local_and_rolling24h",
            "mix_opportunity_and_realized_loss",
        ],
        "ops_doc": "docs/ops/peg_v3_terminal_research_directive_csr582.md",
        "sql_schema": "antigravity/quant_pipeline/sql/csr582_peg_v3_terminal_teacher.sql",
        "core": (
            "Close PEG_v3 optimization. Attribute via run_id/candidate_id/"
            "failure_class on existing Parquet lake. Salvage only Maker Entry "
            "if ablation proves value; else ARCHIVE_PEG. No PEG_v4."
        ),
        "bizchat_feedback": (
            "PEG_v3パッケージは終了フェーズ。Baseline比-303.63bp時点で新閾値探索は不合理。"
            "Maker EntryとAgingGuardを切り離して測り、KEEP_COMPONENTかARCHIVE_PEGの二択。"
            "Lakeへrun_id/candidate_id/exit_reason/failure_classを追加。WIRE=NO。"
        ),
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    payload = build()
    path = OUT / "2026-10-05_csr582_peg_v3_terminal_research_directive_lock.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    # also stable pointer
    (ROOT / "data" / "PEG_V3_TERMINAL_DIRECTIVE.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    )
    print(f"wrote {path}")
    print(json.dumps({"csr": 582, "status": payload["status"], "binary": payload["terminal_decision"]["binary"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
