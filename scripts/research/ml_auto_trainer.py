#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/research/ml_auto_trainer.py — Continuous-control ML trainer (v3).

LEGACY (2026-11-24): The previous preferred R&D loop (agy-ml-trainer.timer /
InventoryHazard+ReservationSkew distill → distilled_policy_lut.json) is
**legacy**. The timer is stopped. New feature/hypothesis discovery uses
`scripts/research/tape_feature_lab` (Stage1 IC → Stage2 strict paper, TF_* ids).
This module is retained for existing tests and optional manual LUT rebuilds only.
Do not re-enable agy-ml-trainer.timer without an explicit GO.

Learning targets (entry Veto families DISABLED):
  1. InventoryHazard — P(hardstop | hold 10–30s ladder) from cancel/replenish + dwell path
  2. ReservationSkew — continuous offset_adjust_bp from μ / m_adv

Distills to data/config/distilled_policy_lut.json

Governance Lock:
  WIRE = "NO" / ENFORCE = 0 / LIVE = "OFF" / AUTO_APPLY_LIVE = False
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
import pandas as pd
from lightgbm import LGBMClassifier, LGBMRegressor
from scipy import stats

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

JST = timezone(timedelta(hours=9))
FORBIDDEN_LEAK_PREFIXES = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")
VALID_OPS = {">", ">=", "<", "<=", "==", "!="}
LUT_PATH = ROOT / "data" / "config" / "distilled_policy_lut.json"
FEATURE_LAKE = ROOT / "data" / "feature_lake"
ENTRY_VETO_ENABLED = False  # A-2: abolished
# Liveparity-aligned forced-cross cost (replaces legacy 0.02bp sweet cost)
FORCE_CROSS_SLIP_BP = -1.5
PASS_MIN_OOS_N = 30
PASS_MIN_L3 = 0.0
PASS_MIN_PF = 1.2
PASS_MAX_P = 0.05


def assert_no_feature_leakage(column_names: List[str]) -> None:
    for col in column_names:
        c_lower = col.strip().lower()
        for prefix in FORBIDDEN_LEAK_PREFIXES:
            if c_lower.startswith(prefix) or c_lower == prefix.rstrip("_"):
                raise AssertionError(
                    f"LEAKAGE_DETECTED: Feature '{col}' matches forbidden prefix '{prefix}'"
                )


def load_feature_lake_dataset(max_hours: int = 72) -> pd.DataFrame:
    """Load rolling feature_lake partitions via DuckDB (1 thread / 1GB)."""
    files = sorted(FEATURE_LAKE.glob("date=*/hour=*.parquet"))
    if not files:
        # fallback legacy lake
        legacy = sorted((ROOT / "data" / "ml_spine" / "feature_lake").glob("features_date=*.parquet"))
        files = legacy[-2:] if legacy else []
    if not files:
        raise FileNotFoundError("No feature_lake parquet found")
    files = files[-max_hours:]
    conn = duckdb.connect(":memory:")
    conn.execute("SET threads TO 1; SET memory_limit = '1GB';")
    globs = ", ".join(f"'{p.resolve()}'" for p in files)
    df = conn.execute(f"SELECT * FROM read_parquet([{globs}], union_by_name=True)").fetchdf()
    conn.close()
    return df


