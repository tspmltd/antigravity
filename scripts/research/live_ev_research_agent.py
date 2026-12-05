#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/research/live_ev_research_agent.py — Live EV Research Agent (5th Agent).

Autonomous research agent that continuously mines expected-value (EV > 0, PF > 1.0)
entry and exit conditions strictly on Go LIVE actual trade telemetry and Feature Lake.

Governance Lock:
  WIRE = "NO"
  ENFORCE = 0
  LIVE = "OFF"
  AUTO_APPLY = False
  AUTO_APPLY_LIVE = False
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from scipy import stats

# Governance Safety Assertion (Mandatory under 00_agy_strict_governance)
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

ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_TELEM_PATH = Path(
    "/home/azureuser/gapcore-platform/logs/wobimm4x2-prot/trades_telemetry.jsonl"
)
DEFAULT_FL_DIR = ROOT_DIR / "data" / "feature_lake"
DEFAULT_REPORT_PATH = (
    ROOT_DIR / "data" / "mm_research" / "live_ev_agent" / "latest_ev_research_report.json"
)
DEFAULT_LEDGER_PATH = ROOT_DIR / "data" / "audit" / "experiment_ledger.jsonl"
DEFAULT_GO_FLAG_PATH = ROOT_DIR / "data" / "GO_WOBIMM_LIVE.flag"
DEFAULT_WEBHOOK_URL = (
    "https://discord.com/api/webhooks/1571953699109212260/"
    "e0G63Tce1ttRvdTVYpf6OvxQqWyulx6x9oTFPpXqmgjrXubCdI_OnsU46oicK59B11FR"
)

# Verified Clean Features (No forbidden future-leak prefixes)
CLEAN_INPUT_FEATURES = [
    "cancel_velocity_1s",
    "mid_mom_1s_bp",
    "touch_l1_size",
    "touch_opp_size",
    "spread_bp",
    "tb_200ms",
    "ta_200ms",
    "wobi",
    "ofi",
    "book_replenish_ratio",
    "queue_depletion_rate_bid",
    "queue_depletion_rate_ask",
]

# Exit-slip calibration from Go LIVE trades_telemetry (N=282, 2026-11-19).
# Applied on top of virt/threshold CF so PASS cannot assume slip-free exits.
SLIP_MODEL_VERSION = "live282_v1"
SLIP_CALIBRATION_N = 282
# Mean trigger_to_fill_slip_bp by exit family (negative = adverse to position).
EXIT_SLIP_BP = {
    "early_cut": -1.5804,  # EARLY_CUT n=6
    "ih_hold_dd": -1.2877,  # IH_HAZARD_EXIT n=23
    "asym_trail": -0.0024,  # TRAIL n=10 (near zero; still explicit)
    "combo": 0.0,  # per-component slips applied inside combo path
    "baseline": 0.0,
    "sl_proxy": -1.40,  # SL+hard_stop blended proxy for docs/tests
}
# Default: slip-aware CF on (Plan1). Set False only for legacy A/B compare.
APPLY_EXIT_SLIP_DEFAULT = True


def read_go_live_status(flag_path: Path) -> str:
    """Return GO flag status string: ACTIVE / STOPPED / MISSING / UNKNOWN."""
    if not flag_path.exists():
        return "MISSING"
    txt = flag_path.read_text(encoding="utf-8", errors="replace")
    if "status=ACTIVE" in txt:
        return "ACTIVE"
    if "status=STOPPED" in txt:
        return "STOPPED"
    return "UNKNOWN"


def is_go_live_active(flag_path: Path) -> bool:
    """True only when GO_WOBIMM_LIVE.flag contains status=ACTIVE."""
    return read_go_live_status(flag_path) == "ACTIVE"


def probe_telemetry_fingerprint(telem_path: Path) -> Dict[str, Any]:
    """Lightweight trades_telemetry state: count, last fill ts, file size/mtime."""
    if not telem_path.exists():
        return {
            "exists": False,
            "n_trades": 0,
            "size_bytes": 0,
            "mtime_ns": 0,
            "last_entry_ts_jst": None,
        }
    st = telem_path.stat()
    n_trades = 0
    last_entry_ts_jst: Optional[str] = None
    with telem_path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            n_trades += 1
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            ts = row.get("entry_ts_jst") or row.get("exit_ts_jst")
            if ts:
                last_entry_ts_jst = str(ts)
    return {
        "exists": True,
        "n_trades": int(n_trades),
        "size_bytes": int(st.st_size),
        "mtime_ns": int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))),
        "last_entry_ts_jst": last_entry_ts_jst,
    }


def load_previous_report(report_path: Path) -> Optional[Dict[str, Any]]:
    """Load prior latest_ev_research_report.json if present and valid JSON."""
    if not report_path.exists():
        return None
    try:
        return json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def telemetry_unchanged_vs_report(
    current_fp: Dict[str, Any], previous_report: Optional[Dict[str, Any]]
) -> bool:
    """True when trade count / last fill / file state match the prior report."""
    if not previous_report:
        return False
    prev_fp = previous_report.get("telemetry_fingerprint")
    if isinstance(prev_fp, dict) and prev_fp:
        keys = ("n_trades", "size_bytes", "mtime_ns", "last_entry_ts_jst")
        return all(prev_fp.get(k) == current_fp.get(k) for k in keys)
    # Legacy reports without fingerprint: compare trade count only.
    prev_n = previous_report.get("total_live_trades")
    return (
        prev_n is not None
        and int(prev_n) == int(current_fp.get("n_trades") or 0)
        and int(current_fp.get("n_trades") or 0) > 0
    )


