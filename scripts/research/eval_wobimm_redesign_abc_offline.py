#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Plan3 — offline redesign candidates A/B/C on LIVE trades_telemetry (N=282).

Not a post-hoc filter bolted onto PASS_EV; each variant is an entry/exit policy
evaluated with Plan1 slip-aware counterfactuals. WIRE=NO / AUTO_APPLY_LIVE=False.
Does not modify Go strategy, LIVE, Unified DRYRUN, or experiment_ledger.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

ROOT_FOR_IMPORT = Path(__file__).resolve().parents[2]
if str(ROOT_FOR_IMPORT) not in sys.path:
    sys.path.insert(0, str(ROOT_FOR_IMPORT))

from scripts.research.live_ev_research_agent import (
    APPLY_EXIT_SLIP_DEFAULT,
    EXIT_SLIP_BP,
    SLIP_MODEL_VERSION,
    calc_exit_counterfactual,
    load_merged_dataset,
)

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

JST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TELEM = Path(
    "/home/azureuser/gapcore-platform/logs/wobimm4x2-prot/trades_telemetry.jsonl"
)
DEFAULT_FL = ROOT / "data" / "feature_lake"
DEFAULT_OUT = (
    ROOT / "data" / "mm_research" / "wobimm_redesign_abc" / "latest_abc_offline.json"
)

# Physical priors from LIVE 282
SPREAD_COST_PROXY_BP = 1.67 / 2.0 + 1.50  # half-spread + cross slip ≈ 2.335
TP_MED_MFE_BP = 0.6
HARD_LOSS_EC_BP = -3.5  # slip applied separately via apply_exit_slip


def signed_mom(row: pd.Series) -> float:
    return float(row.get("signed_mid_mom_1s") or 0.0)


def metrics(pnls: List[float], entered: int, universe: int) -> Dict[str, Any]:
    arr = np.array(pnls, dtype=float) if pnls else np.array([], dtype=float)
    n = int(len(arr))
    if n == 0:
        return {
            "n": 0,
            "universe_n": universe,
            "entered_n": entered,
            "participation_rate": round(entered / universe, 4) if universe else 0.0,
            "sum_bp": 0.0,
            "mean_bp": 0.0,
            "pf": 0.0,
            "win_rate": 0.0,
            "mfe_le0_proxy_rate": None,
        }
    wins = float(arr[arr > 0].sum())
    losses = float(-arr[arr < 0].sum())
    pf = wins / losses if losses > 0 else (999.0 if wins > 0 else 0.0)
    return {
        "n": n,
        "universe_n": universe,
        "entered_n": entered,
        "participation_rate": round(entered / universe, 4) if universe else 0.0,
        "sum_bp": round(float(arr.sum()), 4),
        "mean_bp": round(float(arr.mean()), 4),
        "pf": round(pf, 4),
        "win_rate": round(float((arr > 0).mean()), 4),
    }


def apply_exit(
    row: pd.Series,
    mode: str,
    apply_exit_slip: bool,
) -> float:
    """Policy-specific exit rewrite on historical path."""
    if mode == "A":
        # TP toward med MFE; hard loss slip-aware via early_cut proxy
        return calc_exit_counterfactual(
            row,
            "combo",
            ec_bp=HARD_LOSS_EC_BP,
            tr_trigger=TP_MED_MFE_BP,
            tr_offset=0.2,
            apply_exit_slip=apply_exit_slip,
        )
    if mode == "B":
        # Short inventory: IH-like early withdraw + soft trail; max hold proxy via ih
        hold = float(row.get("hold_sec") or 0.0)
        base = calc_exit_counterfactual(
            row,
            "combo",
            ec_bp=-2.0,
            ih_hold=6.0,
            ih_dd=1.0,
            ih_virt=-1.2,
            tr_trigger=0.8,
            tr_offset=0.3,
            apply_exit_slip=apply_exit_slip,
        )
        if hold > 8.0 and base > float(row["realized_bp"]):
            # Cap long holds toward soft exit (inventory withdraw)
            return min(base, max(float(row["realized_bp"]), -1.0))
        return base
    if mode == "C":
        # Arm trail only after favorable confirmation (signed mom already gated at entry)
        return calc_exit_counterfactual(
            row,
            "asym_trail",
            tr_trigger=1.0,
            tr_offset=0.4,
            apply_exit_slip=apply_exit_slip,
        )
    return float(row["realized_bp"])


