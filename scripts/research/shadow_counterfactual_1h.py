#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SHADOW 1h counterfactual Saved-bp on UNIFIED Dryrun fills (observe-only).

Entry-veto rules: block fills whose entry-time features fire →
  blocked_actual_pnl_bp = sum(ret_bp), saved_bp = -blocked_actual_pnl_bp,
  bad_skip_count = #{blocked | ret_bp > 0}.

InventoryHazard: early-exit CF at virtual_exit_bp=-2.0 on triggered fills →
  saved_bp = sum(virtual_exit_bp - ret_bp), bad_skip = #{delta < 0}.

Governance: LIVE=OFF / WIRE=NO / ENFORCE=0 / AUTO_APPLY_LIVE=False.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

VENV_SITE = ROOT / "venv" / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
if VENV_SITE.exists() and str(VENV_SITE) not in sys.path:
    sys.path.insert(0, str(VENV_SITE))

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
DEFAULT_LEDGER = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
DEFAULT_RULES = ROOT / "data" / "config" / "active_shadow_rules.json"
LIVE_OB_ROOT = ROOT / "data" / "parquet" / "orderbook_micro"

# Trade-native aliases used by InventoryHazard family
TRADE_FEATURE_ALIASES = {
    "hold_sec": "hold_s",
    "drawdown_bp": "mae_bp",
    "mfe_recovery_bp": "mfe_bp",  # legacy catalog name
    "recovery_bp": "mfe_bp",
}

INVENTORY_PREFIXES = ("ML_INVENTORY_HAZARD",)
# Touch/virtual exit level before forced-cross slip (liveparity-aligned)
VIRTUAL_EXIT_BP = -2.0
try:
    from scripts.research.ml_auto_trainer import FORCE_CROSS_SLIP_BP as _FORCE_CROSS
except Exception:
    _FORCE_CROSS = -1.5
FORCE_CROSS_SLIP_BP = float(_FORCE_CROSS)
REQUIRED_SIM_MODEL = "liveparity_v1"
REQUIRED_SIM_MODEL_VERSION = "live282_v2_strict"


def _parse_ts(v: Any) -> Optional[datetime]:
    if v is None:
        return None
    try:
        dt = datetime.fromisoformat(str(v))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=JST)
        return dt.astimezone(JST)
    except Exception:
        return None


def load_unified_trades_window(
    ledger_path: Path,
    hour_start: datetime,
    hour_end: datetime,
) -> pd.DataFrame:
    """Load UNIFIED fills with exit/time in [hour_start, hour_end)."""
    rows: List[Dict[str, Any]] = []
    if not ledger_path.exists():
        return pd.DataFrame()
    with ledger_path.open("r", encoding="utf-8", errors="replace") as f:
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(0, size - 12 * 1024 * 1024))
        if size > 12 * 1024 * 1024:
            f.readline()
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get("sim_model") != REQUIRED_SIM_MODEL:
                continue
            if r.get("sim_model_version") != REQUIRED_SIM_MODEL_VERSION:
                continue
            dt = _parse_ts(r.get("exit_time") or r.get("time"))
            if dt is None or dt < hour_start or dt >= hour_end:
                continue
            rows.append(r)
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    df["exit_dt"] = [
        _parse_ts(r.get("exit_time") or r.get("time")) for r in rows
    ]
    df["entry_dt"] = [_parse_ts(r.get("entry_time") or r.get("time")) for r in rows]
    df["ret_bp"] = pd.to_numeric(df.get("ret_bp"), errors="coerce").fillna(0.0)
    df["hold_s"] = pd.to_numeric(df.get("hold_s"), errors="coerce").fillna(0.0)
    df["mae_bp"] = pd.to_numeric(df.get("mae_bp"), errors="coerce").fillna(0.0)
    df["mfe_bp"] = pd.to_numeric(df.get("mfe_bp"), errors="coerce").fillna(0.0)
    df["hold_sec"] = df["hold_s"]
    df["drawdown_bp"] = df["mae_bp"]
    df["mfe_recovery_bp"] = df["mfe_bp"]
    return df.reset_index(drop=True)