def load_merged_dataset(
    telem_path: Path, fl_dir: Path, tolerance_ms: int = 30000
) -> pd.DataFrame:
    """Load trades_telemetry.jsonl and asof-join primary features from feature_lake."""
    if not telem_path.exists():
        raise FileNotFoundError(f"Telemetry file not found: {telem_path}")

    rows = []
    with telem_path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))

    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows)
    df["entry_ts"] = pd.to_datetime(df["entry_ts_jst"])
    df["entry_epoch_ms"] = df["entry_ts"].map(
        lambda t: int(t.timestamp() * 1000)
    ).astype(np.int64)

    # Sort strictly by entry timestamp for causal integrity
    df = df.sort_values("entry_epoch_ms").reset_index(drop=True)

    # Load matching feature_lake hourly partitions if available
    fl_df = pd.DataFrame()
    if fl_dir.exists():
        hours = pd.date_range(
            df["entry_ts"].min().floor("h"),
            df["entry_ts"].max().ceil("h"),
            freq="h",
        )
        parts = [
            fl_dir / f"date={h.strftime('%Y-%m-%d')}/hour={h.strftime('%H')}.parquet"
            for h in hours
        ]
        valid_parts = [p for p in parts if p.exists()]
        if valid_parts:
            fl_cols = [
                "timestamp",
                "cancel_velocity_qty_1s",
                "cancel_velocity_cnt_1s",
                "book_replenish_ratio",
                "queue_depletion_rate_bid",
                "queue_depletion_rate_ask",
            ]
            frames = []
            for vp in valid_parts:
                try:
                    t = pd.read_parquet(vp, columns=fl_cols)
                    frames.append(t)
                except Exception:
                    pass
            if frames:
                fl_df = (
                    pd.concat(frames, ignore_index=True)
                    .drop_duplicates("timestamp")
                    .sort_values("timestamp")
                )
                fl_df["_join_epoch_ms"] = fl_df["timestamp"].astype(np.int64)

    if not fl_df.empty:
        merged = pd.merge_asof(
            df,
            fl_df.rename(columns={"_join_epoch_ms": "entry_epoch_ms"}).drop(
                columns=["timestamp"], errors="ignore"
            ),
            on="entry_epoch_ms",
            direction="backward",
            tolerance=tolerance_ms,
            suffixes=("", "_fl"),
        )
    else:
        merged = df.copy()
        merged["cancel_velocity_qty_1s"] = np.nan
        merged["book_replenish_ratio"] = np.nan
        merged["queue_depletion_rate_bid"] = np.nan
        merged["queue_depletion_rate_ask"] = np.nan

    # Harmonize clean feature columns
    merged["cv_1s"] = (
        merged["cancel_velocity_qty_1s"]
        .fillna(merged.get("cancel_velocity_1s", 0.0))
        .fillna(0.0)
    )
    merged["side_dir"] = np.where(merged["side"] == "BUY", 1.0, -1.0)
    merged["signed_mid_mom_1s"] = (
        merged["mid_mom_1s_bp"].astype(float) * merged["side_dir"]
    )
    merged["signed_wobi"] = merged["wobi"].astype(float) * merged["side_dir"]
    merged["signed_ofi"] = merged["ofi"].astype(float) * merged["side_dir"]
    merged["flow_aligned"] = np.where(
        merged["side"] == "BUY",
        merged["tb_200ms"].astype(float) >= merged["ta_200ms"].astype(float),
        merged["ta_200ms"].astype(float) >= merged["tb_200ms"].astype(float),
    )
    merged["replenish"] = merged["book_replenish_ratio"].fillna(1.0).astype(float)
    merged["touch_opp_size"] = merged["touch_opp_size"].fillna(0.0).astype(float)
    merged["touch_l1_size"] = merged["touch_l1_size"].fillna(0.0).astype(float)
    merged["spread_bp"] = merged["spread_bp"].fillna(0.0).astype(float)
    merged["hold_sec"] = merged["hold_sec"].fillna(0.0).astype(float)
    merged["mfe_bp"] = merged["mfe_bp"].fillna(0.0).astype(float)
    merged["mae_bp"] = merged["mae_bp"].fillna(0.0).astype(float)
    merged["realized_bp"] = merged["realized_bp"].fillna(0.0).astype(float)
    merged["t_to_mfe_sec"] = merged["t_to_mfe_sec"].fillna(0.0).astype(float)
    merged["t_to_mae_sec"] = merged["t_to_mae_sec"].fillna(0.0).astype(float)

    return merged.sort_values("entry_ts").reset_index(drop=True)


