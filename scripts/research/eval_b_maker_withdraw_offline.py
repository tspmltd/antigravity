#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Plan B-Maker offline grid — Maker-priority withdraw + tail-guard cross.

Uses LIVE trades_telemetry path stats (MFE/MAE/timings) + liveparity CrossExitSlip
for forced-cross overshoot. WIRE=NO / AUTO_APPLY_LIVE=False.
Does not touch Go, LIVE, Unified DRYRUN, or experiment_ledger.
"""
from __future__ import annotations

import argparse
import itertools
import json
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from antigravity.quant_pipeline.liveparity.cross_exit_slip import CrossExitSlip
from antigravity.quant_pipeline.liveparity.latency_buffer import LatencyBuffer
from antigravity.quant_pipeline.liveparity.toxic_fill_bias import ToxicFillBias
from scripts.research.live_ev_research_agent import load_merged_dataset

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

JST = timezone(timedelta(hours=9))
DEFAULT_TELEM = Path(
    "/home/azureuser/gapcore-platform/logs/wobimm4x2-prot/trades_telemetry.jsonl"
)
DEFAULT_FL = ROOT / "data" / "feature_lake"
DEFAULT_OUT = (
    ROOT
    / "data"
    / "mm_research"
    / "wobimm_b_maker_withdraw"
    / "latest_b_maker_grid.json"
)

# Liveparity forced-cross overshoot (Plan2 calibration)
CROSS_SLIP_BP = -1.5
POST_ACK_SEC = 0.08  # LatencyBuffer post-ack


@dataclass(frozen=True)
class BMakerParams:
    tp_bp: float
    withdraw_sec: float
    tail_bp: float
    maker_flat_bp: float = 0.0  # primary maker withdraw target
    maker_chase_bp: float = -1.0  # secondary chase level before tail
    entry_signed_mom_min: float = -0.5  # Plan B gate


@dataclass
class TradeSim:
    pnl_bp: float
    exit_kind: str  # MAKER_TP | MAKER_WD | MAKER_CHASE | TAIL_CROSS | PATH_END
    maker_ok: bool
    tail_cross: bool


def entry_gate_B(row: pd.Series, mom_min: float) -> bool:
    return float(row.get("signed_mid_mom_1s") or 0.0) >= float(mom_min)


def _path_waypoints(row: pd.Series) -> List[Tuple[float, float]]:
    """Build sorted (t_sec, mark_bp) waypoints from entry→MFE/MAE→exit.

    Linear segments between known extrema. This is still an approximation
    (no L2 book), but it prevents 'mfe>=0 anytime ⇒ free flatten at T'
    when the flatten order is only posted after the mark has already left.
    """
    mfe = float(row["mfe_bp"])
    mae = float(row["mae_bp"])
    t_mfe = max(0.0, float(row["t_to_mfe_sec"]))
    t_mae = max(0.0, float(row["t_to_mae_sec"]))
    realized = float(row["realized_bp"])
    hold = max(float(row["hold_sec"]), max(t_mfe, t_mae, 0.01))

    pts = [(0.0, 0.0), (t_mfe, mfe), (t_mae, mae), (hold, realized)]
    # Dedup times (keep last extreme if identical timestamps)
    by_t: Dict[float, float] = {}
    for t, m in sorted(pts, key=lambda x: x[0]):
        by_t[round(t, 6)] = m
    out = sorted(by_t.items(), key=lambda x: x[0])
    if out[-1][0] < hold:
        out.append((hold, realized))
    return out


def _mark_at(waypoints: List[Tuple[float, float]], t: float) -> float:
    if t <= waypoints[0][0]:
        return float(waypoints[0][1])
    for i in range(1, len(waypoints)):
        t0, m0 = waypoints[i - 1]
        t1, m1 = waypoints[i]
        if t <= t1:
            if t1 <= t0:
                return float(m1)
            w = (t - t0) / (t1 - t0)
            return float(m0 + w * (m1 - m0))
    return float(waypoints[-1][1])


def _first_hit_time(
    waypoints: List[Tuple[float, float]],
    level: float,
    t_from: float,
    direction: str,
) -> Optional[float]:
    """First time mark hits `level` at or after t_from.

    direction='up': crossing/touch from below (maker TP / flatten while rising
    or recovering). direction='down': touch from above (catch flatten during
    giveback). For flatten at 0 we accept either touch.
    """
    # Sample densely along segments after t_from
    times = [waypoints[0][0]]
    for i in range(1, len(waypoints)):
        t0, _ = waypoints[i - 1]
        t1, _ = waypoints[i]
        # ~20 steps per segment for stability
        for k in range(1, 21):
            times.append(t0 + (t1 - t0) * k / 20.0)
    times = sorted(set(round(x, 6) for x in times if x >= t_from - 1e-9))
    prev_t = t_from
    prev_m = _mark_at(waypoints, t_from)
    if direction == "either":
        if abs(prev_m - level) <= 1e-9:
            return t_from
    elif direction == "up" and prev_m >= level:
        return t_from
    elif direction == "down" and prev_m <= level:
        return t_from

    for t in times:
        if t < t_from:
            continue
        m = _mark_at(waypoints, t)
        if direction == "either":
            # segment crosses level
            if (prev_m - level) * (m - level) <= 0:
                # interpolate cross time
                if abs(m - prev_m) < 1e-12:
                    return float(t)
                frac = (level - prev_m) / (m - prev_m)
                return float(prev_t + max(0.0, min(1.0, frac)) * (t - prev_t))
        elif direction == "up":
            if m >= level:
                if abs(m - prev_m) < 1e-12:
                    return float(t)
                frac = (level - prev_m) / (m - prev_m) if m != prev_m else 1.0
                return float(prev_t + max(0.0, min(1.0, frac)) * (t - prev_t))
        elif direction == "down":
            if m <= level:
                if abs(m - prev_m) < 1e-12:
                    return float(t)
                frac = (level - prev_m) / (m - prev_m) if m != prev_m else 1.0
                return float(prev_t + max(0.0, min(1.0, frac)) * (t - prev_t))
        prev_t, prev_m = t, m
    return None


def simulate_b_maker(row: pd.Series, p: BMakerParams) -> TradeSim:
    """Chronological CF on interpolated MFE/MAE/realized path.

    Assumptions (explicit, offline):
    - Waypoints: (0,0) → (t_mfe,mfe) → (t_mae,mae) → (hold,realized), linear.
    - Maker TP rests from entry+ack; fills at +tp on first up-touch (slip 0).
    - At withdraw_sec+ack: post maker flatten at maker_flat_bp; fill only on
      first touch of that level *at or after* withdraw post time (slip 0).
      If flatten misses, reprice chase at maker_chase_bp (same rule).
    - If mae path hits tail before a successful maker exit: forced cross at
      tail_bp + CROSS_SLIP_BP (-1.5) after ack latency.
    - PATH_END: mark at hold if nothing else fired (no invented maker fill).
    """
    waypoints = _path_waypoints(row)
    hold = waypoints[-1][0]
    t_tp_ready = POST_ACK_SEC
    t_wd = float(p.withdraw_sec) + POST_ACK_SEC

    t_tp = _first_hit_time(waypoints, float(p.tp_bp), t_tp_ready, "up")
    t_tail = _first_hit_time(waypoints, float(p.tail_bp), 0.0, "down")

    candidates: List[Tuple[float, str, float, bool, bool]] = []

    if t_tp is not None:
        if t_tail is None or t_tp <= t_tail + 1e-9:
            candidates.append((t_tp, "MAKER_TP", float(p.tp_bp), True, False))

    # Maker withdraw flatten — only touches AFTER order is live
    t_flat = _first_hit_time(
        waypoints, float(p.maker_flat_bp), t_wd, "either"
    )
    if t_flat is not None and (t_tail is None or t_flat <= t_tail + 1e-9):
        candidates.append(
            (t_flat, "MAKER_WD", float(p.maker_flat_bp), True, False)
        )

    t_chase = _first_hit_time(
        waypoints, float(p.maker_chase_bp), t_wd, "either"
    )
    if t_chase is not None and (t_tail is None or t_chase <= t_tail + 1e-9):
        candidates.append(
            (t_chase, "MAKER_CHASE", float(p.maker_chase_bp), True, False)
        )

    if t_tail is not None:
        t_x = t_tail + POST_ACK_SEC
        pnl_x = float(p.tail_bp) + float(CROSS_SLIP_BP)
        candidates.append((t_x, "TAIL_CROSS", pnl_x, False, True))

    if candidates:
        # Earliest event; maker preferred over cross on exact ties
        def sort_key(c: Tuple[float, str, float, bool, bool]) -> Tuple[float, int]:
            return (c[0], 0 if c[1].startswith("MAKER") else 1)

        candidates.sort(key=sort_key)
        _t, kind, pnl, mok, tail = candidates[0]
        return TradeSim(pnl_bp=pnl, exit_kind=kind, maker_ok=mok, tail_cross=tail)

    # Nothing fired — close at terminal mark (honest residual)
    end_mark = _mark_at(waypoints, hold)
    return TradeSim(
        pnl_bp=float(end_mark),
        exit_kind="PATH_END",
        maker_ok=False,
        tail_cross=False,
    )


def summarize(pnls: List[float], sims: List[TradeSim]) -> Dict[str, Any]:
    arr = np.array(pnls, dtype=float) if pnls else np.array([], dtype=float)
    n = int(len(arr))
    if n == 0:
        return {
            "n": 0,
            "net_bp": 0.0,
            "pf": 0.0,
            "win_rate": 0.0,
            "max_loss_bp": None,
            "maker_exit_rate": None,
            "tail_cross_rate": None,
            "exit_kind_counts": {},
        }
    wins = float(arr[arr > 0].sum())
    losses = float(-arr[arr < 0].sum())
    pf = wins / losses if losses > 0 else (999.0 if wins > 0 else 0.0)
    maker_n = sum(1 for s in sims if s.maker_ok)
    tail_n = sum(1 for s in sims if s.tail_cross)
    kinds: Dict[str, int] = {}
    for s in sims:
        kinds[s.exit_kind] = kinds.get(s.exit_kind, 0) + 1
    return {
        "n": n,
        "net_bp": round(float(arr.sum()), 4),
        "mean_bp": round(float(arr.mean()), 4),
        "pf": round(float(pf), 4),
        "win_rate": round(float((arr > 0).mean()), 4),
        "max_loss_bp": round(float(arr.min()), 4),
        "maker_exit_rate": round(maker_n / n, 4),
        "tail_cross_rate": round(tail_n / n, 4),
        "exit_kind_counts": kinds,
    }


def eval_params(df: pd.DataFrame, p: BMakerParams) -> Dict[str, Any]:
    sims: List[TradeSim] = []
    pnls: List[float] = []
    for _, row in df.iterrows():
        if not entry_gate_B(row, p.entry_signed_mom_min):
            continue
        s = simulate_b_maker(row, p)
        sims.append(s)
        pnls.append(s.pnl_bp)
    return summarize(pnls, sims)


def loss_autopsy_b_baseline(df: pd.DataFrame) -> Dict[str, Any]:
    """Reproduce Plan3-B loss buckets for the report preamble."""
    from scripts.research.live_ev_research_agent import calc_exit_counterfactual

    rows = []
    for _, r in df.iterrows():
        if not entry_gate_B(r, -0.5):
            continue
        hold = float(r["hold_sec"])
        base = calc_exit_counterfactual(
            r,
            "combo",
            ec_bp=-2.0,
            ih_hold=6.0,
            ih_dd=1.0,
            ih_virt=-1.2,
            tr_trigger=0.8,
            tr_offset=0.3,
            apply_exit_slip=True,
        )
        if hold > 8.0 and base > float(r["realized_bp"]):
            pnl = min(base, max(float(r["realized_bp"]), -1.0))
        else:
            pnl = base
        rows.append(
            {
                "cf": pnl,
                "mfe": float(r["mfe_bp"]),
                "mae": float(r["mae_bp"]),
                "hold": hold,
                "t_mfe": float(r["t_to_mfe_sec"]),
                "t_mae": float(r["t_to_mae_sec"]),
            }
        )

    def cls(x: Dict[str, float]) -> str:
        if x["mae"] <= -2.0 and x["t_mae"] <= x["t_mfe"]:
            return "EARLY_ADVERSE_MAE"
        if x["hold"] >= 6 and x["mfe"] <= 0.5 and -x["mae"] >= 1.0:
            return "IH_LIKE_STALE"
        if x["mfe"] >= 0.8 and x["cf"] < x["mfe"] - 0.3:
            return "GAVE_BACK_AFTER_MFE"
        if x["mfe"] <= 0:
            return "NEVER_GREEN"
        return "OTHER_LOSS" if x["cf"] < 0 else "WIN_OR_FLAT"

    buckets: Dict[str, Dict[str, Any]] = {}
    for x in rows:
        k = cls(x)
        b = buckets.setdefault(k, {"n": 0, "cf_sum": 0.0})
        b["n"] += 1
        b["cf_sum"] = round(b["cf_sum"] + x["cf"], 4)
    return {
        "entered_n": len(rows),
        "cf_sum": round(sum(x["cf"] for x in rows), 4),
        "realized_sum": None,  # filled by caller if needed
        "loss_n": sum(1 for x in rows if x["cf"] < 0),
        "win_n": sum(1 for x in rows if x["cf"] > 0),
        "buckets": buckets,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="B-Maker withdraw offline grid")
    parser.add_argument("--telem-path", default=str(DEFAULT_TELEM))
    parser.add_argument("--fl-dir", default=str(DEFAULT_FL))
    parser.add_argument("--out-path", default=str(DEFAULT_OUT))
    args = parser.parse_args()

    # Smoke-import liveparity pieces used in assumptions
    _ = CrossExitSlip()
    _ = LatencyBuffer(post_ack_sec=POST_ACK_SEC)
    _ = ToxicFillBias()

    df = load_merged_dataset(Path(args.telem_path), Path(args.fl_dir))
    assert len(df) >= 10
    n_half = len(df) // 2
    is_df = df.iloc[:n_half].copy()
    oos_df = df.iloc[n_half:].copy()
    assert is_df["entry_ts"].max() < oos_df["entry_ts"].min()

    autopsy = loss_autopsy_b_baseline(df)
    autopsy["realized_sum"] = round(
        float(
            df[df.apply(lambda r: entry_gate_B(r, -0.5), axis=1)]["realized_bp"].sum()
        ),
        4,
    )

    tp_grid = [0.4, 0.6, 0.8]
    wd_grid = [3.0, 5.0, 10.0]
    tail_grid = [-4.0, -6.0, -8.0]

    patterns: List[Dict[str, Any]] = []
    for tp, wd, tail in itertools.product(tp_grid, wd_grid, tail_grid):
        p = BMakerParams(tp_bp=tp, withdraw_sec=wd, tail_bp=tail)
        is_m = eval_params(is_df, p)
        oos_m = eval_params(oos_df, p)
        all_m = eval_params(df, p)
        oos_pos = (oos_m["net_bp"] > 0) and (oos_m["pf"] > 1.0) and (oos_m["n"] >= 30)
        patterns.append(
            {
                "name": f"BMAKER_TP{tp}_WD{int(wd)}_TAIL{int(abs(tail))}",
                "params": asdict(p),
                "is": is_m,
                "oos": oos_m,
                "all": all_m,
                "oos_ev_positive": bool(oos_pos),
                "cross_slip_bp": CROSS_SLIP_BP,
            }
        )

    patterns_sorted = sorted(
        patterns, key=lambda x: (x["oos"]["net_bp"], x["oos"]["pf"]), reverse=True
    )
    pos = [x for x in patterns_sorted if x["oos_ev_positive"]]
    best = patterns_sorted[0]

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "agent": "BMakerWithdrawOffline",
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            "unified_dryrun_untouched": True,
            "experiment_ledger_untouched": True,
            "go_edit": False,
            "live_start": False,
        },
        "model_assumptions": {
            "entry_gate": "signed_mid_mom_1s >= -0.5 (Plan B)",
            "maker_tp": (
                "linear path waypoints; fill at +tp on first up-touch after "
                f"post_ack={POST_ACK_SEC}s; slip=0"
            ),
            "maker_withdraw": (
                "after withdraw_sec+ack, post flatten at 0bp; fill only if mark "
                "touches 0 at/after post time; else chase -1.0bp same rule; slip=0"
            ),
            "tail_guard": f"down-touch mae<=tail → cross at tail+({CROSS_SLIP_BP})bp",
            "path_end": "terminal interpolated mark; no invented maker fill",
            "path_model": "linear (0,0)->(t_mfe,mfe)->(t_mae,mae)->(hold,realized)",
            "split": "temporal 50/50 IS→OOS on feature_lake-merged telemetry",
            "liveparity_modules": [
                "CrossExitSlip",
                "LatencyBuffer",
                "ToxicFillBias(imported)",
            ],
        },
        "b_baseline_autopsy": autopsy,
        "grid": {"tp_bp": tp_grid, "withdraw_sec": wd_grid, "tail_bp": tail_grid},
        "n_patterns": len(patterns),
        "oos_ev_positive_count": len(pos),
        "best_by_oos_net": best,
        "positive_oos_patterns": pos[:10],
        "all_patterns": patterns_sorted,
    }

    out = Path(args.out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")

    print("=" * 88)
    print(" [B-MAKER] Maker-priority withdraw grid (offline, slip-aware tail)")
    print("=" * 88)
    print(
        f" • B autopsy entered={autopsy['entered_n']} cf_sum={autopsy['cf_sum']} "
        f"realized={autopsy['realized_sum']} buckets={list(autopsy['buckets'])}"
    )
    print(
        f" • grid patterns={len(patterns)} | OOS EV+ (net>0 & pf>1 & n>=30): {len(pos)}"
    )
    print(
        f" • best OOS: {best['name']} n={best['oos']['n']} "
        f"net={best['oos']['net_bp']} pf={best['oos']['pf']} "
        f"maker%={best['oos']['maker_exit_rate']} tail%={best['oos']['tail_cross_rate']} "
        f"maxLoss={best['oos']['max_loss_bp']}"
    )
    print(f" • report: {out}")
    print("=" * 88)
    # Compact table stdout
    print(
        f"{'pattern':<28} {'IS_n':>4} {'OOS_n':>5} {'Mkr%':>6} {'Tail%':>6} "
        f"{'IS_net':>8} {'OOS_net':>8} {'OOS_PF':>7} {'WR':>6} {'maxL':>7} {'EV+':>3}"
    )
    for x in patterns_sorted:
        print(
            f"{x['name']:<28} {x['is']['n']:4d} {x['oos']['n']:5d} "
            f"{100*(x['oos']['maker_exit_rate'] or 0):5.1f}% "
            f"{100*(x['oos']['tail_cross_rate'] or 0):5.1f}% "
            f"{x['is']['net_bp']:8.2f} {x['oos']['net_bp']:8.2f} "
            f"{x['oos']['pf']:7.3f} {100*(x['oos']['win_rate'] or 0):5.1f}% "
            f"{x['oos']['max_loss_bp'] if x['oos']['max_loss_bp'] is not None else 0:7.2f} "
            f"{'Y' if x['oos_ev_positive'] else 'N':>3}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
