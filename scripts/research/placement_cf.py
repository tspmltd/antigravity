#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Quote placement CF — Front-of-Wall / Vacuum-Skip / Queue-Depth Gate.

ALPHA-RD-REWIRE-001 P3. Observe-only; WIRE=NO. Requires explicit --run-cf.
Reads feature_lake L2 columns (rebuild hour via build_feature_lake_hourly first).
Does not echo stale 12/7 FAIL artifacts.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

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

FEATURE_LAKE = ROOT / "data" / "feature_lake"
OUT_DIR = ROOT / "data" / "research" / "signal_interaction"
JST = timezone(timedelta(hours=9))
TRAIN_FRAC = 0.6
TICK = 1.0

L2_COLS = (
    "t_sec",
    "mid",
    "bb",
    "ba",
    "bb_sz",
    "ba_sz",
    "l2_wall_bid_sz",
    "l2_wall_ask_sz",
    "l2_wall_bid_ticks_off",
    "l2_wall_ask_ticks_off",
    "l2_vacuum_bid",
    "l2_vacuum_ask",
    "l2_depth_slope_bid",
    "l2_depth_slope_ask",
    "l2_queue_ahead_bid",
    "l2_queue_ahead_ask",
    "fwd_max_drop_bp_2s",
    "fwd_max_rise_bp_2s",
)


def _load_lake(max_hours: int = 24) -> Tuple[Dict[str, np.ndarray], Dict[str, Any]]:
    import pyarrow.parquet as pq

    files = sorted(FEATURE_LAKE.glob("date=*/hour=*.parquet"))
    if not files:
        raise FileNotFoundError(FEATURE_LAKE)
    files = files[-max_hours:] if max_hours > 0 else files
    data: Dict[str, List[Any]] = {c: [] for c in L2_COLS}
    n_with_l2 = 0
    for path in files:
        d = pq.read_table(path).to_pydict()
        n = len(next(iter(d.values())))
        has_l2 = "l2_wall_bid_sz" in d
        if has_l2:
            n_with_l2 += 1
        for c in L2_COLS:
            if c in d:
                data[c].extend(d[c])
            else:
                data[c].extend([float("nan")] * n)
    arr = {c: np.asarray(v, dtype=np.float64) for c, v in data.items()}
    order = np.argsort(arr["t_sec"])
    for k in arr:
        arr[k] = arr[k][order]
    meta = {
        "n_files": len(files),
        "n_files_with_l2": n_with_l2,
        "rows": int(len(arr["t_sec"])),
        "span_h": float((arr["t_sec"][-1] - arr["t_sec"][0]) / 3600.0) if len(arr["t_sec"]) > 1 else 0.0,
        "last_file": str(files[-1]),
    }
    return arr, meta


def _markout_buy(rise: np.ndarray, drop: np.ndarray) -> np.ndarray:
    # Maker bid fill: benefit from rise; adverse from drop.
    return rise - drop


def _markout_sell(rise: np.ndarray, drop: np.ndarray) -> np.ndarray:
    return drop - rise


def _eval_mask(y: np.ndarray, mask: np.ndarray) -> Dict[str, float]:
    m = mask & np.isfinite(y)
    n = int(m.sum())
    if n < 30:
        return {"N": float(n), "mean_bp": 0.0, "sum_bp": 0.0, "hit": 0.0}
    v = y[m]
    return {
        "N": float(n),
        "mean_bp": float(np.mean(v)),
        "sum_bp": float(np.sum(v)),
        "hit": float(np.mean(v > 0)),
    }