def calc_exit_counterfactual(
    row: pd.Series,
    exit_type: str,
    ec_bp: Optional[float] = None,
    ih_hold: Optional[float] = None,
    ih_dd: Optional[float] = None,
    ih_virt: Optional[float] = None,
    tr_trigger: Optional[float] = None,
    tr_offset: Optional[float] = None,
    apply_exit_slip: bool = APPLY_EXIT_SLIP_DEFAULT,
) -> float:
    """Simulate counterfactual trade PnL based on historical MFE, MAE, and durations.

    When apply_exit_slip=True (default, Plan1), forced-exit virt levels include
    LIVE-calibrated cross/slip penalties so PASS cannot assume slip-free fills.
    """
    orig_pnl = float(row["realized_bp"])
    hold = float(row["hold_sec"])
    mfe = float(row["mfe_bp"])
    mae = float(row["mae_bp"])
    t_mfe = float(row["t_to_mfe_sec"])
    t_mae = float(row["t_to_mae_sec"])

    pnl = orig_pnl
    slip_ec = float(EXIT_SLIP_BP["early_cut"]) if apply_exit_slip else 0.0
    slip_ih = float(EXIT_SLIP_BP["ih_hold_dd"]) if apply_exit_slip else 0.0
    slip_tr = float(EXIT_SLIP_BP["asym_trail"]) if apply_exit_slip else 0.0

    if exit_type == "baseline":
        return pnl

    # Early cut: adverse hits threshold → exit at ec_bp (+ slip when enabled)
    if ec_bp is not None:
        if mae <= ec_bp and (orig_pnl < 0 or t_mae < t_mfe):
            cut = float(ec_bp) + slip_ec
            if apply_exit_slip:
                pnl = cut
            else:
                pnl = max(pnl, float(ec_bp))

    # Inactivity Hold & Drawdown cut
    if ih_hold is not None and ih_dd is not None and ih_virt is not None:
        if hold >= ih_hold and -mae >= ih_dd and mfe <= 0.5:
            virt = float(ih_virt) + slip_ih
            if apply_exit_slip:
                pnl = virt
            else:
                pnl = max(pnl, float(ih_virt))

    # Asymmetric trailing exit: lock in favorable excursion (+ trail slip)
    if tr_trigger is not None and tr_offset is not None:
        if mfe >= tr_trigger and (t_mfe <= t_mae or orig_pnl > 0):
            trail_pnl = mfe - tr_offset + slip_tr
            if trail_pnl > pnl:
                pnl = trail_pnl

    return pnl


def evaluate_sample(
    df_sample: pd.DataFrame,
    entry_filter_fn: Optional[Callable[[pd.Series], bool]],
    exit_type: str,
    exit_params: Dict[str, Any],
    apply_exit_slip: bool = APPLY_EXIT_SLIP_DEFAULT,
) -> Dict[str, Any]:
    """Evaluate strategy candidate metrics on a given sample split."""
    if df_sample.empty:
        return {
            "n": 0,
            "net_bp": 0.0,
            "wins_bp": 0.0,
            "losses_bp": 0.0,
            "pf": 0.0,
            "win_rate": 0.0,
            "mean_bp": 0.0,
            "skipped_n": 0,
            "p_value": 1.0,
            "pnls": np.array([]),
            "apply_exit_slip": bool(apply_exit_slip),
        }

    pnls = []
    skipped = 0
    ec_bp = exit_params.get("ec_bp")
    ih_hold = exit_params.get("ih_hold")
    ih_dd = exit_params.get("ih_dd")
    ih_virt = exit_params.get("ih_virt")
    tr_trigger = exit_params.get("tr_trigger")
    tr_offset = exit_params.get("tr_offset")

    for _, r in df_sample.iterrows():
        if entry_filter_fn is not None and not entry_filter_fn(r):
            skipped += 1
            continue
        sim_pnl = calc_exit_counterfactual(
            r,
            exit_type=exit_type,
            ec_bp=ec_bp,
            ih_hold=ih_hold,
            ih_dd=ih_dd,
            ih_virt=ih_virt,
            tr_trigger=tr_trigger,
            tr_offset=tr_offset,
            apply_exit_slip=apply_exit_slip,
        )
        pnls.append(sim_pnl)

    n = len(pnls)
    if n == 0:
        return {
            "n": 0,
            "net_bp": 0.0,
            "wins_bp": 0.0,
            "losses_bp": 0.0,
            "pf": 0.0,
            "win_rate": 0.0,
            "mean_bp": 0.0,
            "skipped_n": skipped,
            "p_value": 1.0,
            "pnls": np.array([]),
            "apply_exit_slip": bool(apply_exit_slip),
        }

    arr = np.array(pnls, dtype=np.float64)
    wins = float(arr[arr > 0].sum())
    losses = float(-arr[arr < 0].sum())
    net = float(arr.sum())
    pf = wins / losses if losses > 0 else (999.0 if wins > 0 else 0.0)
    win_rate = float((arr > 0).mean())
    mean_bp = float(arr.mean())

    # One-sample t-test for positive expectation
    if n >= 5 and arr.std(ddof=1) > 1e-9:
        t_stat, p_val = stats.ttest_1samp(arr, 0.0)
        p_val = float(p_val)
    else:
        p_val = 1.0

    return {
        "n": n,
        "net_bp": round(net, 4),
        "wins_bp": round(wins, 4),
        "losses_bp": round(losses, 4),
        "pf": round(pf, 4),
        "win_rate": round(win_rate, 4),
        "mean_bp": round(mean_bp, 4),
        "skipped_n": skipped,
        "p_value": round(p_val, 4),
        "pnls": arr,
        "apply_exit_slip": bool(apply_exit_slip),
    }


