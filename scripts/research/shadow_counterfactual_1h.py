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
    """Derive InventoryHazard p_hardstop via distilled LUT (trade-native hold/dd/mfe).

    SHADOW rules may condition on ``p_hardstop`` which is not stored on the
    unified ledger; compute it the same way as MLB hot-path.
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
        from antigravity.quant_pipeline.distilled_policy import get_policy_lut

        lut = get_policy_lut()
    except Exception:
        out["p_hardstop"] = 0.0
        return out

    holds = pd.to_numeric(out.get("hold_sec"), errors="coerce").fillna(0.0).astype(float)
    dds = pd.to_numeric(out.get("drawdown_bp"), errors="coerce").fillna(0.0).astype(float)
    mfes = pd.to_numeric(out.get("mfe_recovery_bp"), errors="coerce").fillna(0.0).astype(float)
    ps: List[float] = []
    for h, d, m in zip(holds.tolist(), dds.tolist(), mfes.tolist()):
        dd = abs(float(d)) if float(d) < 0 else float(d)
        try:
            ps.append(float(lut.inventory_hazard_p(float(h), dd, float(m))))
        except Exception:
            ps.append(0.0)
    out["p_hardstop"] = ps
    return out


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
    else:
        metrics = eval_entry_veto_cf(df, conds)
    return {
        "rule_id": rid,
        **metrics,
    }


def format_cf_line(alias: str, rule_id: str, metrics: Dict[str, Any]) -> str:
    trig = int(metrics.get("triggered_count") or metrics.get("blocked_count") or 0)
    saved = float(metrics.get("saved_bp") or 0.0)
    remaining = metrics.get("remaining_net_bp")
    if remaining is None:
        # Backward-compatible fallback when caller only supplies saved/window.
        window_total = float(metrics.get("window_total_pnl_bp") or 0.0)
        remaining = window_total + saved
    remaining_f = float(remaining)
    bad = int(metrics.get("bad_skip_count") or 0)
    miss = metrics.get("missing_features") or []
    miss_s = f" feat_gap={','.join(miss)}" if miss else ""
    return (
        f"**{alias}** (`{rule_id}`) 1h UNIFIED_CF: Trig={trig}件 | "
        f"Saved={saved:+.2f}bp | Remaining Net={remaining_f:+.2f}bp | "
        f"BadSkip={bad}件 (SHADOW observe-only){miss_s} LIVE=OFF"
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
        results.append(evaluate_rule_on_window(rule, df))

    return {
        "window_start_jst": hour_start.isoformat(),
        "window_end_jst": hour_end.isoformat(),
        "unified_trades_n": int(len(df)),
        "results": results,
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