def run_placement_cf(*, max_hours: int = 24) -> Dict[str, Any]:
    fl, cov = _load_lake(max_hours=max_hours)
    if cov["n_files_with_l2"] == 0:
        return {
            "ok": False,
            "overall": "NEED_L2_COLUMNS",
            "verdict": "NEED_MORE",
            "note": "Rebuild feature_lake hours after P2 L2 extractor; no l2_* columns yet.",
            "coverage": cov,
            "governance": {"WIRE": WIRE, "LIVE": LIVE, "AUTO_APPLY": AUTO_APPLY, "ENFORCE": ENFORCE},
            "run_cf": "executed",
        }

    n = len(fl["t_sec"])
    split = max(int(n * TRAIN_FRAC), 1)
    oos = np.zeros(n, dtype=bool)
    oos[split:] = True
    rise, drop = fl["fwd_max_rise_bp_2s"], fl["fwd_max_drop_bp_2s"]
    y_buy = _markout_buy(rise, drop)
    y_sell = _markout_sell(rise, drop)

    wall_th = float(np.nanpercentile(np.concatenate([fl["l2_wall_bid_sz"], fl["l2_wall_ask_sz"]]), 70))
    vac_th = float(np.nanpercentile(np.concatenate([fl["l2_vacuum_bid"], fl["l2_vacuum_ask"]]), 70))
    q_th = float(np.nanpercentile(np.concatenate([fl["l2_queue_ahead_bid"], fl["l2_queue_ahead_ask"]]), 70))

    # Hypotheses (Maker Entry ablation — place vs stand-down)
    policies: List[Dict[str, Any]] = []

    # A0 tip always
    tip_buy = oos & np.isfinite(fl["bb"])
    tip_sell = oos & np.isfinite(fl["ba"])
    a0_buy = _eval_mask(y_buy, tip_buy)
    a0_sell = _eval_mask(y_sell, tip_sell)
    policies.append(
        {
            "policy": "a0_tip_always",
            "buy": a0_buy,
            "sell": a0_sell,
            "net_mean_bp": 0.5 * (a0_buy["mean_bp"] + a0_sell["mean_bp"]),
        }
    )

    # Front-of-Wall: only when wall behind tip (≥1 tick) and thick
    fow_buy = tip_buy & (fl["l2_wall_bid_ticks_off"] >= 1.0) & (fl["l2_wall_bid_sz"] >= wall_th)
    fow_sell = tip_sell & (fl["l2_wall_ask_ticks_off"] >= 1.0) & (fl["l2_wall_ask_sz"] >= wall_th)
    fb, fs = _eval_mask(y_buy, fow_buy), _eval_mask(y_sell, fow_sell)
    policies.append(
        {
            "policy": "front_of_wall",
            "buy": fb,
            "sell": fs,
            "net_mean_bp": 0.5 * (fb["mean_bp"] + fs["mean_bp"]),
            "wall_th": wall_th,
        }
    )

    # Vacuum-Skip: stand-down when vacuum high near tip
    vs_buy = tip_buy & (fl["l2_vacuum_bid"] < vac_th)
    vs_sell = tip_sell & (fl["l2_vacuum_ask"] < vac_th)
    vb, vs = _eval_mask(y_buy, vs_buy), _eval_mask(y_sell, vs_sell)
    policies.append(
        {
            "policy": "vacuum_skip",
            "buy": vb,
            "sell": vs,
            "net_mean_bp": 0.5 * (vb["mean_bp"] + vs["mean_bp"]),
            "vac_th": vac_th,
        }
    )

    # Queue-Depth Gate: stand-down when tip queue thick (poor queue priority)
    qd_buy = tip_buy & (fl["l2_queue_ahead_bid"] < q_th)
    qd_sell = tip_sell & (fl["l2_queue_ahead_ask"] < q_th)
    qb, qs = _eval_mask(y_buy, qd_buy), _eval_mask(y_sell, qd_sell)
    policies.append(
        {
            "policy": "queue_depth_gate",
            "buy": qb,
            "sell": qs,
            "net_mean_bp": 0.5 * (qb["mean_bp"] + qs["mean_bp"]),
            "q_th": q_th,
        }
    )

    a0 = policies[0]["net_mean_bp"]
    for p in policies:
        p["delta_vs_a0_bp"] = float(p["net_mean_bp"] - a0)
        p["gate_improves"] = bool(p["delta_vs_a0_bp"] > 0.05 and (p["buy"]["N"] + p["sell"]["N"]) >= 60)

    winners = [p for p in policies if p["policy"] != "a0_tip_always" and p["gate_improves"]]
    if winners:
        best = max(winners, key=lambda r: r["delta_vs_a0_bp"])
        overall = "PASS_HINT"
        verdict = "VERIFY"
    else:
        best = max(policies[1:], key=lambda r: r["delta_vs_a0_bp"]) if len(policies) > 1 else policies[0]
        overall = "FAIL_NO_CANDIDATE_PASS"
        verdict = "NEED_MORE"

    payload = {
        "ok": True,
        "timestamp": datetime.now(JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "LIVE": LIVE,
            "AUTO_APPLY": AUTO_APPLY,
            "ENFORCE": ENFORCE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            "adoption_evidence": False,
            "promotion": "FORBIDDEN",
        },
        "run_cf": "executed",
        "overall": overall,
        "verdict": verdict,
        "best": best,
        "policies": policies,
        "coverage": cov,
        "baseline_ref": "a0_tip_always",
        "note": "Maker/opportunity-cost framed via 2s mid markout; ≠ LIVE / ≠ Snapshot",
    }
    return payload