def define_entry_filters() -> List[Tuple[str, Callable[[pd.Series], bool]]]:
    """Define candidate entry filters using clean orderbook features."""
    return [
        ("PASS_ALL", lambda r: True),
        ("CV1S_LE_1.0", lambda r: float(r["cv_1s"]) <= 1.0),
        ("CV1S_LE_0.5", lambda r: float(r["cv_1s"]) <= 0.5),
        ("CV1S_LE_1.5", lambda r: float(r["cv_1s"]) <= 1.5),
        ("SPREAD_LE_1.5", lambda r: float(r["spread_bp"]) <= 1.5),
        ("SPREAD_LE_1.0", lambda r: float(r["spread_bp"]) <= 1.0),
        ("TOUCH_OPP_LE_0.2", lambda r: float(r["touch_opp_size"]) <= 0.2),
        ("TOUCH_OPP_LE_0.1", lambda r: float(r["touch_opp_size"]) <= 0.1),
        ("TOUCH_L1_GE_0.01", lambda r: float(r["touch_l1_size"]) >= 0.01),
        ("TOUCH_L1_GE_0.02", lambda r: float(r["touch_l1_size"]) >= 0.02),
        ("MOM_ALIGNED", lambda r: float(r["signed_mid_mom_1s"]) >= -0.2),
        ("FLOW_ALIGNED", lambda r: bool(r["flow_aligned"])),
        ("WOBI_ALIGNED", lambda r: float(r["signed_wobi"]) >= 0.0),
        (
            "COMBO_CV_SPREAD",
            lambda r: float(r["cv_1s"]) <= 1.0 and float(r["spread_bp"]) <= 1.5,
        ),
        (
            "COMBO_SPREAD_FLOW",
            lambda r: float(r["spread_bp"]) <= 1.5 and bool(r["flow_aligned"]),
        ),
        (
            "COMBO_CV_FLOW",
            lambda r: float(r["cv_1s"]) <= 1.0 and bool(r["flow_aligned"]),
        ),
        (
            "COMBO_CV_OPP",
            lambda r: float(r["cv_1s"]) <= 1.0 and float(r["touch_opp_size"]) <= 0.2,
        ),
        (
            "COMBO_SPREAD_OPP",
            lambda r: float(r["spread_bp"]) <= 1.5
            and float(r["touch_opp_size"]) <= 0.2,
        ),
        (
            "COMBO_L1_FLOW",
            lambda r: float(r["touch_l1_size"]) >= 0.01 and bool(r["flow_aligned"]),
        ),
        (
            "COMBO_REPLENISH_CV",
            lambda r: float(r["replenish"]) >= 0.8 and float(r["cv_1s"]) <= 1.0,
        ),
    ]


def define_exit_configs() -> List[Tuple[str, str, Dict[str, Any]]]:
    """Define candidate exit configurations."""
    return [
        ("BASELINE", "baseline", {}),
        ("EARLY_CUT_M25", "early_cut", {"ec_bp": -2.5}),
        ("EARLY_CUT_M30", "early_cut", {"ec_bp": -3.0}),
        ("EARLY_CUT_M40", "early_cut", {"ec_bp": -4.0}),
        (
            "IH15_VIRT_M20",
            "ih_hold_dd",
            {"ih_hold": 15.0, "ih_dd": 2.0, "ih_virt": -2.0},
        ),
        (
            "IH10_VIRT_M15",
            "ih_hold_dd",
            {"ih_hold": 10.0, "ih_dd": 1.5, "ih_virt": -1.5},
        ),
        (
            "ASYM_TRAIL_T15_O05",
            "asym_trail",
            {"tr_trigger": 1.5, "tr_offset": 0.5},
        ),
        (
            "ASYM_TRAIL_T20_O05",
            "asym_trail",
            {"tr_trigger": 2.0, "tr_offset": 0.5},
        ),
        (
            "COMBO_EC25_IH15",
            "combo",
            {"ec_bp": -2.5, "ih_hold": 15.0, "ih_dd": 2.0, "ih_virt": -2.0},
        ),
        (
            "COMBO_EC25_TR15",
            "combo",
            {"ec_bp": -2.5, "tr_trigger": 1.5, "tr_offset": 0.5},
        ),
        (
            "COMBO_EC25_IH10_TR15",
            "combo",
            {
                "ec_bp": -2.5,
                "ih_hold": 10.0,
                "ih_dd": 1.5,
                "ih_virt": -1.5,
                "tr_trigger": 1.5,
                "tr_offset": 0.5,
            },
        ),
        (
            "COMBO_EC25_IH15_TR15",
            "combo",
            {
                "ec_bp": -2.5,
                "ih_hold": 15.0,
                "ih_dd": 2.0,
                "ih_virt": -2.0,
                "tr_trigger": 1.5,
                "tr_offset": 0.5,
            },
        ),
        (
            "COMBO_EC30_IH10_TR15",
            "combo",
            {
                "ec_bp": -3.0,
                "ih_hold": 10.0,
                "ih_dd": 1.5,
                "ih_virt": -1.5,
                "tr_trigger": 1.5,
                "tr_offset": 0.5,
            },
        ),
        (
            "COMBO_EC30_TR20",
            "combo",
            {"ec_bp": -3.0, "tr_trigger": 2.0, "tr_offset": 0.5},
        ),
    ]


