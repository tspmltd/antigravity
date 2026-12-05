#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Model Distiller to Rules & Fast Lookup Table (LUT).

Distills a complex LightGBM decision forest into a high-speed, zero-CPU lookup table
or discrete rules for ultra-low latency real-time production inference.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

import lightgbm as lgb
import numpy as np
import pandas as pd

AG = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(AG))

JST = timezone(timedelta(hours=9))


def distill_model_to_lut(model_path: Path, out_file: Path) -> Dict[str, Any]:
    print(f"[1/3] Loading trained model from {model_path}...", flush=True)
    bst = lgb.Booster(model_file=str(model_path))

    # Grid definition for primary leading features
    # Feature 1: micro_skew_bp [-1.0, -0.6, -0.4, -0.2, 0.0, +0.2, +0.4, +0.6, +1.0]
    skew_grid = [-1.0, -0.6, -0.4, -0.2, 0.0, 0.2, 0.4, 0.6, 1.0]
    # Feature 2: l1_ratio [0.05, 0.12, 0.20, 0.35, 0.50, 0.65, 0.80, 0.95]
    l1_grid = [0.05, 0.12, 0.20, 0.35, 0.50, 0.65, 0.80, 0.95]
    # Feature 3: ta_200ms [0.0, 0.005, 0.015, 0.030, 0.060]
    ta_grid = [0.0, 0.005, 0.015, 0.030, 0.060]

    print(f"[2/3] Simulating multidimensional feature grid ({len(skew_grid)}x{len(l1_grid)}x{len(ta_grid)} = {len(skew_grid)*len(l1_grid)*len(ta_grid)} cells)...", flush=True)

    grid_rows = []
    for s in skew_grid:
        for l in l1_grid:
            for t in ta_grid:
                # Interaction terms
                skew_x_l1 = s * (1.0 - l)
                flow_pressure = -t * abs(s)
                grid_rows.append({
                    "spread_bp": 1.5,
                    "bb_sz": 0.05,
                    "ba_sz": 0.05,
                    "micro_skew_bp": s,
                    "l1_ratio": l,
                    "tick_ofi": -t,
                    "freeze_ms": 150.0,
                    "ta_200ms": t,
                    "tb_200ms": 0.0,
                    "td_200ms": -t,
                    "ta_1s": t * 1.5,
                    "tb_1s": 0.0,
                    "td_1s": -t * 1.5,
                    "sell_streak": 2 if t > 0.01 else 0,
                    "buy_streak": 0,
                    "skew_x_l1": skew_x_l1,
                    "flow_pressure": flow_pressure,
                    "thin_spread": 15.0,
                })

    df_grid = pd.DataFrame(grid_rows)
    probs = bst.predict(df_grid)

    print(f"[3/3] Compiling discrete rule matrix & action thresholds...", flush=True)
    lut_matrix: Dict[str, Any] = {}

    idx = 0
    adverse_trigger_count = 0
    for s in skew_grid:
        s_key = f"skew_{s:+.1f}"
        lut_matrix[s_key] = {}
        for l in l1_grid:
            l_key = f"l1_{l:.2f}"
            lut_matrix[s_key][l_key] = {}
            for t in ta_grid:
                t_key = f"ta_{t:.3f}"
                prob = float(probs[idx])
                idx += 1

                # Determine Distilled Action based on predicted Adverse probability
                if prob >= 0.70:
                    action = "EMERGENCY_CAP_EXIT"
                    adverse_trigger_count += 1
                elif prob >= 0.45:
                    action = "LOCK_LIMIT_HOLD"
                    adverse_trigger_count += 1
                else:
                    action = "NORMAL_MAKER"

                lut_matrix[s_key][l_key][t_key] = {
                    "prob_adverse": round(prob, 4),
                    "action": action,
                }

    distilled_package = {
        "generated": datetime.now(JST).isoformat(),
        "model_source": str(model_path),
        "total_cells": len(grid_rows),
        "adverse_action_cells": adverse_trigger_count,
        "grid_axes": {
            "micro_skew_bp": skew_grid,
            "l1_ratio": l1_grid,
            "ta_200ms": ta_grid,
        },
        "lut": lut_matrix,
    }

    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(distilled_package, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f" -> Successfully compiled Distilled Rule LUT: {out_file}")
    print(f" -> Total Cells: {len(grid_rows)} | Alert Cells: {adverse_trigger_count} ({adverse_trigger_count/len(grid_rows)*100:.1f}%)", flush=True)

    return distilled_package


def main() -> int:
    ap = argparse.ArgumentParser(description="Model Distiller to LUT")
    ap.add_argument("--model", default=str(AG / "data" / "ml_spine" / "models" / "lgb_adverse_detector.txt"))
    ap.add_argument("--out", default=str(AG / "data" / "ml_spine" / "models" / "distilled_rules_lut.json"))
    args = ap.parse_args()

    m_path = Path(args.model)
    if not m_path.exists():
        print(f"ERROR: Model file not found: {m_path}")
        return 1

    distill_model_to_lut(m_path, Path(args.out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