def write_artifacts(payload: Dict[str, Any], out_dir: Path = OUT_DIR) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    js = out_dir / "placement_cf.json"
    md = out_dir / "placement_cf.md"
    js.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = [
        "# Placement CF — Front-of-Wall / Vacuum-Skip / Queue-Depth Gate",
        "",
        f"- overall: `{payload.get('overall')}`",
        f"- verdict: `{payload.get('verdict')}`",
        f"- run_cf: `{payload.get('run_cf')}`",
        f"- WIRE=`{WIRE}` LIVE=`{LIVE}` AUTO_APPLY=`{AUTO_APPLY}`",
        f"- coverage: files={((payload.get('coverage') or {}).get('n_files'))} "
        f"l2={((payload.get('coverage') or {}).get('n_files_with_l2'))} "
        f"rows={((payload.get('coverage') or {}).get('rows'))}",
        "",
        "| policy | net_mean_bp | delta_vs_a0 | gate |",
        "|---|---:|---:|---|",
    ]
    for p in payload.get("policies") or []:
        lines.append(
            f"| {p.get('policy')} | {p.get('net_mean_bp'):.4f} | {p.get('delta_vs_a0_bp', 0):.4f} | "
            f"{p.get('gate_improves', False)} |"
        )
    best = payload.get("best") or {}
    lines += ["", f"- best: `{best.get('policy')}` delta={best.get('delta_vs_a0_bp')}", ""]
    md.write_text("\n".join(lines), encoding="utf-8")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Placement CF (requires --run-cf)")
    ap.add_argument("--run-cf", action="store_true", required=True, help="Required: execute placement CF")
    ap.add_argument("--max-hours", type=int, default=24)
    ap.add_argument("--out-dir", type=Path, default=OUT_DIR)
    args = ap.parse_args(argv)
    print(
        f"[GOVERNANCE] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY={AUTO_APPLY}",
        flush=True,
    )
    payload = run_placement_cf(max_hours=args.max_hours)
    write_artifacts(payload, out_dir=args.out_dir)
    print(
        json.dumps(
            {
                "ok": payload.get("ok"),
                "overall": payload.get("overall"),
                "verdict": payload.get("verdict"),
                "run_cf": "executed",
                "wire": WIRE,
            },
            ensure_ascii=False,
            sort_keys=True,
        ),
        flush=True,
    )
    return 0 if payload.get("ok") is not False or payload.get("overall") == "NEED_L2_COLUMNS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