class LiveEVResearchAgent:
    """Live EV Research Agent (5th Agent)."""

    def __init__(
        self,
        telem_path: Path = DEFAULT_TELEM_PATH,
        fl_dir: Path = DEFAULT_FL_DIR,
        report_path: Path = DEFAULT_REPORT_PATH,
        ledger_path: Path = DEFAULT_LEDGER_PATH,
        webhook_url: str = DEFAULT_WEBHOOK_URL,
        go_flag_path: Path = DEFAULT_GO_FLAG_PATH,
    ) -> None:
        self.agent_name = "LiveEVResearchAgent"
        self.telem_path = Path(telem_path)
        self.fl_dir = Path(fl_dir)
        self.report_path = Path(report_path)
        self.ledger_path = Path(ledger_path)
        self.webhook_url = webhook_url
        self.go_flag_path = Path(go_flag_path)

    def run_cycle(
        self,
        dry_run: bool = False,
        notify_discord: bool = True,
        apply_exit_slip: bool = APPLY_EXIT_SLIP_DEFAULT,
        skip_ledger: bool = False,
    ) -> Dict[str, Any]:
        """Execute one complete research cycle across historical LIVE executions."""
        now_jst = datetime.now(JST).isoformat()

        # 0. Idle gate: LIVE stopped + telemetry unchanged → short Discord, no search/ledger
        telem_fp = probe_telemetry_fingerprint(self.telem_path)
        live_status = read_go_live_status(self.go_flag_path)
        live_active = live_status == "ACTIVE"
        prev_report = load_previous_report(self.report_path)
        if (not live_active) and telemetry_unchanged_vs_report(telem_fp, prev_report):
            n_prev = int(telem_fp.get("n_trades") or 0)
            idle_payload: Dict[str, Any] = {
                "ts_jst": now_jst,
                "agent_name": self.agent_name,
                "verdict": "IDLE_SKIP_NO_NEW_FILLS",
                "reason": "LIVE_STOPPED_AND_TELEMETRY_UNCHANGED",
                "total_live_trades": n_prev,
                "skipped_search": True,
                "skipped_ledger": True,
                "live_flag_status": live_status,
                "telemetry_fingerprint": telem_fp,
                "total_combinations_evaluated": 0,
                "governance": {
                    "WIRE": WIRE,
                    "ENFORCE": ENFORCE,
                    "LIVE": LIVE,
                    "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
                },
            }
            discord_status = "SKIPPED"
            http_code = None
            if (
                notify_discord
                and not dry_run
                and os.environ.get("DISABLE_DISCORD_NOTIFY") != "1"
            ):
                http_code, discord_status = self.send_discord_idle_status(n_prev)
            idle_payload["discord_status"] = discord_status
            idle_payload["discord_http_code"] = http_code
            # Preserve prior full report on disk (fingerprint source for next idle cycle).
            return idle_payload

        # 1. Load and merge telemetry
        merged_df = load_merged_dataset(self.telem_path, self.fl_dir)
        total_records = len(merged_df)

        if total_records < 10:
            empty_payload = {
                "ts_jst": now_jst,
                "agent_name": self.agent_name,
                "total_live_trades": total_records,
                "verdict": "NO_POSITIVE_OOS_CANDIDATE",
                "reason": "INSUFFICIENT_DATA",
                "governance": {
                    "WIRE": WIRE,
                    "ENFORCE": ENFORCE,
                    "LIVE": LIVE,
                    "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
                },
            }
            return empty_payload

        # 2. Strict 50/50 Temporal Split
        n_half = total_records // 2
        is_df = merged_df.iloc[:n_half].copy()
        oos_df = merged_df.iloc[n_half:].copy()

        # Assert temporal split integrity (no shuffle, no lookahead)
        assert (
            is_df["entry_ts"].max() < oos_df["entry_ts"].min()
        ), "TEMPORAL_LEAK_DETECTED"

        # 3. Compute Baselines (baseline has no exit rewrite; slip flag inert)
        is_base = evaluate_sample(
            is_df, None, "baseline", {}, apply_exit_slip=apply_exit_slip
        )
        oos_base = evaluate_sample(
            oos_df, None, "baseline", {}, apply_exit_slip=apply_exit_slip
        )

        # 4. Search space evaluation (slip-aware CF when apply_exit_slip=True)
        filters = define_entry_filters()
        exits = define_exit_configs()

        evaluated_candidates = []
        for ef_name, ef_fn in filters:
            for ec_name, ec_type, ec_params in exits:
                is_res = evaluate_sample(
                    is_df, ef_fn, ec_type, ec_params, apply_exit_slip=apply_exit_slip
                )
                oos_res = evaluate_sample(
                    oos_df, ef_fn, ec_type, ec_params, apply_exit_slip=apply_exit_slip
                )

                is_better = (is_res["net_bp"] > is_base["net_bp"]) and (
                    is_res["pf"] > is_base["pf"]
                )
                oos_better = (oos_res["net_bp"] > oos_base["net_bp"]) and (
                    oos_res["pf"] > oos_base["pf"]
                )
                # Plan1: oos_net after slip must be strictly positive for PASS
                oos_ev_positive = (oos_res["net_bp"] > 0) and (oos_res["pf"] > 1.0)
                oos_n_gate = oos_res["n"] >= 30

                # Strict Gate
                if is_better and oos_better and oos_ev_positive and oos_n_gate:
                    c_verdict = "PASS_EV_CANDIDATE"
                else:
                    c_verdict = "NO_POSITIVE_OOS_CANDIDATE"

                is_delta = round(is_res["net_bp"] - is_base["net_bp"], 4)
                oos_delta = round(oos_res["net_bp"] - oos_base["net_bp"], 4)

                evaluated_candidates.append({
                    "entry_filter": ef_name,
                    "exit_config": ec_name,
                    "exit_type": ec_type,
                    "is_n": is_res["n"],
                    "is_net_bp": is_res["net_bp"],
                    "is_pf": is_res["pf"],
                    "is_win_rate": is_res["win_rate"],
                    "is_delta_bp": is_delta,
                    "oos_n": oos_res["n"],
                    "oos_net_bp": oos_res["net_bp"],
                    "oos_pf": oos_res["pf"],
                    "oos_win_rate": oos_res["win_rate"],
                    "oos_delta_bp": oos_delta,
                    "oos_p_value": oos_res["p_value"],
                    "verdict": c_verdict,
                    "apply_exit_slip": bool(apply_exit_slip),
                })

        # 5. Determine Overall Verdict & Best Candidate
        pass_candidates = [
            c for c in evaluated_candidates if c["verdict"] == "PASS_EV_CANDIDATE"
        ]

        if pass_candidates:
            overall_verdict = "PASS_EV_CANDIDATE"
            best_candidate = max(pass_candidates, key=lambda x: x["oos_net_bp"])
        else:
            overall_verdict = "NO_POSITIVE_OOS_CANDIDATE"
            # Pick best candidate with OOS N >= 30 if exists, else max OOS net bp
            valid_n_candidates = [
                c for c in evaluated_candidates if c["oos_n"] >= 30
            ]
            if valid_n_candidates:
                best_candidate = max(
                    valid_n_candidates, key=lambda x: x["oos_net_bp"]
                )
            else:
                best_candidate = max(
                    evaluated_candidates, key=lambda x: x["oos_net_bp"]
                )

        # 6. Build Report Payload
        report_payload = {
            "ts_jst": now_jst,
            "agent_name": self.agent_name,
            "total_live_trades": total_records,
            "live_flag_status": live_status,
            "skipped_search": False,
            "skipped_ledger": bool(dry_run or skip_ledger),
            "telemetry_fingerprint": telem_fp,
            "is_span": {
                "start": str(is_df["entry_ts_jst"].min()),
                "end": str(is_df["entry_ts_jst"].max()),
                "n": len(is_df),
                "baseline_net_bp": is_base["net_bp"],
                "baseline_pf": is_base["pf"],
                "baseline_win_rate": is_base["win_rate"],
            },
            "oos_span": {
                "start": str(oos_df["entry_ts_jst"].min()),
                "end": str(oos_df["entry_ts_jst"].max()),
                "n": len(oos_df),
                "baseline_net_bp": oos_base["net_bp"],
                "baseline_pf": oos_base["pf"],
                "baseline_win_rate": oos_base["win_rate"],
            },
            "verdict": overall_verdict,
            "pass_candidates_count": len(pass_candidates),
            "total_combinations_evaluated": len(evaluated_candidates),
            "best_candidate": best_candidate,
            "top_candidates_oos_net": sorted(
                evaluated_candidates, key=lambda x: x["oos_net_bp"], reverse=True
            )[:5],
            "governance": {
                "WIRE": WIRE,
                "ENFORCE": ENFORCE,
                "LIVE": LIVE,
                "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            },
            "slip_model": {
                "version": SLIP_MODEL_VERSION,
                "calibration_n": SLIP_CALIBRATION_N,
                "apply_exit_slip": bool(apply_exit_slip),
                "exit_slip_bp": dict(EXIT_SLIP_BP),
            },
        }

        # SHA256 of report JSON
        serialized = json.dumps(
            report_payload, sort_keys=True, ensure_ascii=False
        )
        report_sha256 = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
        report_payload["stdout_sha256"] = report_sha256
        report_payload["stdout_sha256_8"] = report_sha256[:8]

        # 7. Save outputs (ledger skipped on dry_run / explicit skip — Plan1 isolation)
        self.save_report(report_payload)
        if not dry_run and not skip_ledger:
            self.record_to_ledger(report_payload, best_candidate)

        # 8. Discord Notification
        discord_status = "SKIPPED"
        http_code = None
        if notify_discord and not dry_run and os.environ.get("DISABLE_DISCORD_NOTIFY") != "1":
            http_code, discord_status = self.send_discord_report(report_payload)
        report_payload["discord_status"] = discord_status
        report_payload["discord_http_code"] = http_code

        return report_payload

    def save_report(self, report: Dict[str, Any]) -> str:
        """Write JSON report to disk."""
        self.report_path.parent.mkdir(parents=True, exist_ok=True)
        content = json.dumps(report, indent=2, ensure_ascii=False) + "\n"
        self.report_path.write_text(content, encoding="utf-8")
        return str(self.report_path)

    def record_to_ledger(
        self, report: Dict[str, Any], best_candidate: Dict[str, Any]
    ) -> None:
        """Append record to experiment_ledger.jsonl (Strict Anti-Fabrication Ledger)."""
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        # Note: If verdict is NO_POSITIVE_OOS_CANDIDATE, record as FAIL or NO_POSITIVE_OOS_CANDIDATE
        # Mandatory: if verdict == "PASS", oos_n >= 30 must hold.
        is_pass = report["verdict"] == "PASS_EV_CANDIDATE"
        ledger_verdict = "PASS" if is_pass else "FAIL"

        entry = {
            "ts_jst": report["ts_jst"],
            "agent_name": self.agent_name,
            "hypothesis_id": (
                f"LIVE_EV_{best_candidate['entry_filter']}_{best_candidate['exit_config']}"
            ),
            "features_used": CLEAN_INPUT_FEATURES,
            "oos_sample_size_n": int(best_candidate["oos_n"]),
            "oos_n": int(best_candidate["oos_n"]),
            "is_net_bp": best_candidate["is_net_bp"],
            "is_pf": best_candidate["is_pf"],
            "oos_net_bp": best_candidate["oos_net_bp"],
            "oos_pf": best_candidate["oos_pf"],
            "net_delta_bp": best_candidate["oos_delta_bp"],
            "p_value": best_candidate["oos_p_value"],
            "stdout_sha256": report["stdout_sha256_8"],
            "verdict": ledger_verdict,
            "gate_verdict": report["verdict"],
        }
        with self.ledger_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def send_discord_idle_status(
        self, n_trades: int
    ) -> Tuple[Optional[int], str]:
        """Short Discord status when LIVE is stopped and fills are unchanged."""
        if not self.webhook_url:
            return None, "NO_WEBHOOK_URL"

        content = (
            f"[Live EV Research Agent] LIVE停止中・新規約定なし"
            f"（前回 N={n_trades}件から変化なし）"
        )
        payload = {"content": content}
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.webhook_url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "Antigravity-LiveEVResearchAgent/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.getcode(), "SUCCESS_IDLE"
        except urllib.error.HTTPError as e:
            return e.code, f"HTTPError_{e.code}"
        except Exception as e:
            return None, f"Exception_{e}"

    def send_discord_report(
        self, report: Dict[str, Any]
    ) -> Tuple[Optional[int], str]:
        """Send embed research report to Discord webhook."""
        if not self.webhook_url:
            return None, "NO_WEBHOOK_URL"

        best = report.get("best_candidate", {})
        verdict = report.get("verdict", "UNKNOWN")
        is_span = report.get("is_span", {})
        oos_span = report.get("oos_span", {})

        color = 3066993 if verdict == "PASS_EV_CANDIDATE" else 15158332

        title = f"🔬 [Live EV Research Agent] 実板EV探索レポート — {verdict}"
        desc = (
            f"**Go LIVE 実約定データ（`trades_telemetry.jsonl`）＋ `feature_lake` 結合分析**\n"
            f"• 標本総数: {report.get('total_live_trades')} trades (時系列50/50分割)\n"
            f"• 探索空間: 全 {report.get('total_combinations_evaluated')} 通り網羅評価\n"
            f"• 判定: **{verdict}** (PASS候補数: {report.get('pass_candidates_count')})\n"
            f"• ガバナンス: `WIRE=NO` `LIVE=OFF` `AUTO_APPLY_LIVE=False`"
        )

        fields = [
            {
                "name": "📊 時系列Baseline（前半 IS / 後半 OOS）",
                "value": (
                    f"• **IS Baseline** (N={is_span.get('n')}): Net={is_span.get('baseline_net_bp')}bp | PF={is_span.get('baseline_pf')} | 勝率={is_span.get('baseline_win_rate'):.1%}\n"
                    f"• **OOS Baseline** (N={oos_span.get('n')}): Net={oos_span.get('baseline_net_bp')}bp | PF={oos_span.get('baseline_pf')} | 勝率={oos_span.get('baseline_win_rate'):.1%}"
                ),
                "inline": False,
            },
            {
                "name": f"🏆 最良評価候補: {best.get('entry_filter')} × {best.get('exit_config')}",
                "value": (
                    f"• **IS 成績**: N={best.get('is_n')} | Net={best.get('is_net_bp')}bp (Δ={best.get('is_delta_bp'):+0.2f}bp) | PF={best.get('is_pf')}\n"
                    f"• **OOS 成績**: N={best.get('oos_n')} | Net={best.get('oos_net_bp')}bp (Δ={best.get('oos_delta_bp'):+0.2f}bp) | PF={best.get('oos_pf')}\n"
                    f"• **OOS 勝率 / p値**: 勝率={best.get('oos_win_rate'):.1%} | p={best.get('oos_p_value')}\n"
                    f"• **判定ステータス**: `{best.get('verdict')}`"
                ),
                "inline": False,
            },
        ]

        top_candidates = report.get("top_candidates_oos_net", [])
        if top_candidates:
            top_lines = []
            for i, c in enumerate(top_candidates[:3], 1):
                top_lines.append(
                    f"{i}. `{c['entry_filter']}` × `{c['exit_config']}`: OOS N={c['oos_n']}, Net={c['oos_net_bp']}bp, PF={c['oos_pf']}"
                )
            fields.append({
                "name": "📈 OOS Net_bp 上位候補一覧",
                "value": "\n".join(top_lines),
                "inline": False,
            })

        embed = {
            "title": title,
            "description": desc,
            "color": color,
            "fields": fields,
            "footer": {
                "text": f"sha256:{report.get('stdout_sha256_8')} | {report.get('ts_jst')}"
            },
        }

        payload = {"embeds": [embed]}
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.webhook_url,
            data=data,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "Antigravity-LiveEVResearchAgent/1.0",
            },
            method="POST",
        )

        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                code = resp.getcode()
                return code, "SUCCESS"
        except urllib.error.HTTPError as e:
            return e.code, f"HTTPError_{e.code}"
        except Exception as e:
            return None, f"Exception_{e}"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Live EV Research Agent (5th Agent)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run evaluation and output report without sending Discord notification",
    )
    parser.add_argument(
        "--notify-discord",
        action="store_true",
        help="Explicitly enable Discord notification",
    )
    parser.add_argument(
        "--telem-path",
        default=str(DEFAULT_TELEM_PATH),
        help="Path to trades_telemetry.jsonl",
    )
    parser.add_argument(
        "--fl-dir",
        default=str(DEFAULT_FL_DIR),
        help="Path to feature_lake directory",
    )
    parser.add_argument(
        "--out-path",
        default=str(DEFAULT_REPORT_PATH),
        help="Path to output JSON report",
    )
    parser.add_argument(
        "--webhook-url",
        default=DEFAULT_WEBHOOK_URL,
        help="Discord Webhook URL",
    )
    parser.add_argument(
        "--apply-exit-slip",
        dest="apply_exit_slip",
        action="store_true",
        default=APPLY_EXIT_SLIP_DEFAULT,
        help="Apply LIVE-calibrated exit slip on counterfactual fills (default: on)",
    )
    parser.add_argument(
        "--no-exit-slip",
        dest="apply_exit_slip",
        action="store_false",
        help="Legacy virt-only CF (no exit slip) for A/B compare",
    )
    parser.add_argument(
        "--skip-ledger",
        action="store_true",
        help="Never append to experiment_ledger.jsonl (Plan1 isolation)",
    )
    parser.add_argument(
        "--go-flag",
        default=str(DEFAULT_GO_FLAG_PATH),
        help="Path to GO_WOBIMM_LIVE.flag",
    )
    args = parser.parse_args()

    agent = LiveEVResearchAgent(
        telem_path=Path(args.telem_path),
        fl_dir=Path(args.fl_dir),
        report_path=Path(args.out_path),
        ledger_path=DEFAULT_LEDGER_PATH,
        webhook_url=args.webhook_url,
        go_flag_path=Path(args.go_flag),
    )

    should_notify = args.notify_discord or (not args.dry_run)
    # dry_run always skips ledger; --skip-ledger forces skip even without dry_run
    skip_ledger = bool(args.skip_ledger or args.dry_run)
    report = agent.run_cycle(
        dry_run=args.dry_run,
        notify_discord=should_notify,
        apply_exit_slip=bool(args.apply_exit_slip),
        skip_ledger=skip_ledger,
    )

    # Fact-Only stdout formatting
    if report.get("verdict") == "IDLE_SKIP_NO_NEW_FILLS":
        print("================================================================================")
        print(" [LIVE EV RESEARCH AGENT] Idle Status (no full search)")
        print("================================================================================")
        print(f" • Timestamp (JST): {report.get('ts_jst')}")
        print(f" • LIVE Flag: {report.get('live_flag_status')}")
        print(f" • Input Trades: {report.get('total_live_trades')} (unchanged)")
        print(f" • Verdict: {report.get('verdict')} ({report.get('reason')})")
        print(f" • Search/Ledger: skipped")
        print(f" • Discord Status: {report.get('discord_status')} (HTTP {report.get('discord_http_code')})")
        print("================================================================================")
        return 0

    best = report.get("best_candidate", {})
    slip = report.get("slip_model", {}) or {}
    print("================================================================================")
    print(" [LIVE EV RESEARCH AGENT] Autonomous Research Cycle Report")
    print("================================================================================")
    print(f" • Timestamp (JST): {report.get('ts_jst')}")
    print(f" • Input Trades: {report.get('total_live_trades')} (IS={report.get('is_span', {}).get('n')}, OOS={report.get('oos_span', {}).get('n')})")
    print(f" • IS Baseline: Net={report.get('is_span', {}).get('baseline_net_bp')} bp | PF={report.get('is_span', {}).get('baseline_pf')}")
    print(f" • OOS Baseline: Net={report.get('oos_span', {}).get('baseline_net_bp')} bp | PF={report.get('oos_span', {}).get('baseline_pf')}")
    print(f" • Tested Combinations: {report.get('total_combinations_evaluated')}")
    print(f" • Slip Model: {slip.get('version')} apply={slip.get('apply_exit_slip')} calib_n={slip.get('calibration_n')}")
    print(f" • Verdict: {report.get('verdict')}")
    print(f" • Best Candidate: {best.get('entry_filter')} × {best.get('exit_config')}")
    print(f"   IS:  N={best.get('is_n')} | Net={best.get('is_net_bp')} bp | PF={best.get('is_pf')}")
    print(f"   OOS: N={best.get('oos_n')} | Net={best.get('oos_net_bp')} bp | PF={best.get('oos_pf')} | WinRate={best.get('oos_win_rate')}")
    print(f" • Report JSON: {args.out_path}")
    print(f" • Ledger Path: {DEFAULT_LEDGER_PATH} (skip_ledger={skip_ledger})")
    print(f" • Stdout SHA256: {report.get('stdout_sha256_8')}")
    print(f" • Discord Status: {report.get('discord_status')} (HTTP {report.get('discord_http_code')})")
    print("================================================================================")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