def enrich_entry_book_features(df: pd.DataFrame) -> pd.DataFrame:
    """ASOF-join entry-time orderbook features (DuckDB threads=1)."""
    if df.empty or "entry_dt" not in df.columns:
        return df
    entry_ms = []
    for dt in df["entry_dt"]:
        if dt is None or pd.isna(dt):
            entry_ms.append(None)
        else:
            entry_ms.append(int(pd.Timestamp(dt).timestamp() * 1000))
    df = df.copy()
    df["entry_ms"] = entry_ms
    valid = df["entry_ms"].notna()
    if not valid.any():
        return df

    tmin = int(df.loc[valid, "entry_ms"].min()) - 5_000
    tmax = int(df.loc[valid, "entry_ms"].max()) + 1_000
    # Partitions are labeled by feeder roll date; overnight bars may live in day-1.
    center = datetime.fromtimestamp(tmax / 1000.0, tz=JST)
    days = {
        (center - timedelta(days=1)).strftime("%Y-%m-%d"),
        center.strftime("%Y-%m-%d"),
        (center + timedelta(days=1)).strftime("%Y-%m-%d"),
        datetime.fromtimestamp(tmin / 1000.0, tz=JST).strftime("%Y-%m-%d"),
    }
    globs = []
    for d in sorted(days):
        p = LIVE_OB_ROOT / f"date={d}"
        if p.exists():
            globs.append(str(p / "*.parquet"))
    if not globs:
        return df

    try:
        import duckdb
    except ImportError:
        return df

    con = duckdb.connect()
    con.execute("SET threads TO 1")
    con.execute("SET memory_limit='1GB'")
    union = ", ".join(f"'{g}'" for g in globs)
    q = f"""
    WITH raw AS (
      SELECT
        CAST(timestamp AS BIGINT) AS ts,
        CAST(mid_price AS DOUBLE) AS mid_price,
        CAST(best_bid AS DOUBLE) AS best_bid,
        CAST(best_ask AS DOUBLE) AS best_ask,
        CAST(imbalance AS DOUBLE) AS imbalance,
        CAST(bid_depth_1 AS DOUBLE) AS bid_depth_1,
        CAST(ask_depth_1 AS DOUBLE) AS ask_depth_1,
        CAST(total_bid_depth AS DOUBLE) AS total_bid_depth,
        CAST(total_ask_depth AS DOUBLE) AS total_ask_depth,
        CAST(cancel_rate AS DOUBLE) AS cancel_rate,
        CAST(taker_aggressiveness AS DOUBLE) AS taker_aggressiveness
      FROM read_parquet([{union}], union_by_name=true)
      WHERE timestamp >= {tmin} AND timestamp <= {tmax}
    ),
    feat AS (
      SELECT
        ts,
        mid_price,
        ((best_ask - best_bid) / NULLIF(mid_price, 0)) * 10000.0 AS spread_bp,
        imbalance AS wobi_l1,
        ln((total_bid_depth + 1e-6) / (total_ask_depth + 1e-6)) AS log_depth_ratio_l5,
        cancel_rate,
        taker_aggressiveness,
        bid_depth_1,
        ask_depth_1,
        lag(mid_price, 1) OVER (ORDER BY ts) AS mid_lag,
        lag(ts, 1) OVER (ORDER BY ts) AS ts_lag,
        lag(bid_depth_1, 1) OVER (ORDER BY ts) AS bid_d_lag,
        lag(imbalance, 1) OVER (ORDER BY ts) AS wobi_lag
      FROM raw
    ),
    feat2 AS (
      SELECT
        ts,
        spread_bp,
        wobi_l1,
        log_depth_ratio_l5,
        cancel_rate,
        taker_aggressiveness,
        CASE
          WHEN ts_lag IS NOT NULL AND (ts - ts_lag) BETWEEN 1 AND 2000 AND mid_lag > 0
          THEN ((mid_price / mid_lag) - 1.0) * 10000.0
          ELSE 0.0
        END AS ret_past_1s_bp,
        CASE
          WHEN bid_d_lag IS NOT NULL AND bid_d_lag > 1e-9
          THEN (bid_depth_1 / bid_d_lag) - 1.0
          ELSE 0.0
        END AS bid_depth_decay_1s,
        CASE
          WHEN wobi_lag IS NOT NULL THEN wobi_l1 - wobi_lag
          ELSE 0.0
        END AS wobi_velocity_1s
      FROM feat
    )
    SELECT * FROM feat2 ORDER BY ts
    """
    try:
        book = con.execute(q).df()
    except Exception:
        return df
    if book is None or book.empty:
        return df

    # Proxy adverse_score 0-100 from entry-time toxicity (explicitly a proxy)
    book["adverse_score"] = (
        35.0 * np.clip(book["cancel_rate"].astype(float) * 5.0, 0, 2.0)
        + 35.0 * np.clip((-book["bid_depth_decay_1s"].astype(float)) * 5.0, 0, 2.0)
        + 30.0 * np.clip(np.abs(book["wobi_velocity_1s"].astype(float)) * 20.0, 0, 2.0)
    )
    book["adverse_score"] = book["adverse_score"].clip(0, 100)
    book["capture_rate_pct"] = 50.0  # unused unless condition present

    trades = df.loc[valid, ["entry_ms"]].copy().reset_index()
    trades = trades.rename(columns={"index": "orig_idx"})
    trades = trades.sort_values("entry_ms")
    book = book.sort_values("ts")
    merged = pd.merge_asof(
        trades,
        book,
        left_on="entry_ms",
        right_on="ts",
        direction="backward",
        tolerance=3000,
    )
    feat_cols = [
        "spread_bp",
        "wobi_l1",
        "log_depth_ratio_l5",
        "ret_past_1s_bp",
        "bid_depth_decay_1s",
        "wobi_velocity_1s",
        "cancel_rate",
        "taker_aggressiveness",
        "adverse_score",
        "capture_rate_pct",
    ]
    for c in feat_cols:
        if c not in df.columns:
            df[c] = np.nan
        if c in merged.columns:
            df.loc[merged["orig_idx"].values, c] = merged[c].values
    return df


