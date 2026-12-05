#!/usr/bin/env python3
"""CSR-583 — Research Librarian Governance v2.

No new agents. Complete OOS teacher table joining Inventory/Council/Micro/Execution
on execution_id. WIRE=NO · ENFORCE=0 · AUTO_APPLY=OFF · LIVE=OFF.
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
        "csr": 583,
        "ts_jst": datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S%z"),
        "title": "Research Librarian Governance v2",
        "global": {
            "WIRE": "NO",
            "ENFORCE": 0,
            "AUTO_APPLY": "OFF",
            "LIVE": "OFF",
            "Economic_PASS": "NO",
            "new_agents": "NOT_REQUIRED",
        },
        "primary_deliverable": {
            "teacher_table": (
                "Inventory + Council + Micro + Execution joined on execution_id "
                "→ OOS explain which state should have stopped/unwound/vetoed"
            ),
            "lake": ["orderbook_micro", "fusion_log", "execution_log"],
            "required_keys": ["run_id", "execution_id", "candidate_id"],
            "fusion_teacher_fields": ["candidate", "decision", "realized_pnl"],
            "forbid_fusion": ["final_action_alone"],
        },
        "not_useful_policy": {
            "forbid": [
                "hyperparameter_tuning",
                "threshold_tuning",
                "new_version",
                "automatic_search",
            ],
            "allow": [
                "root_cause",
                "ablation",
                "metric_audit",
                "feature_audit",
                "label_redesign",
                "attribution",
            ],
        },
        "p0_factor_ic": {
            "primary": "spread × inventory_proxy vs spread-only",
            "next_candidates": [
                "hold_ladder",
                "inventory_age",
                "inventory_side",
                "Council_state",
            ],
            "eval": ["OOS_IC", "rank_IC", "loss_separation", "EER_explainability"],
            "lane": "FactorICResearch",
            "usable_target": "USEFUL",
        },
        "p0_inventory": {
            "forbid": "fixed_horizon_exit_as_teacher",
            "cf_horizons_sec": [10, 20, 30, 45, 60, 90],
            "objective": "P(EARLY_UNWIND_BETTER | state) — state classification, not seconds",
        },
        "p0_fakebo": {
            "primary_sample": "veto_effective=true AND decision IN (BUY, SELL)",
            "economic_label": "veto_value_bp",
            "forbid": "count_REDUNDANT_veto_as_economic_benefit",
        },
        "p1_trend_state": {
            "forbid": "treat_strength_1_00_as_probability",
            "store": [
                "raw_trend_move",
                "prev_direction",
                "current_direction",
                "time_since_flip",
            ],
            "labels": ["CONTINUE", "WEAKEN", "FLIP", "REACCELERATE"],
        },
        "lanes": {
            "PegResearch": {
                "STATUS": "NOT_USEFUL",
                "optimization": "CLOSED",
                "allow": [
                    "Maker Entry ablation",
                    "Aging CF",
                    "metric audit",
                    "opportunity attribution",
                ],
                "forbid": ["PEG_v4", "threshold_tuning", "promotion"],
            },
            "TrendFollowResearch": {
                "STATUS": "NOT_USEFUL",
                "forbid": ["yen400_tuning", "horizon_30s_tuning"],
                "allow": [
                    "label_redesign",
                    "tip_pattern_interaction",
                    "confidence_calibration",
                    "direction_flip_attribution",
                ],
            },
            "FactorICResearch": {"STATUS": "USEFUL", "priority": "P0"},
            "FusionParquet": {"STATUS": "USEFUL", "role": "teacher_spine"},
            "AdverseAdvance": {
                "SHADOW_OFF": True,
                "NULL": True,
                "valid": False,
                "forbid": ["NULL_to_0", "economic_eval_before_health_gate"],
            },
        },
        "extends": [579, 580, 582],
        "ops_doc": "docs/ops/research_librarian_governance_v2_csr583.md",
        "sql_schema": "antigravity/quant_pipeline/sql/csr583_librarian_teacher_spine.sql",
        "core": (
            "Librarian v2: no new agents; finish OOS teacher on execution_id. "
            "NOT_USEFUL lanes = attribution/ablation only. FactorIC inventory×spread is P0."
        ),
        "bizchat_feedback": (
            "新Agent不要。Inventory/Council/Micro/Executionをexecution_idで集約し、"
            "どのstateなら止めるべきだったかをOOS説明できる教師テーブルを完成させる。"
            "WIRE=NO · AUTO_APPLY=OFF · PEG/TFはNOT_USEFUL政策。"
        ),
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    payload = build()
    path = OUT / "2026-10-05_csr583_research_librarian_governance_v2_lock.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    (ROOT / "data" / "RESEARCH_LIBRARIAN_GOVERNANCE_V2.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    )
    # snapshot advise overlay for Peg/TF NOT_USEFUL lanes (does not flip LIVE)
    advise = {
        "csr": 583,
        "ts_jst": payload["ts_jst"],
        "lane_policy": payload["lanes"],
        "not_useful_policy": payload["not_useful_policy"],
        "next_focus": [
            "FactorIC spread×inventory_proxy vs spread-only",
            "Inventory CF 10/20/30/45/60/90 state classification",
            "FakeBO veto_value_bp on veto_effective decisions",
            "Teacher spine join on execution_id",
        ],
        "do_not": ["spawn_new_agent", "PEG_v4", "TF_yen400_or_30s_tune", "AUTO_APPLY"],
    }
    (ROOT / "data" / "research_librarian" / "governance_v2_advise.json").parent.mkdir(
        parents=True, exist_ok=True
    )
    (ROOT / "data" / "research_librarian" / "governance_v2_advise.json").write_text(
        json.dumps(advise, ensure_ascii=False, indent=2) + "\n"
    )
    print(f"wrote {path}")
    print(
        json.dumps(
            {
                "csr": 583,
                "new_agents": "NOT_REQUIRED",
                "P0": ["FactorIC", "Inventory_CF_state", "FakeBO_veto_value"],
                "NOT_USEFUL": ["PegResearch", "TrendFollowResearch"],
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