def load_research_dataset(
    data_path: Optional[Path | str] = None,
) -> Tuple[pd.DataFrame, str, str]:
    """Compatibility loader; prefer feature_lake continuous labels."""
    if data_path:
        p = Path(data_path)
        conn = duckdb.connect(":memory:")
        conn.execute("SET threads TO 1; SET memory_limit = '1GB';")
        df = conn.execute(f"SELECT * FROM '{p.resolve()}'").fetchdf()
        conn.close()
    else:
        try:
            df = load_feature_lake_dataset()
        except FileNotFoundError:
            candidates = [
                ROOT / "data" / "ml_spine" / "crash_discovery_dataset.parquet",
                ROOT / "data" / "ml_spine" / "training_reservation_labels.parquet",
            ]
            p = next((c for c in candidates if c.exists()), None)
            if p is None:
                raise FileNotFoundError("No suitable research parquet dataset found")
            conn = duckdb.connect(":memory:")
            conn.execute("SET threads TO 1; SET memory_limit = '1GB';")
            df = conn.execute(f"SELECT * FROM '{p.resolve()}'").fetchdf()
            conn.close()

    if "timestamp" not in df.columns:
        if "wall_ms" in df.columns:
            df["timestamp"] = df["wall_ms"]
        elif "t_sec" in df.columns:
            df["timestamp"] = (df["t_sec"] * 1000).astype(np.int64)
        else:
            df["timestamp"] = np.arange(len(df))

    toxic_target = ""
    markout_target = ""
    if "label_hardstop_proxy" in df.columns:
        toxic_target = "label_hardstop_proxy"
    elif "y_is_crash_3s" in df.columns:
        toxic_target = "y_is_crash_3s"
    elif "is_toxic_strike_1s" in df.columns:
        df["toxic_hazard_target"] = (df["is_toxic_strike_1s"] == 1).astype(int)
        toxic_target = "toxic_hazard_target"

    if "label_offset_adjust_bp" in df.columns:
        markout_target = "label_offset_adjust_bp"
    elif "delta_mid_5s" in df.columns:
        if "mid_price" in df.columns:
            df["markout_5s_bp"] = (df["delta_mid_5s"] / df["mid_price"]) * 10000.0
            markout_target = "markout_5s_bp"
        else:
            markout_target = "delta_mid_5s"
    elif "y_ret_3s_bp" in df.columns:
        markout_target = "y_ret_3s_bp"

    return df, toxic_target, markout_target


def prepare_features(df: pd.DataFrame, excluded_targets: List[str]) -> List[str]:
    meta_cols = {
        "timestamp", "time", "date", "mid_price", "mid", "best_bid", "best_ask",
        "bb", "ba", "is_toxic_strike_1s", "is_hard_stop_50t", "target",
        "y_is_crash_3s", "y_mdd_3s_bp", "y_ret_3s_bp", "y_ret_1s_bp", "y_ret_200ms_bp",
        "delta_mid_200ms", "delta_mid_1s", "delta_mid_5s", "t_sec", "wall_ms",
    }
    meta_cols.update(excluded_targets)
    valid_cols = []
    for c in df.columns:
        if c in meta_cols or "delta_mid" in c.lower():
            continue
        c_lower = c.lower()
        if any(c_lower.startswith(p) for p in FORBIDDEN_LEAK_PREFIXES):
            continue
        if pd.api.types.is_numeric_dtype(df[c]):
            valid_cols.append(c)
    assert_no_feature_leakage(valid_cols)
    return valid_cols


