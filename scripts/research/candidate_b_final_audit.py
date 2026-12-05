#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Final GO/NO-GO audit for Candidate B (F1∧F3∧F4) × FlowDecay under Hybrid exec.

READ-ONLY. Same 153.5h / 60-40 split and hybrid contract as hybrid_taker_maker_bt.py.
Writes: data/research/signal_interaction/candidate_b_final_audit.{md,json}
"""
from __future__ import annotations


# --- AGY governance lock (Gate a) ---
WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False, "GOVERNANCE_VIOLATION"

import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.research.factor_decomposition_bt import (  # noqa: E402
    TRAIN_FRAC,
    compute_factors,
    default_thresholds,
)
from scripts.research.hybrid_taker_maker_bt import (  # noqa: E402
    FLOW_HOLD_TH,
    edges_b,
    load_bars,
    ret_ns,
    simulate_hybrid,
)
from scripts.research.tape_feature_lab.pfill import (  # noqa: E402
    VEL_LOOKBACK_S,
    opp_velocity_series,
)
import scripts.research.hybrid_taker_maker_bt as hy  # noqa: E402

OUT_DIR = ROOT / "data" / "research" / "signal_interaction"
OUT_MD = OUT_DIR / "candidate_b_final_audit.md"
OUT_JSON = OUT_DIR / "candidate_b_final_audit.json"

CTAKER = (1.0, 1.25, 1.5)
EXIT_WAIT = 60.0
REPEG = "bbo"
N_FOLDS = 5

# Native grids around baseline
VR_GRID = [1.6, 1.8, 2.0, 2.2, 2.4]
# F4 band: HI = 1-band, LO = band; band ∈ {0.02..0.10} → HI 0.98..0.90
F4_BAND_GRID = [0.02, 0.04, 0.05, 0.08, 0.10]
# F3 multipliers around train quantile baseline
F3_MULT_GRID = [0.70, 0.85, 1.00, 1.15, 1.30]
# FlowDecay aligned threshold
FLOW_DECAY_GRID = [0.00, 0.03, 0.05, 0.08, 0.12]

EMERGENCY_GRID = [None, -4.0, -6.0, -8.0, -10.0, -15.0]
WAIT_GRID = [20.0, 40.0, 60.0, 90.0]
CATASTROPHE_BP = -90.0


def summarize_keys(s: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "N": s["N"],
        "WR%": s["WR%"],
        "MakerExit%": s["Maker_Exit_Fill_Rate%"],
        "AvgWait_s": s["Avg_Exit_Wait_s"],
        "AvgCost_bp": s["Realized_Avg_Cost_bp"],
        "Net_PF": s["Net_PF"],
        "sum_bp": s["Net_sum_bp"],
        "MaxDD_bp": s["MaxDD_bp"],
        "Emerg%": s["Emergency_Trigger_Rate%"],
        "Fallback%": s["Fallback_Taker_Rate%"],
    }


def dual_plateau(
    cells: List[Dict[str, Any]],
    x_key: str,
    y_key: str,
    x_vals: Sequence[float],
    y_vals: Sequence[float],
    *,
    min_side: int = 3,
) -> Dict[str, Any]:
    """PASS iff 3×3 block: Train PF>1.10 AND OOS PF@1.25>1.20 AND OOS PF@1.50>1.05 AND OOS N>=30."""
    lookup = {(c[x_key], c[y_key]): c for c in cells}
    best = None
    for xi, xv in enumerate(x_vals):
        for yi, yv in enumerate(y_vals):
            if xi + min_side > len(x_vals) or yi + min_side > len(y_vals):
                continue
            block = []
            ok = True
            for a in range(min_side):
                for b in range(min_side):
                    c = lookup.get((x_vals[xi + a], y_vals[yi + b]))
                    if c is None:
                        ok = False
                        break
                    if (
                        c["Train_PF@1.25"] <= 1.10
                        or c["OOS_PF@1.25"] <= 1.20
                        or c["OOS_PF@1.50"] <= 1.05
                        or c["OOS_N"] < 30
                    ):
                        ok = False
                        break
                    block.append(c)
                if not ok:
                    break
            if ok:
                mean_oos = float(np.mean([c["OOS_PF@1.25"] for c in block]))
                mean_tr = float(np.mean([c["Train_PF@1.25"] for c in block]))
                if best is None or mean_oos > best["mean_oos_pf"]:
                    best = {
                        "x0": xv,
                        "y0": yv,
                        "side": min_side,
                        "mean_oos_pf": round(mean_oos, 4),
                        "mean_train_pf": round(mean_tr, 4),
                        "cells": [
                            {
                                x_key: c[x_key],
                                y_key: c[y_key],
                                "Train_PF@1.25": c["Train_PF@1.25"],
                                "OOS_PF@1.25": c["OOS_PF@1.25"],
                                "OOS_PF@1.50": c["OOS_PF@1.50"],
                                "OOS_N": c["OOS_N"],
                            }
                            for c in block
                        ],
                    }
    return {"PLATEAU": "PASS" if best else "FAIL", "best_block": best}


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    t_all = time.time()
    bar = load_bars()
    fac = compute_factors(bar)
    ts, mid, bb, ba = fac.ts, fac.mid, bar["bb"], bar["ba"]
    buy, sell = bar["buy"], bar["sell"]
    n = len(ts)
    split = int(n * TRAIN_FRAC)
    i_tr0, i_tr1 = 0, split
    i_oos0, i_oos1 = split, n
    span_tr = (ts[i_tr1 - 1] - ts[i_tr0]) / 3600.0
    span_oos = (ts[i_oos1 - 1] - ts[i_oos0]) / 3600.0
    th0 = default_thresholds(fac, i_tr0, i_tr1)
    print(
        f"[B_audit] bars={n} train_h={span_tr:.3f} oos_h={span_oos:.3f} th0={th0}",
        flush=True,
    )

    vel_buy, vel_sell = opp_velocity_series(ts, buy, sell, lookback_s=VEL_LOOKBACK_S)
    ret10s = ret_ns(ts, mid, 10.0)
    flow = fac.F3_FLOW
    e_b0 = edges_b(fac, th0)

    def run(
        edges: np.ndarray,
        *,
        c_taker: float,
        exit_mode: str,
        horizon_s: Optional[float],
        i0: int,
        i1: int,
        exit_wait_s: float = EXIT_WAIT,
        emergency_bp: Optional[float] = None,
        shock_bp: Optional[float] = None,
        flow_hold_th: float = FLOW_HOLD_TH,
        catastrophe_bp: Optional[float] = CATASTROPHE_BP,
    ) -> Dict[str, Any]:
        # FlowDecay threshold via module constant (simulate_hybrid reads FLOW_HOLD_TH)
        old = hy.FLOW_HOLD_TH
        hy.FLOW_HOLD_TH = float(flow_hold_th)
        try:
            # Merge catastrophe into emergency: tighter of the two fires
            # Tighter (less negative) stop fires first: max(-10, -90) = -10
            if emergency_bp is None and catastrophe_bp is None:
                em = None
            elif emergency_bp is None:
                em = float(catastrophe_bp)  # type: ignore[arg-type]
            elif catastrophe_bp is None:
                em = float(emergency_bp)
            else:
                em = max(float(emergency_bp), float(catastrophe_bp))
            s = simulate_hybrid(
                ts=ts,
                mid=mid,
                bb=bb,
                ba=ba,
                buy=buy,
                sell=sell,
                vel_buy=vel_buy,
                vel_sell=vel_sell,
                flow=flow,
                ret10s=ret10s,
                edges=edges,
                i0=i0,
                i1=i1,
                c_taker=c_taker,
                horizon_s=horizon_s,
                exit_mode=exit_mode,
                exit_wait_s=exit_wait_s,
                repeg_mode=REPEG,
                emergency_bp=em,
                shock_bp=shock_bp,
            ).summary()
        finally:
            hy.FLOW_HOLD_TH = old
        return summarize_keys(s)

    # ------------------------------------------------------------------
    # Task 1: Train vs OOS + 5-fold WF
    # ------------------------------------------------------------------
    print("[B_audit] Train vs OOS baseline…", flush=True)
    baseline: Dict[str, Any] = {}
    for exit_label, mode, h in (
        ("FlowDecay", "flow_decay", None),
        ("+180s", "horizon", 180.0),
        ("+300s", "horizon", 300.0),
    ):
        baseline[exit_label] = {}
        for c in CTAKER:
            tr = run(
                e_b0, c_taker=c, exit_mode=mode, horizon_s=h, i0=i_tr0, i1=i_tr1
            )
            oos = run(
                e_b0, c_taker=c, exit_mode=mode, horizon_s=h, i0=i_oos0, i1=i_oos1
            )
            baseline[exit_label][str(c)] = {"train": tr, "oos": oos}
            print(
                f"  B×{exit_label} c={c}: Train PF={tr['Net_PF']} N={tr['N']} | "
                f"OOS PF={oos['Net_PF']} N={oos['N']} Maker%={oos['MakerExit%']}",
                flush=True,
            )

    # 5 chronological folds over full span
    print("[B_audit] 5-fold walk-forward…", flush=True)
    fold_edges = np.linspace(0, n, N_FOLDS + 1, dtype=int)
    folds = []
    for f in range(N_FOLDS):
        a, b = int(fold_edges[f]), int(fold_edges[f + 1])
        if b - a < 100:
            continue
        s = run(
            e_b0,
            c_taker=1.25,
            exit_mode="flow_decay",
            horizon_s=None,
            i0=a,
            i1=b,
        )
        span_h = (ts[b - 1] - ts[a]) / 3600.0
        folds.append(
            {
                "fold": f + 1,
                "i0": a,
                "i1": b,
                "span_h": round(span_h, 3),
                **s,
            }
        )
        print(
            f"  Fold{f+1}: h={span_h:.2f} N={s['N']} PF={s['Net_PF']} "
            f"sum={s['sum_bp']} DD={s['MaxDD_bp']}",
            flush=True,
        )

    train_fd_125 = baseline["FlowDecay"]["1.25"]["train"]["Net_PF"]
    folds_pf_gt1 = sum(1 for f in folds if f["Net_PF"] > 1.0)
    wf_gate = (folds_pf_gt1 >= 4) and (train_fd_125 > 1.15)
    print(
        f"[B_audit] WF gate: folds_PF>1 = {folds_pf_gt1}/5, Train PF={train_fd_125} → {wf_gate}",
        flush=True,
    )

    # ------------------------------------------------------------------
    # Why prior B plateau failed
    # ------------------------------------------------------------------
    prior_fail_explain = {
        "axis_swept": "F1_VR × F2_Imb (Imb≤0.95) — NOT native B axes",
        "exit_used": "primary A horizon (often +300s/+600s), not B×FlowDecay",
        "why_fail": (
            "Candidate B entry is F1∧F3∧F4; Imb only enters via soft F2 on F1/F4 legs. "
            "Sweeping hard Imb (0.65–0.95) barely moves B's F3/F4 gates, so the 3×3 "
            "neighborhood never cohered. Also hybrid plateau used A-centric horizon "
            "selection for grid construction path; B FlowDecay was not the plateau axis."
        ),
        "cells_note": "See hybrid_taker_maker_bt plateau_B_1.25=FAIL under VR×Imb grid",
    }

    # ------------------------------------------------------------------
    # Task 2: Native-axis plateaus
    # ------------------------------------------------------------------
    print("[B_audit] Grid1 VR × F4_band…", flush=True)
    grid1 = []
    for vr in VR_GRID:
        for band in F4_BAND_GRID:
            th = dict(th0)
            th["F1_VR"] = vr
            th["F4_HI"] = 1.0 - band
            th["F4_LO"] = band
            edges = edges_b(fac, th)
            tr = run(
                edges,
                c_taker=1.25,
                exit_mode="flow_decay",
                horizon_s=None,
                i0=i_tr0,
                i1=i_tr1,
            )
            o125 = run(
                edges,
                c_taker=1.25,
                exit_mode="flow_decay",
                horizon_s=None,
                i0=i_oos0,
                i1=i_oos1,
            )
            o150 = run(
                edges,
                c_taker=1.5,
                exit_mode="flow_decay",
                horizon_s=None,
                i0=i_oos0,
                i1=i_oos1,
            )
            grid1.append(
                {
                    "VR": vr,
                    "F4_band": band,
                    "F4_HI": th["F4_HI"],
                    "F4_LO": th["F4_LO"],
                    "Train_PF@1.25": tr["Net_PF"],
                    "Train_N": tr["N"],
                    "OOS_PF@1.25": o125["Net_PF"],
                    "OOS_sum@1.25": o125["sum_bp"],
                    "OOS_MaxDD@1.25": o125["MaxDD_bp"],
                    "OOS_N": o125["N"],
                    "OOS_PF@1.50": o150["Net_PF"],
                    "MakerExit%": o125["MakerExit%"],
                }
            )
    plat1 = dual_plateau(grid1, "VR", "F4_band", VR_GRID, F4_BAND_GRID)
    print(f"  Grid1 PLATEAU={plat1['PLATEAU']}", flush=True)

    print("[B_audit] Grid2 VR × F3_mult…", flush=True)
    grid2 = []
    for vr in VR_GRID:
        for mult in F3_MULT_GRID:
            th = dict(th0)
            th["F1_VR"] = vr
            th["F3_FLOW"] = float(th0["F3_FLOW"]) * mult
            edges = edges_b(fac, th)
            tr = run(
                edges,
                c_taker=1.25,
                exit_mode="flow_decay",
                horizon_s=None,
                i0=i_tr0,
                i1=i_tr1,
            )
            o125 = run(
                edges,
                c_taker=1.25,
                exit_mode="flow_decay",
                horizon_s=None,
                i0=i_oos0,
                i1=i_oos1,
            )
            o150 = run(
                edges,
                c_taker=1.5,
                exit_mode="flow_decay",
                horizon_s=None,
                i0=i_oos0,
                i1=i_oos1,
            )
            grid2.append(
                {
                    "VR": vr,
                    "F3_mult": mult,
                    "F3_FLOW": th["F3_FLOW"],
                    "Train_PF@1.25": tr["Net_PF"],
                    "Train_N": tr["N"],
                    "OOS_PF@1.25": o125["Net_PF"],
                    "OOS_sum@1.25": o125["sum_bp"],
                    "OOS_MaxDD@1.25": o125["MaxDD_bp"],
                    "OOS_N": o125["N"],
                    "OOS_PF@1.50": o150["Net_PF"],
                    "MakerExit%": o125["MakerExit%"],
                }
            )
    plat2 = dual_plateau(grid2, "VR", "F3_mult", VR_GRID, F3_MULT_GRID)
    print(f"  Grid2 PLATEAU={plat2['PLATEAU']}", flush=True)

    print("[B_audit] Grid3 FlowDecay threshold…", flush=True)
    # 1D sensitivity + fake 2D with VR×decay for plateau test
    grid3 = []
    for vr in VR_GRID:
        for dec in FLOW_DECAY_GRID:
            th = dict(th0)
            th["F1_VR"] = vr
            edges = edges_b(fac, th)
            tr = run(
                edges,
                c_taker=1.25,
                exit_mode="flow_decay",
                horizon_s=None,
                i0=i_tr0,
                i1=i_tr1,
                flow_hold_th=dec,
            )
            o125 = run(
                edges,
                c_taker=1.25,
                exit_mode="flow_decay",
                horizon_s=None,
                i0=i_oos0,
                i1=i_oos1,
                flow_hold_th=dec,
            )
            o150 = run(
                edges,
                c_taker=1.5,
                exit_mode="flow_decay",
                horizon_s=None,
                i0=i_oos0,
                i1=i_oos1,
                flow_hold_th=dec,
            )
            grid3.append(
                {
                    "VR": vr,
                    "FlowDecay_th": dec,
                    "Train_PF@1.25": tr["Net_PF"],
                    "Train_N": tr["N"],
                    "OOS_PF@1.25": o125["Net_PF"],
                    "OOS_sum@1.25": o125["sum_bp"],
                    "OOS_MaxDD@1.25": o125["MaxDD_bp"],
                    "OOS_N": o125["N"],
                    "OOS_PF@1.50": o150["Net_PF"],
                    "MakerExit%": o125["MakerExit%"],
                }
            )
    plat3 = dual_plateau(grid3, "VR", "FlowDecay_th", VR_GRID, FLOW_DECAY_GRID)
    print(f"  Grid3 PLATEAU={plat3['PLATEAU']}", flush=True)

    # ------------------------------------------------------------------
    # Task 3: Emergency + wait sensitivity on B×FlowDecay
    # ------------------------------------------------------------------
    print("[B_audit] Emergency × wait sensitivity…", flush=True)
    sens = []
    for wait in WAIT_GRID:
        for em in EMERGENCY_GRID:
            # OFF means only catastrophe -90; em=None → catastrophe only
            oos = run(
                e_b0,
                c_taker=1.25,
                exit_mode="flow_decay",
                horizon_s=None,
                i0=i_oos0,
                i1=i_oos1,
                exit_wait_s=wait,
                emergency_bp=em,
                catastrophe_bp=CATASTROPHE_BP,
            )
            # Also pure OFF without catastrophe for comparison when em is None
            sens.append(
                {
                    "wait_s": wait,
                    "emergency_bp": em,
                    "catastrophe_bp": CATASTROPHE_BP,
                    **oos,
                }
            )
            print(
                f"  wait={wait} em={em}: PF={oos['Net_PF']} DD={oos['MaxDD_bp']} "
                f"Maker%={oos['MakerExit%']} Emerg%={oos['Emerg%']}",
                flush=True,
            )

    # Pure OFF (no catastrophe, no emergency)
    oos_pure_off = run(
        e_b0,
        c_taker=1.25,
        exit_mode="flow_decay",
        horizon_s=None,
        i0=i_oos0,
        i1=i_oos1,
        exit_wait_s=60.0,
        emergency_bp=None,
        catastrophe_bp=None,
    )
    sens.append(
        {
            "wait_s": 60.0,
            "emergency_bp": "PURE_OFF",
            "catastrophe_bp": None,
            **oos_pure_off,
        }
    )

    best_sens = max(sens, key=lambda r: (r["Net_PF"], -abs(r["MaxDD_bp"])))
    off60_cat = next(
        r
        for r in sens
        if r["wait_s"] == 60.0
        and r["emergency_bp"] is None
        and r["catastrophe_bp"] == CATASTROPHE_BP
    )

    # ------------------------------------------------------------------
    # GO / NO-GO
    # ------------------------------------------------------------------
    oos_fd = baseline["FlowDecay"]["1.25"]["oos"]
    plateau_any = any(
        p["PLATEAU"] == "PASS" for p in (plat1, plat2, plat3)
    )
    # Single-cell robustness: count OOS-passing cells with Train>1.10
    def count_robust(grid: List[Dict[str, Any]]) -> int:
        return sum(
            1
            for c in grid
            if c["Train_PF@1.25"] > 1.10
            and c["OOS_PF@1.25"] > 1.20
            and c["OOS_PF@1.50"] > 1.05
            and c["OOS_N"] >= 30
        )

    robust = {
        "grid1": count_robust(grid1),
        "grid2": count_robust(grid2),
        "grid3": count_robust(grid3),
    }

    go = bool(
        wf_gate
        and plateau_any
        and oos_fd["Net_PF"] > 1.20
        and oos_fd["N"] >= 30
        and train_fd_125 > 1.15
    )
    # Conditional if WF+baseline pass but plateau fails
    conditional = (not go) and wf_gate and oos_fd["Net_PF"] > 1.20 and oos_fd["N"] >= 30
    verdict = "GO" if go else ("CONDITIONAL" if conditional else "NO-GO")

    report = {
        "dataset": {
            "raw_ticks": bar["raw_n"],
            "bars_1s": n,
            "span_h": round(bar["span_h"], 3),
            "train_span_h": round(span_tr, 3),
            "oos_span_h": round(span_oos, 3),
            "train_frac": TRAIN_FRAC,
            "split_bar": split,
        },
        "baseline_th": th0,
        "execution": {
            "c_taker": list(CTAKER),
            "exit_wait_s": EXIT_WAIT,
            "repeg": REPEG,
            "flow_hold_th_default": FLOW_HOLD_TH,
            "catastrophe_bp_default": CATASTROPHE_BP,
        },
        "prior_plateau_fail_explain": prior_fail_explain,
        "baseline_train_oos": baseline,
        "walk_forward_folds": folds,
        "walk_forward_gate": {
            "folds_PF_gt_1": folds_pf_gt1,
            "folds_total": len(folds),
            "train_FlowDecay_PF@1.25": train_fd_125,
            "PASS": wf_gate,
        },
        "grid1_VR_x_F4": grid1,
        "grid2_VR_x_F3": grid2,
        "grid3_VR_x_FlowDecay": grid3,
        "plateau_grid1": plat1,
        "plateau_grid2": plat2,
        "plateau_grid3": plat3,
        "robust_cell_counts": robust,
        "sensitivity": sens,
        "best_sensitivity": best_sens,
        "off60_plus_catastrophe": off60_cat,
        "pure_off_60": oos_pure_off,
        "verdict": {
            "status": verdict,
            "wf_gate": wf_gate,
            "plateau_any": plateau_any,
            "oos_FlowDecay_PF@1.25": oos_fd["Net_PF"],
            "train_FlowDecay_PF@1.25": train_fd_125,
            "rule": (
                "GO = WF gate (Train PF>1.15 & ≥4/5 folds PF>1) AND ≥1 native 3×3 "
                "dual Train/OOS plateau AND baseline B×FlowDecay OOS PF@1.25>1.20 N≥30"
            ),
        },
        "elapsed_s": round(time.time() - t_all, 1),
        "services_untouched": True,
    }

    # -------- Markdown (JP tables) --------
    lines: List[str] = []
    lines.append("# Candidate B Final Audit (Hybrid × FlowDecay)\n\n")
    lines.append(
        f"- Dataset: **{report['dataset']['span_h']} h** "
        f"(Train {report['dataset']['train_span_h']}h / OOS {report['dataset']['oos_span_h']}h)\n"
    )
    lines.append(
        f"- Exec: Taker entry + Maker exit wait={EXIT_WAIT}s BBO re-peg + fallback; "
        f"catastrophe SL {CATASTROPHE_BP}bp (unless PURE_OFF)\n"
    )
    lines.append(f"- **Verdict: {verdict}** | elapsed {report['elapsed_s']}s\n")

    lines.append("\n## Why prior B 3×3 failed\n\n")
    lines.append(f"- Axis swept: `{prior_fail_explain['axis_swept']}`\n")
    lines.append(f"- Exit used: `{prior_fail_explain['exit_used']}`\n")
    lines.append(f"- Reason: {prior_fail_explain['why_fail']}\n")

    lines.append("\n## Table 1 — Train vs OOS & 5-Fold Walk-Forward\n\n")
    lines.append(
        "| Exit | c | Split | N | WR% | Maker% | AvgCost | Net PF | sum | MaxDD |\n"
    )
    lines.append("|---|---:|---|---:|---:|---:|---:|---:|---:|---:|\n")
    for exit_label in ("FlowDecay", "+180s", "+300s"):
        for c in CTAKER:
            for split_name in ("train", "oos"):
                s = baseline[exit_label][str(c)][split_name]
                lines.append(
                    f"| B×{exit_label} | {c} | {split_name} | {s['N']} | {s['WR%']} | "
                    f"{s['MakerExit%']} | {s['AvgCost_bp']} | {s['Net_PF']} | "
                    f"{s['sum_bp']} | {s['MaxDD_bp']} |\n"
                )

    lines.append("\n### 5-Fold chronological (B×FlowDecay @ c=1.25)\n\n")
    lines.append("| Fold | span_h | N | Net PF | sum_bp | MaxDD |\n")
    lines.append("|---:|---:|---:|---:|---:|---:|\n")
    for f in folds:
        mark = " ✓" if f["Net_PF"] > 1.0 else ""
        lines.append(
            f"| {f['fold']} | {f['span_h']} | {f['N']} | {f['Net_PF']} | "
            f"{f['sum_bp']} | {f['MaxDD_bp']}{mark} |\n"
        )
    lines.append(
        f"\n- WF gate (≥4/5 folds PF>1.0 & Train PF>1.15): "
        f"**{'PASS' if wf_gate else 'FAIL'}** "
        f"(folds={folds_pf_gt1}/5, Train PF={train_fd_125})\n"
    )

    lines.append("\n## Table 2 — Native-Axis 2D Plateaus\n\n")
    lines.append(
        f"| Grid | Axes | PLATEAU | Robust cells | Best block |\n|---|---|---|---:|---|\n"
    )
    lines.append(
        f"| 1 | VR × F4_band | **{plat1['PLATEAU']}** | {robust['grid1']} | `{plat1.get('best_block')}` |\n"
    )
    lines.append(
        f"| 2 | VR × F3_mult | **{plat2['PLATEAU']}** | {robust['grid2']} | `{plat2.get('best_block')}` |\n"
    )
    lines.append(
        f"| 3 | VR × FlowDecay_th | **{plat3['PLATEAU']}** | {robust['grid3']} | `{plat3.get('best_block')}` |\n"
    )

    def dump_grid(title: str, grid: List[Dict[str, Any]], xk: str, yk: str) -> None:
        lines.append(f"\n### {title}\n\n")
        lines.append(
            f"| {xk} | {yk} | TrainPF | TrainN | OOS_N | OOS_PF@1.25 | OOS_PF@1.50 | MaxDD |\n"
        )
        lines.append("|---:|---:|---:|---:|---:|---:|---:|---:|\n")
        for c in grid:
            ok = (
                c["Train_PF@1.25"] > 1.10
                and c["OOS_PF@1.25"] > 1.20
                and c["OOS_PF@1.50"] > 1.05
                and c["OOS_N"] >= 30
            )
            mark = " ✓" if ok else ""
            lines.append(
                f"| {c[xk]} | {c[yk]} | {c['Train_PF@1.25']} | {c['Train_N']} | "
                f"{c['OOS_N']} | {c['OOS_PF@1.25']} | {c['OOS_PF@1.50']} | "
                f"{c['OOS_MaxDD@1.25']}{mark} |\n"
            )

    dump_grid("Grid1 VR × F4_band", grid1, "VR", "F4_band")
    dump_grid("Grid2 VR × F3_mult", grid2, "VR", "F3_mult")
    dump_grid("Grid3 VR × FlowDecay_th", grid3, "VR", "FlowDecay_th")

    lines.append("\n## Table 3 — Emergency & Maker-wait (B×FlowDecay @1.25)\n\n")
    lines.append(
        "| wait | emerg | catas | N | Maker% | Emerg% | PF | sum | MaxDD |\n"
    )
    lines.append("|---:|---|---|---:|---:|---:|---:|---:|---:|\n")
    for r in sens:
        lines.append(
            f"| {r['wait_s']} | {r['emergency_bp']} | {r['catastrophe_bp']} | "
            f"{r['N']} | {r['MakerExit%']} | {r['Emerg%']} | {r['Net_PF']} | "
            f"{r['sum_bp']} | {r['MaxDD_bp']} |\n"
        )
    lines.append(
        f"\n- Best sensitivity: wait={best_sens['wait_s']} em={best_sens['emergency_bp']} "
        f"PF={best_sens['Net_PF']} DD={best_sens['MaxDD_bp']}\n"
    )
    lines.append(
        f"- OFF+catastrophe(-90) @60s: PF={off60_cat['Net_PF']} DD={off60_cat['MaxDD_bp']}\n"
    )
    lines.append(
        f"- PURE_OFF (no SL) @60s: PF={oos_pure_off['Net_PF']} DD={oos_pure_off['MaxDD_bp']}\n"
    )

    lines.append(f"\n## Final Verdict: **{verdict}**\n\n")
    lines.append(f"- Rule: {report['verdict']['rule']}\n")
    lines.append(f"- WF gate: {wf_gate}\n")
    lines.append(f"- Native plateau any: {plateau_any}\n")
    lines.append(
        f"- Baseline B×FlowDecay Train/OOS PF@1.25: {train_fd_125} / {oos_fd['Net_PF']}\n"
    )
    if verdict == "GO":
        lines.append(
            "- Proceed to Go/Python 8-item limit-execution fixes **for Candidate B only**.\n"
        )
    elif verdict == "CONDITIONAL":
        lines.append(
            "- Baseline/WF may look good but native 3×3 dual Train/OOS plateau missing "
            "→ **do not** implement yet; retune native axes or collect more OOS hours.\n"
        )
    else:
        lines.append("- Do not implement. Candidate B fails stability gates.\n")

    OUT_JSON.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    OUT_MD.write_text("".join(lines), encoding="utf-8")
    print("".join(lines))
    print(f"wrote {OUT_MD}", flush=True)
    print("[B_audit] DONE (read-only)", flush=True)


if __name__ == "__main__":
    main()