def _apply_op(vals: pd.Series, op: str, thr: float) -> pd.Series:
    if op == ">":
        return vals > thr
    if op == ">=":
        return vals >= thr
    if op == "<":
        return vals < thr
    if op == "<=":
        return vals <= thr
    if op == "==":
        return np.isclose(vals.astype(float), thr)
    if op == "!=":
        return ~np.isclose(vals.astype(float), thr)
    return pd.Series(False, index=vals.index)


def conditions_mask(df: pd.DataFrame, conditions: Sequence[Dict[str, Any]]) -> Tuple[pd.Series, List[str]]:
    """AND-combine conditions; return mask and missing feature names."""
    missing: List[str] = []
    if df.empty or not conditions:
        return pd.Series(False, index=df.index), missing
    mask = pd.Series(True, index=df.index)
    for cond in conditions:
        feat = str(cond.get("feature") or "")
        op = str(cond.get("op") or "")
        thr = float(cond.get("threshold"))
        col = TRADE_FEATURE_ALIASES.get(feat, feat)
        if col not in df.columns:
            missing.append(feat)
            mask &= False
            continue
        vals = pd.to_numeric(df[col], errors="coerce")
        if vals.isna().all():
            missing.append(feat)
            mask &= False
            continue
        mask &= _apply_op(vals.fillna(np.nan), op, thr) & vals.notna()
    return mask.fillna(False), missing


def is_inventory_rule(rule_id: str) -> bool:
    rid = str(rule_id or "")
    return any(rid.startswith(p) for p in INVENTORY_PREFIXES) or "INVENTORY_HAZARD" in rid