def simplify_conditions(conditions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    merged: Dict[Tuple[str, str], float] = {}
    for c in conditions:
        f = c["feature"]
        op = c["op"]
        thr = float(c["threshold"])
        key = (f, op)
        if key not in merged:
            merged[key] = thr
        else:
            if op in [">", ">="]:
                merged[key] = max(merged[key], thr)
            elif op in ["<", "<="]:
                merged[key] = min(merged[key], thr)
    return [{"feature": k[0], "op": k[1], "threshold": v} for k, v in merged.items()]


def extract_composite_tree_paths(
    clf: LGBMClassifier,
    feature_names: List[str],
    max_depth: int = 3,
) -> List[Tuple[List[Dict[str, Any]], float, int]]:
    dump = clf.booster_.dump_model()
    tree_info = dump.get("tree_info", [])
    paths: List[Tuple[List[Dict[str, Any]], float, int]] = []

    def _traverse(node: Dict[str, Any], current_path: List[Dict[str, Any]]) -> None:
        if "leaf_value" in node:
            if len(current_path) >= 2:
                simplified = simplify_conditions(current_path)[:max_depth]
                if len(simplified) >= 2:
                    paths.append((simplified, float(node["leaf_value"]), int(node.get("leaf_count", 0))))
            return
        split_idx = node.get("split_feature")
        thr = node.get("threshold")
        if split_idx is None or thr is None:
            return
        fn = feature_names[split_idx]
        thr_round = round(float(thr), 4)
        if "left_child" in node:
            _traverse(node["left_child"], current_path + [{"feature": fn, "op": "<=", "threshold": thr_round}])
        if "right_child" in node:
            _traverse(node["right_child"], current_path + [{"feature": fn, "op": ">", "threshold": thr_round}])

    for tree in tree_info[:8]:
        _traverse(tree.get("tree_structure", {}), [])
    unique_paths: Dict[str, Tuple[List[Dict[str, Any]], float, int]] = {}
    for p, val, cnt in paths:
        sig = " AND ".join(f"{c['feature']}{c['op']}{c['threshold']}" for c in p)
        if sig not in unique_paths or val > unique_paths[sig][1]:
            unique_paths[sig] = (p, val, cnt)
    sorted_paths = list(unique_paths.values())
    sorted_paths.sort(key=lambda x: x[1], reverse=True)
    return sorted_paths


def _leave_top3(rets: List[float]) -> float:
    from scripts.research.prot_normal_paired import leave_top_k_net_bp

    return float(leave_top_k_net_bp(rets, 3))


def _profit_factor(rets: np.ndarray) -> float:
    arr = np.asarray(rets, dtype=float)
    wins = float(arr[arr > 0].sum())
    losses = float((-arr[arr < 0]).sum())
    if losses > 0:
        return wins / losses
    return 999.0 if wins > 0 else 0.0


def score_pnl_deltas(deltas: np.ndarray) -> Dict[str, Any]:
    """Strict PASS: OOS N>=30 ∧ L3>0 ∧ PF>1.2 ∧ p(deltas>0)<0.05.

    Cost of forced cross must already be baked into each delta.
    """
    arr = np.asarray(deltas, dtype=float)
    oos_n = int(arr.size)
    if oos_n < PASS_MIN_OOS_N:
        return {
            "oos_n": oos_n,
            "net_delta_bp": 0.0,
            "p_value": 1.0,
            "leave_top3_net_bp": 0.0,
            "PF": 0.0,
            "verdict": "NEED_MORE_DATA",
        }
    net = float(arr.sum())
    l3 = _leave_top3(arr.tolist())
    pf = _profit_factor(arr)
    if oos_n >= 2:
        res = stats.ttest_1samp(arr, 0.0, alternative="greater")
        p_val = float(res.pvalue) if not np.isnan(res.pvalue) else 1.0
    else:
        p_val = 1.0
    verd = (
        "PASS"
        if (
            oos_n >= PASS_MIN_OOS_N
            and l3 > PASS_MIN_L3
            and pf > PASS_MIN_PF
            and p_val < PASS_MAX_P
        )
        else "FAIL"
    )
    return {
        "oos_n": oos_n,
        "net_delta_bp": net,
        "p_value": p_val,
        "leave_top3_net_bp": l3,
        "PF": pf,
        "verdict": verd,
    }


def evaluate_composite_counterfactual(
    conditions: List[Dict[str, Any]],
    test_df: pd.DataFrame,
    markout_col: str,
) -> Tuple[int, float, float, str]:
    if not conditions:
        return 0, 0.0, 1.0, "FAIL"
    trigger_mask = pd.Series(True, index=test_df.index)
    for cond in conditions:
        feat = cond["feature"]
        op = cond["op"]
        thr = cond["threshold"]
        if feat not in test_df.columns:
            return 0, 0.0, 1.0, "FAIL"
        vals = test_df[feat].astype(float)
        if op == ">":
            trigger_mask &= vals > thr
        elif op == ">=":
            trigger_mask &= vals >= thr
        elif op == "<":
            trigger_mask &= vals < thr
        elif op == "<=":
            trigger_mask &= vals <= thr
        elif op == "==":
            trigger_mask &= np.isclose(vals, thr)
        else:
            return 0, 0.0, 1.0, "FAIL"
    oos_n = int(trigger_mask.sum())
    if oos_n < PASS_MIN_OOS_N:
        return oos_n, 0.0, 1.0, "NEED_MORE_DATA"
    markouts = test_df[markout_col].astype(float).values
    skipped = markouts[trigger_mask]
    # Per-trade CF: skipping captures -markout vs hold; pay forced-cross slip
    deltas = (-skipped.astype(float)) + FORCE_CROSS_SLIP_BP
    scored = score_pnl_deltas(deltas)
    return (
        int(scored["oos_n"]),
        float(scored["net_delta_bp"]),
        float(scored["p_value"]),
        str(scored["verdict"]),
    )


def evaluate_counterfactual(
    condition: Dict[str, Any],
    test_df: pd.DataFrame,
    markout_col: str,
) -> Tuple[int, float, float, str]:
    return evaluate_composite_counterfactual([condition], test_df, markout_col)


def evaluate_inventory_hazard_family(
    trade_log_path: Optional[Path | str] = None,
) -> Optional[Dict[str, Any]]:
    """Legacy CF evaluator retained for unit tests / ledger continuity."""
    p = Path(trade_log_path) if trade_log_path else ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
    if not p.exists():
        return None
    trades = []
    with p.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                trades.append(json.loads(line))
    if not trades:
        return None
    df_trades = pd.DataFrame(trades)
    if "hold_s" not in df_trades.columns or "ret_bp" not in df_trades.columns:
        return None
    df_stagnant = df_trades[df_trades["hold_s"] >= 10.0].copy()
    if len(df_stagnant) < 60:
        return None
    if "time" in df_stagnant.columns:
        df_stagnant["ts"] = pd.to_datetime(df_stagnant["time"], errors="coerce")
        df_stagnant = df_stagnant.sort_values("ts").reset_index(drop=True)
    split = int(len(df_stagnant) * 0.8)
    test_trades = df_stagnant.iloc[split:].copy()
    mae_col = "mae_bp" if "mae_bp" in test_trades.columns else None
    mfe_col = "mfe_bp" if "mfe_bp" in test_trades.columns else None
    if mae_col and mfe_col:
        cond_mask = (test_trades["hold_s"] >= 15.0) & (test_trades[mae_col] >= 2.0) & (test_trades[mfe_col] <= 0.5)
        conditions = [
            {"feature": "hold_sec", "op": ">=", "threshold": 15.0},
            {"feature": "drawdown_bp", "op": ">=", "threshold": 2.0},
            {"feature": "mfe_recovery_bp", "op": "<=", "threshold": 0.5},
        ]
        virtual_exit_bp = -2.0
    else:
        cond_mask = (test_trades["hold_s"] >= 20.0) & (test_trades["ret_bp"] < -1.5)
        conditions = [
            {"feature": "hold_sec", "op": ">=", "threshold": 20.0},
            {"feature": "unrealized_bp", "op": "<=", "threshold": -1.5},
        ]
        virtual_exit_bp = -1.5
    matched = test_trades[cond_mask]
    oos_n = len(matched)
    if oos_n < 30:
        return {
            "family": "ML_FAMILY_INVENTORY_HAZARD",
            "conditions": conditions,
            "oos_n": oos_n,
            "net_delta_bp": 0.0,
            "p_value": 1.0,
            "verdict": "NEED_MORE_DATA",
            "note": "Inventory hazard early unwind evaluation (sample < 30)",
        }
    actual_ret = matched["ret_bp"].values.astype(float)
    # Virtual early exit at touch + forced-cross slip (never assume free exit)
    exit_px_bp = float(virtual_exit_bp) + FORCE_CROSS_SLIP_BP
    unwind_deltas = exit_px_bp - actual_ret
    scored = score_pnl_deltas(unwind_deltas)
    return {
        "family": "ML_FAMILY_INVENTORY_HAZARD",
        "conditions": conditions,
        "oos_n": int(scored["oos_n"]),
        "net_delta_bp": float(scored["net_delta_bp"]),
        "p_value": float(scored["p_value"]),
        "leave_top3_net_bp": float(scored["leave_top3_net_bp"]),
        "PF": float(scored["PF"]),
        "verdict": str(scored["verdict"]),
        "note": (
            f"CSR-521 Stagnant Inventory Hazard Unwind "
            f"(Virtual={virtual_exit_bp}bp + cross={FORCE_CROSS_SLIP_BP}bp)"
        ),
    }


def update_rule_catalog_if_pass(
    catalog_path: Path,
    hypothesis_id: str,
    conditions: List[Dict[str, Any]],
    family_name: str,
) -> None:
    """Register continuous-policy artifact metadata (not ENTRY_VETO)."""
    cat_data: Dict[str, Any] = {
        "schema_version": "2.0",
        "target_env": "UNIFIED_DRYRUN_SHADOW",
        "governance_lock": {
            "WIRE": "NO",
            "ENFORCE": 0,
            "LIVE": "OFF",
            "AUTO_APPLY_LIVE": False,
        },
        "catalog": {},
    }
    if catalog_path.exists():
        try:
            with catalog_path.open("r", encoding="utf-8") as f:
                loaded = json.load(f)
                if isinstance(loaded, dict):
                    cat_data = loaded
        except Exception:
            pass
    cat_data.setdefault("catalog", {})
    rule_type = "CONTINUOUS_POLICY"
    if "HAZARD" in family_name:
        rule_type = "EXIT_HAZARD"
    elif "SKEW" in family_name or "RESERVATION" in family_name:
        rule_type = "RESERVATION_SKEW"
    cat_data["catalog"][hypothesis_id] = {
        "rule_type": rule_type,
        "condition": conditions[0] if conditions else {},
        "conditions": conditions,
        "family": family_name,
        "description": f"ML continuous policy ({hypothesis_id})",
        "lut_path": str(LUT_PATH.relative_to(ROOT)),
    }
    tmp_path = catalog_path.parent / f".{catalog_path.name}.tmp"
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(cat_data, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, catalog_path)


def distill_policy_lut(
    hazard_clf: Optional[LGBMClassifier],
    skew_reg: Optional[LGBMRegressor],
    hazard_features: List[str],
    skew_features: List[str],
    train_df: pd.DataFrame,
    out_path: Path = LUT_PATH,
) -> Path:
    """Build coarse LUT JSON for hot-path lookup."""
    assert LIVE == "OFF" and AUTO_APPLY_LIVE is False
    mu_edges = [-1.0, 0.0, 1.0]
    madv_edges = [0.5, 1.5, 3.0]
    hold_edges = [10.0, 20.0, 30.0]
    dd_edges = [1.0, 2.0, 3.5]
    mfe_rec_edges = [0.5, 1.0, 2.0]

    skew_table: Dict[str, Any] = {}
    if skew_reg is not None and skew_features:
        # Probe grid via representative rows / synthetic points
        for i, mu in enumerate([-1.5, -0.5, 0.5, 1.5]):
            for j, madv in enumerate([0.25, 1.0, 2.0, 4.0]):
                row = {c: 0.0 for c in skew_features}
                if "cancel_velocity_qty_1s" in row:
                    row["cancel_velocity_qty_1s"] = max(0.0, madv) * 0.01
                if "book_replenish_ratio" in row:
                    row["book_replenish_ratio"] = max(0.0, 1.0 - 0.2 * madv)
                if "micro_dev" in row:
                    row["micro_dev"] = mu
                if "queue_depletion_rate_bid" in row:
                    row["queue_depletion_rate_bid"] = madv * 0.05
                X = pd.DataFrame([row])[skew_features]
                pred = float(skew_reg.predict(X)[0])
                key = f"{i}:{j}"
                skew_table[key] = {
                    "offset_adjust_bp": round(float(np.clip(pred, -2.0, 2.0)), 4),
                    "mu_probe": mu,
                    "m_adv_probe": madv,
                }

    hazard_table: Dict[str, Any] = {}
    if hazard_clf is not None and hazard_features:
        for i, hold in enumerate([5.0, 15.0, 25.0, 35.0]):
            for j, dd in enumerate([0.5, 1.5, 2.5, 4.0]):
                for k, mfe_r in enumerate([0.25, 0.75, 1.5, 2.5]):
                    row = {c: 0.0 for c in hazard_features}
                    if "hold_sec" in row:
                        row["hold_sec"] = hold
                    if "drawdown_bp" in row:
                        row["drawdown_bp"] = dd
                    if "mfe_recovery_bp" in row:
                        row["mfe_recovery_bp"] = mfe_r
                    if "cancel_velocity_qty_1s" in row:
                        row["cancel_velocity_qty_1s"] = dd * 0.02
                    if "book_replenish_ratio" in row:
                        row["book_replenish_ratio"] = max(0.0, 1.5 - dd * 0.3)
                    X = pd.DataFrame([row])[hazard_features]
                    proba = hazard_clf.predict_proba(X)[0]
                    p = float(proba[1]) if len(proba) > 1 else float(proba[0])
                    hazard_table[f"{i}:{j}:{k}"] = {"p_hardstop": round(p, 4)}

    doc = {
        "schema_version": "1.0",
        "updated_at_jst": datetime.now(JST).isoformat(),
        "governance_lock": {
            "WIRE": "NO",
            "ENFORCE": 0,
            "LIVE": "OFF",
            "AUTO_APPLY_LIVE": False,
        },
        "target_env": "UNIFIED_DRYRUN_SHADOW_AB",
        "reservation_skew": {
            "default_offset_adjust_bp": 0.0,
            "mu_edges": mu_edges,
            "madv_edges": madv_edges,
            "features": skew_features,
            "table": skew_table,
        },
        "inventory_hazard": {
            "default_p_hardstop": 0.0,
            "exit_p_threshold": 0.65,
            "hold_edges": hold_edges,
            "dd_edges": dd_edges,
            "mfe_rec_edges": mfe_rec_edges,
            "features": hazard_features,
            "table": hazard_table,
        },
        "entry_veto_enabled": False,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.parent / f".{out_path.name}.tmp"
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(doc, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, out_path)
    print(f"[LUT] wrote {out_path} bytes={out_path.stat().st_size}", flush=True)
    return out_path


def _append_ledger(target_ledger: Path, record: Dict[str, Any]) -> None:
    target_ledger.parent.mkdir(parents=True, exist_ok=True)
    with target_ledger.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def run_training_pipeline_v2(
    data_path: Optional[Path | str] = None,
    ledger_path: Optional[Path | str] = None,
    catalog_path: Optional[Path | str] = None,
    trade_log_path: Optional[Path | str] = None,
) -> List[Dict[str, Any]]:
    """Train InventoryHazard + ReservationSkew only (entry veto OFF)."""
    assert (
        WIRE == "NO"
        and ENFORCE == 0
        and LIVE == "OFF"
        and AUTO_APPLY_LIVE is False
    ), "GOVERNANCE_VIOLATION"
    assert ENTRY_VETO_ENABLED is False, "ENTRY_VETO must stay disabled"

    df, toxic_target, markout_target = load_research_dataset(data_path)
    df = df.sort_values("timestamp").reset_index(drop=True)
    n_samples = len(df)
    split_idx = int(n_samples * 0.8)
    train_df = df.iloc[:split_idx].copy()
    test_df = df.iloc[split_idx:].copy()
    assert train_df["timestamp"].max() < test_df["timestamp"].min(), "TEMPORAL_LEAKAGE"

    # Causal defaults only — NEVER copy fwd_* into predictors (Gate b / anti-leak)
    for col, default in (
        ("hold_sec", 15.0),
        ("drawdown_bp", 1.0),
        ("mfe_recovery_bp", 0.5),
    ):
        if col not in train_df.columns:
            train_df[col] = float(default)
            test_df[col] = float(default)

    excluded = [c for c in [toxic_target, markout_target, "label_mu_1s_bp", "label_m_adv_bp",
                            "label_hardstop_proxy", "label_offset_adjust_bp",
                            "fwd_max_drop_bp_2s", "fwd_max_rise_bp_2s"] if c]
    clean_predictors = prepare_features(df, excluded)
    preferred = [
        "cancel_velocity_qty_1s", "cancel_velocity_qty_3s", "cancel_velocity_cnt_1s",
        "cancel_spike_no_taker", "book_replenish_ratio", "book_regen_vs_evaporate",
        "liquidity_evaporate_tail", "queue_depletion_rate_bid", "queue_depletion_rate_ask",
        "micro_dev_delta_rate", "micro_dev", "spread_bp", "l1_ratio",
        "hold_sec", "drawdown_bp", "mfe_recovery_bp",
    ]
    feat_pool = [c for c in preferred if c in clean_predictors or c in train_df.columns]
    if len(feat_pool) < 2:
        feat_pool = clean_predictors[:8]

    for col in feat_pool:
        if col not in train_df.columns:
            train_df[col] = 0.0
            test_df[col] = 0.0
        train_df[col] = pd.to_numeric(train_df[col], errors="coerce").fillna(0.0).astype(float)
        test_df[col] = pd.to_numeric(test_df[col], errors="coerce").fillna(0.0).astype(float)

    now_jst = datetime.now(JST)
    ts_tag = now_jst.strftime("%Y%m%d_%H%M%S")
    target_ledger = Path(ledger_path) if ledger_path else ROOT / "data" / "audit" / "experiment_ledger.jsonl"
    target_catalog = Path(catalog_path) if catalog_path else ROOT / "data" / "config" / "rule_catalog.json"
    results: List[Dict[str, Any]] = []

    hazard_clf = None
    hazard_feats = [c for c in feat_pool if c in train_df.columns]
    y_haz_col = toxic_target if toxic_target and toxic_target in train_df.columns else None
    if y_haz_col is None and "label_hardstop_proxy" in train_df.columns:
        y_haz_col = "label_hardstop_proxy"

    if y_haz_col and hazard_feats:
        y_tr = train_df[y_haz_col].astype(int)
        y_te = test_df[y_haz_col].astype(int)
        hazard_clf = LGBMClassifier(
            max_depth=3, num_leaves=8, n_estimators=80, learning_rate=0.05,
            n_jobs=1, random_state=42, verbose=-1,
        )
        hazard_clf.fit(train_df[hazard_feats], y_tr)
        proba = hazard_clf.predict_proba(test_df[hazard_feats])[:, 1]
        # CF: early exit when p>=0.65 — PnL deltas include FORCE_CROSS_SLIP_BP
        mask = (
            test_df.get("hold_sec", pd.Series(15.0, index=test_df.index)) >= 10.0
        ) & (proba >= 0.65)
        oos_n = int(mask.sum())
        if oos_n < PASS_MIN_OOS_N:
            scored = {
                "oos_n": oos_n,
                "net_delta_bp": 0.0,
                "p_value": 1.0,
                "leave_top3_net_bp": 0.0,
                "PF": 0.0,
                "verdict": "NEED_MORE_DATA",
            }
        else:
            if "fwd_max_drop_bp_2s" in test_df.columns:
                # Avoided adverse drop (positive) minus forced-cross cost
                base = test_df.loc[mask, "fwd_max_drop_bp_2s"].astype(float).values
                deltas = base + FORCE_CROSS_SLIP_BP
            elif markout_target and markout_target in test_df.columns:
                mk = test_df.loc[mask, markout_target].astype(float).values
                deltas = (-mk) + FORCE_CROSS_SLIP_BP
            else:
                # Conservative: hardstop hit saves ~2bp touch, still pay cross
                deltas = (y_te[mask].astype(float).values * 2.0) + FORCE_CROSS_SLIP_BP
            scored = score_pnl_deltas(deltas)
        hyp = {
            "family": "ML_FAMILY_INVENTORY_HAZARD",
            "conditions": [
                {"feature": "hold_sec", "op": ">=", "threshold": 10.0},
                {"feature": "p_hardstop", "op": ">=", "threshold": 0.65},
            ],
            "oos_n": int(scored["oos_n"]),
            "net_delta_bp": float(scored["net_delta_bp"]),
            "p_value": float(scored["p_value"]),
            "leave_top3_net_bp": float(scored.get("leave_top3_net_bp") or 0.0),
            "PF": float(scored.get("PF") or 0.0),
            "verdict": str(scored["verdict"]),
            "note": (
                "InventoryHazard P(hardstop) HoldLadder; "
                f"CF cost cross={FORCE_CROSS_SLIP_BP}bp; "
                "PASS=N>=30∧L3>0∧PF>1.2∧p_pnl<0.05"
            ),
            "features": hazard_feats,
        }
        results.append(hyp)

    skew_reg = None
    skew_feats = [c for c in feat_pool if c not in ("hold_sec", "drawdown_bp", "mfe_recovery_bp")]
    y_skew = None
    if "label_offset_adjust_bp" in train_df.columns:
        y_skew = "label_offset_adjust_bp"
    elif markout_target and markout_target in train_df.columns:
        y_skew = markout_target

    if y_skew and skew_feats:
        skew_reg = LGBMRegressor(
            max_depth=3, num_leaves=8, n_estimators=80, learning_rate=0.05,
            n_jobs=1, random_state=42, verbose=-1,
        )
        skew_reg.fit(train_df[skew_feats], train_df[y_skew].astype(float))
        pred = skew_reg.predict(test_df[skew_feats])
        actual = test_df[y_skew].astype(float).values
        err = actual - pred
        oos_n = len(pred)
        if oos_n < 30:
            verd = "NEED_MORE_DATA"
            net = 0.0
            p_val = 1.0
        else:
            if "label_m_adv_bp" in test_df.columns:
                madv = test_df["label_m_adv_bp"].astype(float).values
                # Per-row saved from deeper quote; no free lunch — small exec drag
                per = np.maximum(0.0, madv) * np.maximum(0.0, -pred)
                # Reservation skew is quote adjust (not forced cross); still charge cross floor
                # when modeling adverse avoidance via aggressive pull (= cross-equivalent)
                deltas = per + FORCE_CROSS_SLIP_BP
            else:
                deltas = (-np.abs(err)) + FORCE_CROSS_SLIP_BP
            scored_sk = score_pnl_deltas(deltas)
            net = float(scored_sk["net_delta_bp"])
            p_val = float(scored_sk["p_value"])
            verd = str(scored_sk["verdict"])
            oos_n = int(scored_sk["oos_n"])
        results.append({
            "family": "ML_FAMILY_RESERVATION_SKEW",
            "conditions": [
                {"feature": "offset_adjust_bp", "op": "!=", "threshold": 0.0},
            ],
            "oos_n": oos_n,
            "net_delta_bp": net,
            "p_value": p_val,
            "verdict": verd,
            "note": (
                "ReservationSkew offset_adjust_bp; "
                f"CF cost cross={FORCE_CROSS_SLIP_BP}bp; "
                "PASS=N>=30∧L3>0∧PF>1.2∧p_pnl<0.05"
            ),
            "features": skew_feats,
        })

    # Optional legacy inventory CF from trade log (does not re-enable entry veto)
    legacy = evaluate_inventory_hazard_family(trade_log_path)
    if legacy and not any(r["family"] == "ML_FAMILY_INVENTORY_HAZARD" for r in results):
        results.append(legacy)

    lut_path = distill_policy_lut(
        hazard_clf=hazard_clf,
        skew_reg=skew_reg,
        hazard_features=hazard_feats if hazard_clf else [],
        skew_features=skew_feats if skew_reg else [],
        train_df=train_df,
        out_path=LUT_PATH,
    )

    for res in results:
        fam_code = res["family"].replace("ML_FAMILY_", "")
        hyp_id = f"ML_{fam_code}_{ts_tag}"
        res["hypothesis_id"] = hyp_id
        stdout_hash = hashlib.sha256(
            f"{hyp_id}_{res['verdict']}_{res['oos_n']}_{res['net_delta_bp']}".encode("utf-8")
        ).hexdigest()[:8]
        res["stdout_sha256"] = stdout_hash
        conds = res.get("conditions", [])
        ledger_record = {
            "ts_jst": now_jst.isoformat(),
            "hypothesis_id": hyp_id,
            "family": res["family"],
            "features": res.get("features") or list(dict.fromkeys(c["feature"] for c in conds)),
            "features_used_n": len(res.get("features") or conds),
            "n_oos": res["oos_n"],
            "oos_n": res["oos_n"],
            "p_value": res["p_value"],
            "net_delta_bp": round(float(res["net_delta_bp"]), 4),
            "leave_top3_net_bp": round(float(res.get("leave_top3_net_bp") or 0.0), 4),
            "PF": round(float(res.get("PF") or 0.0), 4),
            "verdict": res["verdict"],
            "condition": conds[0] if conds else {},
            "conditions": conds,
            "note": res.get("note", ""),
            "stdout_sha256": stdout_hash,
            "lut_path": str(lut_path),
            "entry_veto_enabled": False,
        }
        _append_ledger(target_ledger, ledger_record)
        if res["verdict"] == "PASS":
            update_rule_catalog_if_pass(target_catalog, hyp_id, conds, res["family"])

    return results


run_training_pipeline = run_training_pipeline_v2


def main() -> None:
    parser = argparse.ArgumentParser(description="Agy ML trainer v3 (Hazard+Skew)")
    parser.add_argument("--data-path", type=str, default=None)
    parser.add_argument("--ledger-path", type=str, default=None)
    parser.add_argument("--catalog-path", type=str, default=None)
    parser.add_argument("--trade-log-path", type=str, default=None)
    args = parser.parse_args()
    assert (
        WIRE == "NO"
        and ENFORCE == 0
        and LIVE == "OFF"
        and AUTO_APPLY_LIVE is False
    ), "GOVERNANCE_VIOLATION"
    print(f"[GOVERNANCE] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}")
    print("[POLICY] ENTRY_VETO_ENABLED=False targets=InventoryHazard,ReservationSkew")
    results = run_training_pipeline_v2(
        data_path=args.data_path,
        ledger_path=args.ledger_path,
        catalog_path=args.catalog_path,
        trade_log_path=args.trade_log_path,
    )
    for res in results:
        cond_str = " AND ".join(
            f"{c['feature']} {c['op']} {c['threshold']}" for c in res.get("conditions", [])
        )
        print(
            f"[ML_FAMILY_RESULT] Family={res['family']} "
            f"Hypothesis={res['hypothesis_id']} "
            f"Conditions=[{cond_str}] "
            f"OOS_N={res['oos_n']} NetDelta={res['net_delta_bp']:+.2f}bp "
            f"p_val={res['p_value']:.4e} Verdict={res['verdict']} "
            f"SHA256={res['stdout_sha256']}"
        )


if __name__ == "__main__":
    main()