def entry_gate_A(row: pd.Series) -> bool:
    """Edge ≥ cost (strict): favorable mom must clear half-spread + 1bp friction."""
    sm = signed_mom(row)
    spread = float(row.get("spread_bp") or 0.0)
    touch_opp = float(row.get("touch_opp_size") or 0.0)
    if sm < 0.0:
        return False
    if touch_opp > 0.25:
        return False
    if sm < (spread / 2.0 + 1.0):
        return False
    return True


def entry_gate_A_relaxed(row: pd.Series) -> bool:
    """Edge ≥ cost (relaxed): MOM_ALIGNED + tight spread + thin opp touch."""
    sm = signed_mom(row)
    spread = float(row.get("spread_bp") or 0.0)
    touch_opp = float(row.get("touch_opp_size") or 0.0)
    if sm < -0.2:
        return False
    if spread > 1.7:
        return False
    if touch_opp > 0.2:
        return False
    # Still require non-negative expected edge vs half-spread (no +1 cushion)
    if sm < spread / 2.0:
        return False
    return True


def entry_gate_B(row: pd.Series) -> bool:
    """Thin inventory entry: allow more, but still skip extreme adverse mom."""
    return signed_mom(row) >= -0.5


def entry_gate_C(row: pd.Series) -> bool:
    """Asymmetric peg/wait: only enter when signed_1s already ≥ 0 (no adverse)."""
    touch_l1 = float(row.get("touch_l1_size") or 0.0)
    return signed_mom(row) >= 0.0 and touch_l1 >= 0.01


def evaluate_variant(
    df: pd.DataFrame,
    name: str,
    gate: Callable[[pd.Series], bool],
    exit_mode: str,
    apply_exit_slip: bool,
) -> Dict[str, Any]:
    pnls: List[float] = []
    mfe_le0 = 0
    entered = 0
    holds: List[float] = []
    for _, row in df.iterrows():
        if not gate(row):
            continue
        entered += 1
        pnl = apply_exit(row, exit_mode, apply_exit_slip=apply_exit_slip)
        pnls.append(pnl)
        if float(row.get("mfe_bp") or 0.0) <= 0.0:
            mfe_le0 += 1
        holds.append(float(row.get("hold_sec") or 0.0))
    out = metrics(pnls, entered, len(df))
    out["variant"] = name
    out["exit_mode"] = exit_mode
    out["mfe_le0_rate_among_entered"] = (
        round(mfe_le0 / entered, 4) if entered else None
    )
    out["hold_p50_sec"] = (
        round(float(np.median(holds)), 4) if holds else None
    )
    out["hold_p90_sec"] = (
        round(float(np.percentile(holds, 90)), 4) if holds else None
    )
    out["apply_exit_slip"] = bool(apply_exit_slip)
    # Baseline sum among same entered set (realized, no CF)
    if entered:
        realized_sum = 0.0
        for _, row in df.iterrows():
            if gate(row):
                realized_sum += float(row["realized_bp"])
        out["entered_realized_sum_bp"] = round(realized_sum, 4)
        out["cf_minus_realized_bp"] = round(out["sum_bp"] - realized_sum, 4)
    else:
        out["entered_realized_sum_bp"] = 0.0
        out["cf_minus_realized_bp"] = 0.0
    return out