def attach_p_hardstop_from_lut(df: pd.DataFrame) -> pd.DataFrame:
    """Derive InventoryHazard p_hardstop + continuation_ev_bp via distilled LUT.

    SHADOW rules may condition on ``p_hardstop`` / ContEV which are not stored on
    the unified ledger; compute the same way as MLB hot-path.
    ContEV = (1-p)*E_recover - p*E_tail with E_tail=3.5bp (liveparity cross).
    """
    if df.empty:
        return df
    out = df.copy()
    # Ensure trade-native aliases exist
    if "hold_sec" not in out.columns and "hold_s" in out.columns:
        out["hold_sec"] = pd.to_numeric(out["hold_s"], errors="coerce").fillna(0.0)
    if "drawdown_bp" not in out.columns and "mae_bp" in out.columns:
        out["drawdown_bp"] = pd.to_numeric(out["mae_bp"], errors="coerce").fillna(0.0)
    if "mfe_recovery_bp" not in out.columns and "mfe_bp" in out.columns:
        out["mfe_recovery_bp"] = pd.to_numeric(out["mfe_bp"], errors="coerce").fillna(0.0)

    try:
        from antigravity.quant_pipeline.distilled_policy import (
            continuation_ev_bp,
            get_policy_lut,
        )

        lut = get_policy_lut()
    except Exception:
        out["p_hardstop"] = 0.0
        out["continuation_ev_bp"] = 0.0
        return out

    holds = pd.to_numeric(out.get("hold_sec"), errors="coerce").fillna(0.0).astype(float)
    dds = pd.to_numeric(out.get("drawdown_bp"), errors="coerce").fillna(0.0).astype(float)
    mfes = pd.to_numeric(out.get("mfe_recovery_bp"), errors="coerce").fillna(0.0).astype(float)
    ps: List[float] = []
    cevs: List[float] = []
    for h, d, m in zip(holds.tolist(), dds.tolist(), mfes.tolist()):
        dd = abs(float(d)) if float(d) < 0 else float(d)
        try:
            p = float(lut.inventory_hazard_p(float(h), dd, float(m)))
        except Exception:
            p = 0.0
        cev = float(continuation_ev_bp(p, max(0.0, float(m))))
        if not np.isfinite(cev):
            cev = 0.0
        ps.append(p)
        cevs.append(cev)
    out["p_hardstop"] = ps
    out["continuation_ev_bp"] = cevs
    # NaN/Inf must be zero after attach
    out["p_hardstop"] = pd.to_numeric(out["p_hardstop"], errors="coerce").replace(
        [np.inf, -np.inf], np.nan
    ).fillna(0.0)
    out["continuation_ev_bp"] = pd.to_numeric(
        out["continuation_ev_bp"], errors="coerce"
    ).replace([np.inf, -np.inf], np.nan).fillna(0.0)
    return out


def _load_entry_regime_table() -> Dict[str, Any]:
    path = ROOT / "data" / "config" / "entry_regime_tag_lut.json"
    if not path.exists():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        return doc.get("table") or {}
    except Exception:
        return {}


def _entry_regime_tag_row(row: pd.Series, table: Dict[str, Any]) -> str:
    """POST-time cell → regime tag. Never vetoes entry."""
    try:
        from scripts.research.entry_ev_observer import (
            book_support_bin,
            cell_key,
            flow_stability_bin,
            spread_bin,
        )
    except Exception:
        return "NEUTRAL"
    spread = float(row.get("spread_bp") or 0.0)
    wobi = float(row.get("wobi_l1") or row.get("imbalance") or 0.0)
    ofi1 = float(row.get("ofi_1s") or row.get("wobi_velocity_1s") or 0.0)
    ofi5 = float(row.get("ofi_5s") or row.get("ret_past_1s_bp") or 0.0)
    replen = float(row.get("book_replenish_ratio") or 0.5)
    side = str(row.get("side") or "BUY")
    ck = cell_key(
        spread_bin(spread),
        flow_stability_bin(ofi1, ofi5),
        book_support_bin(wobi, replen, side),
    )
    return str((table.get(ck) or {}).get("regime_tag") or "NEUTRAL")


def eval_entry_aware_ih_cf(
    df: pd.DataFrame,
    *,
    virtual_exit_bp: float = VIRTUAL_EXIT_BP,
) -> Dict[str, Any]:
    """Entry-Aware IH exit CF — entry Skip_N=0; per-trade regime thresholds."""
    from antigravity.quant_pipeline.distilled_policy import (
        decide_ih_exit_mode_for_regime,
        get_policy_lut,
    )

    work = attach_p_hardstop_from_lut(df)
    window_total = float(work["ret_bp"].sum()) if len(work) else 0.0
    empty = {
        "family": "EXIT_HAZARD",
        "rule_variant": "ENTRY_AWARE",
        "triggered_count": 0,
        "blocked_count": 0,
        "blocked_actual_pnl_bp": 0.0,
        "saved_bp": 0.0,
        "remaining_net_bp": round(window_total, 4),
        "window_total_pnl_bp": round(window_total, 4),
        "bad_skip_count": 0,
        "missing_features": [],
        "coverage_n": int(len(work)),
        "trig_cross": 0,
        "trig_maker": 0,
        "entry_skip_n": 0,
        "virtual_exit_bp": virtual_exit_bp,
    }
    if work.empty:
        return empty

    table = _load_entry_regime_table()
    lut = get_policy_lut()
    exit_cross = float(virtual_exit_bp) + float(FORCE_CROSS_SLIP_BP)
    exit_maker = float(virtual_exit_bp)
    saved = 0.0
    bad = 0
    actual_sum = 0.0
    n_cross = n_maker = 0
    holds = pd.to_numeric(work.get("hold_sec", work.get("hold_s")), errors="coerce").fillna(0.0)
    dds = pd.to_numeric(work.get("drawdown_bp"), errors="coerce").fillna(0.0)
    mfes = pd.to_numeric(work.get("mfe_recovery_bp"), errors="coerce").fillna(0.0)

    for idx in work.index:
        tag = _entry_regime_tag_row(work.loc[idx], table)
        mode, _p, _cev = decide_ih_exit_mode_for_regime(
            float(holds.at[idx]),
            float(abs(dds.at[idx])),
            float(mfes.at[idx]),
            entry_regime_tag=tag,
            lut=lut,
        )
        if mode not in ("CROSS", "MAKER"):
            continue
        actual = float(work.at[idx, "ret_bp"])
        actual_sum += actual
        if mode == "CROSS":
            n_cross += 1
            eff = exit_cross
        else:
            n_maker += 1
            eff = exit_maker
        delta = eff - actual
        saved += delta
        if delta < 0:
            bad += 1

    trig = n_cross + n_maker
    remaining = float(window_total + saved)
    return {
        "family": "EXIT_HAZARD",
        "rule_variant": "ENTRY_AWARE",
        "triggered_count": trig,
        "blocked_count": trig,
        "blocked_actual_pnl_bp": round(actual_sum, 4),
        "saved_bp": round(saved, 4),
        "remaining_net_bp": round(remaining, 4),
        "window_total_pnl_bp": round(window_total, 4),
        "bad_skip_count": bad,
        "missing_features": [],
        "coverage_n": int(len(work)),
        "trig_cross": n_cross,
        "trig_maker": n_maker,
        "entry_skip_n": 0,
        "virtual_exit_bp": virtual_exit_bp,
        "force_cross_slip_bp": float(FORCE_CROSS_SLIP_BP),
        "effective_exit_cross_bp": exit_cross,
        "effective_exit_maker_bp": exit_maker,
    }


def eval_inventory_hazard_cf_tiered(
    df: pd.DataFrame,
    *,
    mode: str,
    p_threshold: float = 0.65,
    virtual_exit_bp: float = VIRTUAL_EXIT_BP,
) -> Dict[str, Any]:
    """Phase B dual CF.

    mode=``P_ONLY``: hold>=10 AND p>=threshold → CROSS friction (virtual+force_cross)
    mode=``CONTEV_OR_P``: hard same as P_ONLY; soft = hold>=10 AND p<thr AND ContEV<0
      → MAKER friction (virtual only, no FORCE_CROSS)
    """
    work = attach_p_hardstop_from_lut(df)
    window_total = float(work["ret_bp"].sum()) if len(work) else 0.0
    if work.empty:
        return {
            "family": "EXIT_HAZARD",
            "rule_variant": mode,
            "triggered_count": 0,
            "blocked_count": 0,
            "blocked_actual_pnl_bp": 0.0,
            "saved_bp": 0.0,
            "remaining_net_bp": 0.0,
            "window_total_pnl_bp": 0.0,
            "bad_skip_count": 0,
            "missing_features": [],
            "coverage_n": 0,
            "trig_cross": 0,
            "trig_maker": 0,
        }

    hold = pd.to_numeric(work.get("hold_sec", work.get("hold_s")), errors="coerce").fillna(0.0)
    p = pd.to_numeric(work["p_hardstop"], errors="coerce").fillna(0.0)
    cev = pd.to_numeric(work["continuation_ev_bp"], errors="coerce").fillna(0.0)
    hard = (hold >= 10.0) & (p >= float(p_threshold))
    soft = (hold >= 10.0) & (p < float(p_threshold)) & (cev < 0.0)
    if mode == "P_ONLY":
        soft = pd.Series(False, index=work.index)
    elif mode != "CONTEV_OR_P":
        raise ValueError(f"unknown mode={mode}")

    exit_cross = float(virtual_exit_bp) + float(FORCE_CROSS_SLIP_BP)
    exit_maker = float(virtual_exit_bp)  # passive touch; no force-cross

    saved = 0.0
    bad = 0
    actual_sum = 0.0
    n_cross = int(hard.sum())
    n_maker = int(soft.sum())
    for idx in work.index[hard | soft]:
        actual = float(work.at[idx, "ret_bp"])
        actual_sum += actual
        eff = exit_cross if bool(hard.at[idx]) else exit_maker
        delta = eff - actual
        saved += delta
        if delta < 0:
            bad += 1
    trig = n_cross + n_maker
    remaining = float(window_total + saved)
    return {
        "family": "EXIT_HAZARD",
        "rule_variant": mode,
        "triggered_count": trig,
        "blocked_count": trig,
        "blocked_actual_pnl_bp": round(actual_sum, 4),
        "saved_bp": round(saved, 4),
        "remaining_net_bp": round(remaining, 4),
        "window_total_pnl_bp": round(window_total, 4),
        "bad_skip_count": bad,
        "missing_features": [],
        "coverage_n": int(len(work)),
        "trig_cross": n_cross,
        "trig_maker": n_maker,
        "virtual_exit_bp": virtual_exit_bp,
        "force_cross_slip_bp": float(FORCE_CROSS_SLIP_BP),
        "effective_exit_cross_bp": exit_cross,
        "effective_exit_maker_bp": exit_maker,
        "p_threshold": float(p_threshold),
    }