def baseline_all(df: pd.DataFrame) -> Dict[str, Any]:
    arr = df["realized_bp"].astype(float).to_numpy()
    mfe = df["mfe_bp"].astype(float).to_numpy()
    wins = float(arr[arr > 0].sum())
    losses = float(-arr[arr < 0].sum())
    pf = wins / losses if losses > 0 else 0.0
    return {
        "variant": "BASELINE_LIVE",
        "n": int(len(arr)),
        "sum_bp": round(float(arr.sum()), 4),
        "mean_bp": round(float(arr.mean()), 4),
        "pf": round(pf, 4),
        "win_rate": round(float((arr > 0).mean()), 4),
        "mfe_le0_rate": round(float((mfe <= 0).mean()), 4),
        "participation_rate": 1.0,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Plan3 offline A/B/C redesign eval")
    parser.add_argument("--telem-path", default=str(DEFAULT_TELEM))
    parser.add_argument("--fl-dir", default=str(DEFAULT_FL))
    parser.add_argument("--out-path", default=str(DEFAULT_OUT))
    parser.add_argument(
        "--no-exit-slip",
        action="store_true",
        help="Disable Plan1 slip (legacy compare)",
    )
    args = parser.parse_args()
    apply_slip = not args.no_exit_slip

    df = load_merged_dataset(Path(args.telem_path), Path(args.fl_dir))
    if df.empty:
        print("NO_DATA")
        return 1

    base = baseline_all(df)
    variants = [
        evaluate_variant(df, "A_EDGE_GE_COST_STRICT", entry_gate_A, "A", apply_slip),
        evaluate_variant(
            df, "A_EDGE_GE_COST_RELAXED", entry_gate_A_relaxed, "A", apply_slip
        ),
        evaluate_variant(df, "B_INVENTORY_WITHDRAW", entry_gate_B, "B", apply_slip),
        evaluate_variant(df, "C_ASYM_PEG_WAIT", entry_gate_C, "C", apply_slip),
    ]

    # Also describe signed_1s≥0 subset (Plan3-C descriptive)
    pos = df[df["signed_mid_mom_1s"].astype(float) >= 0.0]
    subset_c = {
        "n": int(len(pos)),
        "sum_realized_bp": round(float(pos["realized_bp"].sum()), 4) if len(pos) else 0.0,
        "mean_realized_bp": round(float(pos["realized_bp"].mean()), 4) if len(pos) else 0.0,
        "mfe_le0_rate": round(float((pos["mfe_bp"] <= 0).mean()), 4) if len(pos) else None,
        "share_of_universe": round(len(pos) / len(df), 4),
    }

    # Rank trading variants with entries; abstention (n=0) reported separately
    traded = [v for v in variants if v["entered_n"] > 0]
    ranked = sorted(traded, key=lambda v: v["sum_bp"], reverse=True)
    abstain = [v for v in variants if v["entered_n"] == 0]
    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "agent": "WobimmRedesignABCOffline",
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "slip_model": {
            "version": SLIP_MODEL_VERSION,
            "apply_exit_slip": apply_slip,
            "exit_slip_bp": dict(EXIT_SLIP_BP),
        },
        "priors": {
            "spread_cost_proxy_bp": SPREAD_COST_PROXY_BP,
            "tp_med_mfe_bp": TP_MED_MFE_BP,
            "hard_loss_ec_bp": HARD_LOSS_EC_BP,
        },
        "universe_n": int(len(df)),
        "baseline_live": base,
        "variants": variants,
        "best_variant_among_traded": ranked[0]["variant"] if ranked else None,
        "abstention_variants": [v["variant"] for v in abstain],
        "loss_reduction_vs_baseline_bp": {
            v["variant"]: round(v["sum_bp"] - base["sum_bp"], 4) for v in variants
        },
        "signed_mom_ge0_subset": subset_c,
        "notes": (
            "Offline CF on historical paths; PASS gate not claimed. "
            "Primary screen = CF sum_bp / loss reduction vs LIVE baseline before any Go port. "
            "A_STRICT n=0 means edge≥cost never clears on this sample (structural sit-out)."
        ),
    }

    out = Path(args.out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")

    print("=" * 80)
    print(" [PLAN3] Offline redesign A/B/C on LIVE telemetry")
    print("=" * 80)
    print(f" • universe_n={len(df)} baseline_sum={base['sum_bp']}bp mfe<=0={base['mfe_le0_rate']}")
    print(f" • slip apply={apply_slip} model={SLIP_MODEL_VERSION}")
    for v in variants:
        print(
            f" • {v['variant']}: enter={v['entered_n']} ({v['participation_rate']:.1%}) "
            f"sum_cf={v['sum_bp']} realized_entered={v['entered_realized_sum_bp']} "
            f"mfe<=0={v['mfe_le0_rate_among_entered']} pf={v['pf']}"
        )
    print(f" • best_among_traded: {report['best_variant_among_traded']}")
    print(f" • abstention: {report['abstention_variants']}")
    print(f" • signed_1s>=0 subset: n={subset_c['n']} sum={subset_c['sum_realized_bp']}")
    print(f" • report: {out}")
    print("=" * 80)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