def eval_entry_veto_cf(df: pd.DataFrame, conditions: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    mask, missing = conditions_mask(df, conditions)
    blocked = df.loc[mask]
    blocked_n = int(len(blocked))
    blocked_pnl = float(blocked["ret_bp"].sum()) if blocked_n else 0.0
    saved = float(-blocked_pnl)
    bad_skip = int((blocked["ret_bp"] > 0).sum()) if blocked_n else 0
    window_total = float(df["ret_bp"].sum()) if len(df) else 0.0
    # Remaining = trades kept after veto (= window total − blocked actual)
    remaining = float(window_total - blocked_pnl)
    return {
        "family": "ENTRY_VETO",
        "triggered_count": blocked_n,
        "blocked_count": blocked_n,
        "blocked_actual_pnl_bp": round(blocked_pnl, 4),
        "saved_bp": round(saved, 4),
        "remaining_net_bp": round(remaining, 4),
        "window_total_pnl_bp": round(window_total, 4),
        "bad_skip_count": bad_skip,
        "missing_features": missing,
        "coverage_n": int(len(df)),
    }


def eval_inventory_hazard_cf(
    df: pd.DataFrame,
    conditions: Sequence[Dict[str, Any]],
    virtual_exit_bp: float = VIRTUAL_EXIT_BP,
) -> Dict[str, Any]:
    mask, missing = conditions_mask(df, conditions)
    hit = df.loc[mask]
    trig = int(len(hit))
    window_total = float(df["ret_bp"].sum()) if len(df) else 0.0
    if trig == 0:
        return {
            "family": "EXIT_HAZARD",
            "triggered_count": 0,
            "blocked_count": 0,
            "blocked_actual_pnl_bp": 0.0,
            "saved_bp": 0.0,
            "remaining_net_bp": round(window_total, 4),
            "window_total_pnl_bp": round(window_total, 4),
            "bad_skip_count": 0,
            "missing_features": missing,
            "coverage_n": int(len(df)),
            "virtual_exit_bp": virtual_exit_bp,
        }
    actual = hit["ret_bp"].astype(float).values
    # Virtual exit at touch/virtual level PLUS forced-cross slip (-1.5bp)
    exit_eff = float(virtual_exit_bp) + float(FORCE_CROSS_SLIP_BP)
    deltas = exit_eff - actual
    saved = float(np.sum(deltas))
    bad_skip = int(np.sum(deltas < 0))
    # Remaining = non-hit actual + effective virtual exits on hits
    remaining = float(window_total + saved)
    return {
        "family": "EXIT_HAZARD",
        "triggered_count": trig,
        "blocked_count": trig,
        "blocked_actual_pnl_bp": round(float(np.sum(actual)), 4),
        "saved_bp": round(saved, 4),
        "remaining_net_bp": round(remaining, 4),
        "window_total_pnl_bp": round(window_total, 4),
        "bad_skip_count": bad_skip,
        "missing_features": missing,
        "coverage_n": int(len(df)),
        "virtual_exit_bp": virtual_exit_bp,
        "force_cross_slip_bp": float(FORCE_CROSS_SLIP_BP),
        "effective_exit_bp": exit_eff,
    }


def evaluate_rule_on_window(
    rule: Dict[str, Any],
    df: pd.DataFrame,
) -> Dict[str, Any]:
    assert LIVE == "OFF" and WIRE == "NO" and ENFORCE == 0 and AUTO_APPLY_LIVE is False
    rid = str(rule.get("rule_id") or "?")
    conds = rule.get("conditions") or []
    if not isinstance(conds, list):
        conds = []
    if is_inventory_rule(rid):
        needs_p = any(str(c.get("feature") or "") == "p_hardstop" for c in conds)
        work = attach_p_hardstop_from_lut(df) if needs_p else df
        metrics = eval_inventory_hazard_cf(work, conds)
        # Annotate hit-group mean p / ContEV for SoT eval log
        try:
            from antigravity.quant_pipeline.distilled_policy import continuation_ev_bp

            mask, _ = conditions_mask(work, conds)
            hit = work.loc[mask] if mask is not None and len(work) else work.iloc[0:0]
            if len(hit) and "p_hardstop" in hit.columns:
                ps = hit["p_hardstop"].astype(float)
                metrics["mean_p_hardstop_hit"] = round(float(ps.mean()), 6)
                mfe = hit["mfe_bp"].astype(float) if "mfe_bp" in hit.columns else None
                if mfe is not None:
                    cevs = [
                        continuation_ev_bp(float(p), float(max(0.0, m)))
                        for p, m in zip(ps.tolist(), mfe.tolist())
                    ]
                    metrics["mean_continuation_ev_bp_hit"] = round(float(np.mean(cevs)), 6)
                else:
                    metrics["mean_continuation_ev_bp_hit"] = None
            else:
                metrics["mean_p_hardstop_hit"] = None
                metrics["mean_continuation_ev_bp_hit"] = None
        except Exception:
            metrics["mean_p_hardstop_hit"] = None
            metrics["mean_continuation_ev_bp_hit"] = None
    else:
        metrics = eval_entry_veto_cf(df, conds)
    return {
        "rule_id": rid,
        **metrics,
    }


def format_cf_line(alias: str, rule_id: str, metrics: Dict[str, Any]) -> str:
    """SoT line: Trig + Saved_bp + Remaining Net + BadSkip% (Saved alone forbidden).

    Window spec (see docs/shadow_sot_spec.md):
      UNIFIED_CF = hour-aligned [HH:00, HH+1:00) JST
      PegTrail   = rolling offset window (not hour-aligned)
    """
    trig = int(metrics.get("triggered_count") or metrics.get("blocked_count") or 0)
    saved = float(metrics.get("saved_bp") or 0.0)
    remaining = metrics.get("remaining_net_bp")
    if remaining is None:
        # Backward-compatible fallback when caller only supplies saved/window.
        window_total = float(metrics.get("window_total_pnl_bp") or 0.0)
        remaining = window_total + saved
    remaining_f = float(remaining)
    bad = int(metrics.get("bad_skip_count") or 0)
    if trig <= 0:
        bad_pct_s = "0.0% (n=0)"
    else:
        bad_pct_s = f"{(100.0 * bad / trig):.1f}% (n={trig})"
    miss = metrics.get("missing_features") or []
    miss_s = f" feat_gap={','.join(miss)}" if miss else ""
    return (
        f"**{alias}** (`{rule_id}`) 1h UNIFIED_CF: Trig={trig}件 | "
        f"Saved={saved:+.2f}bp | Remaining Net={remaining_f:+.2f}bp | "
        f"BadSkip%={bad_pct_s} (SHADOW observe-only){miss_s} LIVE=OFF"
    )


def _append_cf_eval_log(
    *,
    rule: Dict[str, Any],
    metrics: Dict[str, Any],
    hour_start: datetime,
    hour_end: datetime,
    trades_n: int,
) -> None:
    """Append InventoryHazard / SHADOW CF evaluation to unified_shadow_eval.jsonl."""
    try:
        from scripts.unified.rule_hot_reloader import append_shadow_eval_event
    except Exception:
        return
    rid = str(rule.get("rule_id") or "")
    trig = int(metrics.get("triggered_count") or 0)
    bad = int(metrics.get("bad_skip_count") or 0)
    bad_pct = (100.0 * bad / trig) if trig > 0 else 0.0
    append_shadow_eval_event(
        {
            "event": "SHADOW_CF_1H",
            "rule_id": rid,
            "rule_type": str(rule.get("rule_type") or ""),
            "family": str(metrics.get("family") or rule.get("family") or ""),
            "window_start_jst": hour_start.isoformat(),
            "window_end_jst": hour_end.isoformat(),
            "window_spec": "UNIFIED_CF_hour_aligned",
            "trades_n": int(trades_n),
            "trig": trig,
            "saved_bp": float(metrics.get("saved_bp") or 0.0),
            "remaining_net_bp": float(metrics.get("remaining_net_bp") or 0.0),
            "bad_skip_count": bad,
            "bad_skip_pct": round(bad_pct, 4),
            "p_hardstop_threshold": 0.65 if is_inventory_rule(rid) else None,
            "mean_p_hardstop_hit": metrics.get("mean_p_hardstop_hit"),
            "mean_continuation_ev_bp_hit": metrics.get("mean_continuation_ev_bp_hit"),
            "coverage_n": metrics.get("coverage_n"),
        }
    )


def run_shadow_counterfactual_1h(
    *,
    hour_start: datetime,
    hour_end: datetime,
    ledger_path: Path = DEFAULT_LEDGER,
    rules_path: Path = DEFAULT_RULES,
    enrich_book: bool = True,
) -> Dict[str, Any]:
    """Evaluate all active SHADOW rules on UNIFIED 1h window."""
    assert LIVE == "OFF" and WIRE == "NO" and ENFORCE == 0 and AUTO_APPLY_LIVE is False
    df = load_unified_trades_window(ledger_path, hour_start, hour_end)
    if enrich_book and not df.empty:
        df = enrich_entry_book_features(df)

    rules_doc: Dict[str, Any] = {}
    if rules_path.exists():
        rules_doc = json.loads(rules_path.read_text(encoding="utf-8"))
    active = rules_doc.get("active_rules") or []

    results: List[Dict[str, Any]] = []
    for rule in active:
        metrics = evaluate_rule_on_window(rule, df)
        results.append(metrics)
        _append_cf_eval_log(
            rule=rule if isinstance(rule, dict) else {"rule_id": metrics.get("rule_id")},
            metrics=metrics,
            hour_start=hour_start,
            hour_end=hour_end,
            trades_n=int(len(df)),
        )

    # Phase B: always evaluate P_ONLY vs CONTEV_OR_P on same window
    m_p = eval_inventory_hazard_cf_tiered(df, mode="P_ONLY")
    m_c = eval_inventory_hazard_cf_tiered(df, mode="CONTEV_OR_P")
    m_p = {"rule_id": "Rule_P_ONLY", **m_p}
    m_c = {"rule_id": "Rule_CONTEV_OR_P", **m_c}
    # Entry-Aware Exit CF (observe-only; entry Skip_N=0)
    m_ea = eval_entry_aware_ih_cf(df)
    m_ea = {"rule_id": "Rule_ENTRY_AWARE_IH", **m_ea}
    for m in (m_p, m_c, m_ea):
        _append_cf_eval_log(
            rule={"rule_id": m["rule_id"], "rule_type": "EXIT_HAZARD"},
            metrics=m,
            hour_start=hour_start,
            hour_end=hour_end,
            trades_n=int(len(df)),
        )

    return {
        "window_start_jst": hour_start.isoformat(),
        "window_end_jst": hour_end.isoformat(),
        "window_spec": "UNIFIED_CF_hour_aligned",
        "unified_trades_n": int(len(df)),
        "results": results,
        "ab_variants": {
            "Rule_P_ONLY": m_p,
            "Rule_CONTEV_OR_P": m_c,
            "Rule_ENTRY_AWARE_IH": m_ea,
        },
        "governance_lock": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
    }


if __name__ == "__main__":
    from scripts.research.hourly_rd_digest import hour_aligned_bounds, strategy_display_name

    hs, he = hour_aligned_bounds()
    out = run_shadow_counterfactual_1h(hour_start=hs, hour_end=he)
    print(f"[CF_WINDOW] {out['window_start_jst']} .. {out['window_end_jst']} trades={out['unified_trades_n']}")
    for r in out["results"]:
        print(format_cf_line(strategy_display_name(r["rule_id"]), r["rule_id"], r))
    for key in ("Rule_P_ONLY", "Rule_CONTEV_OR_P", "Rule_ENTRY_AWARE_IH"):
        m = (out.get("ab_variants") or {}).get(key) or {}
        if m:
            print(format_cf_line(key, key, m))
            print(
                f"[CF_AB] {key} trig_cross={m.get('trig_cross')} "
                f"trig_maker={m.get('trig_maker')} "
                f"Remaining Net={float(m.get('remaining_net_bp') or 0):+.2f}bp "
                f"BadSkip={int(m.get('bad_skip_count') or 0)} "
                f"entry_skip_n={int(m.get('entry_skip_n') or 0)}"
            )
