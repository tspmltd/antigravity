#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TF Tiered Sizing OOS counterfactual: Control 1.0x vs Probe→Scale→Taper.

Data: data/ml_spine/crash_discovery_dataset.parquet (DuckDB 1 thread / 512MB).
Signal: wobi_l1 + ofi_proxy(taker_delta) — NOT ret_past / fwd / y labels.
WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False. Does not touch live services.
"""
from __future__ import annotations

import hashlib
import json
import math
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
from scipy import stats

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

JST = timezone(timedelta(hours=9))
HYP_ID = "HYP_TF_TIERED_SIZING_OOS"
LEDGER = ROOT / "data" / "audit" / "experiment_ledger.jsonl"
DATASET = ROOT / "data" / "ml_spine" / "crash_discovery_dataset.parquet"
OUT_JSON = ROOT / "data" / "mm_research" / "tf_tiered_sizing" / "latest_oos.json"

LEAK_FORBIDDEN = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")
# Entry features only (causal). ret_past_* explicitly excluded from signal.
X_COLS = (
    "timestamp",
    "mid_price",
    "spread_bp",
    "wobi_l1",
    "taker_delta",
    "wobi_velocity_1s",
    "log_depth_ratio_l1",
)

WOBI_ENTRY = 0.20
OFI_ENTRY = 0.0
WOBI_TAPER = 0.10
OFI_TAPER = 0.0
SL_BP = -2.0
TP_BP = 8.0
MAX_HOLD_MS = 60_000
FORCE_CROSS_BP = 1.5  # adverse bp paid on each size change (abs)
DEFAULT_PROBE = 0.33
DEFAULT_ADD_THR = 0.5
COOLDOWN_MS = 2_000


def _assert_no_leak(cols: Sequence[str]) -> None:
    bad = [c for c in cols if any(str(c).lower().startswith(p) for p in LEAK_FORBIDDEN)]
    assert not bad, f"LEAKAGE_DETECTED: {bad}"


def load_dataset(path: Path = DATASET) -> Dict[str, np.ndarray]:
    import duckdb

    assert path.exists(), f"missing dataset {path}"
    con = duckdb.connect()
    con.execute("SET threads TO 1")
    con.execute("SET memory_limit='512MB'")
    cols_sql = ", ".join(X_COLS)
    df = con.execute(
        f"SELECT {cols_sql} FROM read_parquet(?) ORDER BY timestamp",
        [str(path)],
    ).fetchdf()
    con.close()
    _assert_no_leak(list(df.columns))
    # Drop rows with non-finite mid/spread
    ok = np.isfinite(df["mid_price"].to_numpy()) & (df["mid_price"].to_numpy() > 0)
    df = df.loc[ok].reset_index(drop=True)
    out = {c: df[c].to_numpy() for c in df.columns}
    out["timestamp"] = out["timestamp"].astype(np.int64)
    for c in ("mid_price", "spread_bp", "wobi_l1", "taker_delta", "wobi_velocity_1s", "log_depth_ratio_l1"):
        out[c] = out[c].astype(np.float64)
    return out


def build_signal(data: Dict[str, np.ndarray]) -> np.ndarray:
    """+1 BUY / -1 SELL / 0 flat. Order-flow only — no ret_past."""
    wobi = data["wobi_l1"]
    ofi = data["taker_delta"]  # ofi proxy (documented)
    sig = np.zeros(len(wobi), dtype=np.int8)
    buy = (wobi >= WOBI_ENTRY) & (ofi > OFI_ENTRY)
    sell = (wobi <= -WOBI_ENTRY) & (ofi < -OFI_ENTRY)
    sig[buy] = 1
    sig[sell] = -1
    return sig


def strength_ok(wobi: float, ofi: float, side: int) -> bool:
    if side > 0:
        return (wobi >= WOBI_ENTRY) and (ofi > OFI_ENTRY)
    return (wobi <= -WOBI_ENTRY) and (ofi < -OFI_ENTRY)


def strength_weak(wobi: float, ofi: float, side: int) -> bool:
    if side > 0:
        return (wobi < WOBI_TAPER) or (ofi <= OFI_TAPER)
    return (wobi > -WOBI_TAPER) or (ofi >= -OFI_TAPER)


def trade_cost_bp(spread_bp: float, size_abs: float) -> float:
    """Adverse cost in bp of notional for |size| fraction (1.0 = full unit)."""
    half = max(0.0, float(spread_bp)) * 0.5
    return (half + FORCE_CROSS_BP) * abs(float(size_abs))


@dataclass
class TradeRec:
    side: int
    entry_i: int
    exit_i: int
    pnl_bp: float
    mfe_bp: float
    mae_bp: float
    fakeout: bool
    giveback_bp: float
    size_path: str


def _metrics(pnls: Sequence[float]) -> Dict[str, Any]:
    arr = np.asarray([float(x) for x in pnls if math.isfinite(float(x))], dtype=np.float64)
    n = int(arr.size)
    if n == 0:
        return {
            "N": 0,
            "Net_bp": 0.0,
            "Avg_bp_per_trade": None,
            "median_bp": None,
            "leave_top3_net_bp": None,
            "PF": None,
            "Max_DD_bp": 0.0,
            "sum_bp": 0.0,
        }
    med = float(np.median(arr))
    top3 = np.sort(arr)[::-1][:3]
    l3 = float(arr.sum() - top3.sum())
    gp = float(arr[arr > 0].sum())
    gl = float(-arr[arr < 0].sum())
    if gl > 0:
        pf = gp / gl
    elif gp > 0:
        pf = float("inf")
    else:
        pf = None
    eq = np.cumsum(arr)
    peak = np.maximum.accumulate(eq)
    dd = float((eq - peak).min()) if n else 0.0
    return {
        "N": n,
        "Net_bp": float(arr.sum()),
        "Avg_bp_per_trade": float(arr.mean()),
        "median_bp": med,
        "leave_top3_net_bp": l3,
        "PF": pf,
        "Max_DD_bp": dd,
        "sum_bp": float(arr.sum()),
    }


def simulate_lane(
    data: Dict[str, np.ndarray],
    sig: np.ndarray,
    *,
    oos_mask: np.ndarray,
    probe: float,
    add_thr_bp: float,
    tiered: bool,
) -> List[TradeRec]:
    ts = data["timestamp"]
    mid = data["mid_price"]
    spread = data["spread_bp"]
    wobi = data["wobi_l1"]
    ofi = data["taker_delta"]
    n = len(mid)
    trades: List[TradeRec] = []

    i = 0
    last_exit_ts = -10**18
    while i < n:
        if not oos_mask[i] or sig[i] == 0:
            i += 1
            continue
        if int(ts[i]) - last_exit_ts < COOLDOWN_MS:
            i += 1
            continue
        # onset: previous bar flat or opposite
        if i > 0 and sig[i - 1] == sig[i]:
            i += 1
            continue

        side = int(sig[i])
        entry_i = i
        entry_mid = float(mid[i])
        if entry_mid <= 0:
            i += 1
            continue

        if tiered:
            size = float(probe)
            size_path = f"probe:{probe:.2f}"
            scaled = False
            tapered = False
        else:
            size = 1.0
            size_path = "fixed:1.00"
            scaled = True
            tapered = False

        # Pay entry cost immediately (bp of unit notional, scaled by size)
        realized = -trade_cost_bp(float(spread[i]), size)
        # avg entry mid for remaining inventory (cost already in realized)
        avg_px = entry_mid
        mfe = 0.0
        mae = 0.0
        peak_ur = 0.0

        j = i + 1
        exit_i = i
        exit_reason = "eod"
        while j < n and oos_mask[j]:
            m = float(mid[j])
            ur = side * (m - avg_px) / avg_px * 1e4  # unrealized bp on inventory
            mfe = max(mfe, ur)
            mae = min(mae, ur)
            peak_ur = max(peak_ur, ur)
            hold = int(ts[j]) - int(ts[entry_i])

            # Scale-up
            if (
                tiered
                and (not scaled)
                and ur >= float(add_thr_bp)
                and strength_ok(float(wobi[j]), float(ofi[j]), side)
            ):
                add = 1.0 - size
                if add > 1e-9:
                    # cost on add; new avg px ≈ current mid (pay spread into cost, not avg)
                    realized -= trade_cost_bp(float(spread[j]), add)
                    # weighted avg of inventory before mark-to-market fold:
                    # fold current unrealized into realized, reset avg to mid, size=1
                    realized += ur * size
                    size = 1.0
                    avg_px = m
                    scaled = True
                    size_path += f"|scale:{1.0:.2f}@{ur:.2f}"
                    ur = 0.0

            # Taper
            if (
                tiered
                and scaled
                and (not tapered)
                and size > 0.5 + 1e-9
                and strength_weak(float(wobi[j]), float(ofi[j]), side)
            ):
                reduce = size - 0.5
                realized += ur * reduce
                realized -= trade_cost_bp(float(spread[j]), reduce)
                size = 0.5
                avg_px = m  # remaining marked; ur reset
                tapered = True
                size_path += f"|taper:0.50"
                ur = 0.0

            # Exit rules
            flip = sig[j] == -side or sig[j] == 0 and strength_weak(
                float(wobi[j]), float(ofi[j]), side
            )
            # clearer flip: opposite signal
            flip = sig[j] == -side
            hit_sl = ur <= SL_BP
            hit_tp = ur >= TP_BP
            timeout = hold >= MAX_HOLD_MS
            if flip or hit_sl or hit_tp or timeout:
                realized += ur * size
                realized -= trade_cost_bp(float(spread[j]), size)
                size = 0.0
                exit_i = j
                if flip:
                    exit_reason = "flip"
                elif hit_sl:
                    exit_reason = "sl"
                elif hit_tp:
                    exit_reason = "tp"
                else:
                    exit_reason = "timeout"
                break
            j += 1
        else:
            # forced flat at last OOS index
            if size > 0 and j > i:
                j = min(j, n - 1)
                while j >= 0 and not oos_mask[j]:
                    j -= 1
                if j > i:
                    m = float(mid[j])
                    ur = side * (m - avg_px) / avg_px * 1e4
                    realized += ur * size
                    realized -= trade_cost_bp(float(spread[j]), size)
                    exit_i = j
                    mfe = max(mfe, ur)
                    mae = min(mae, ur)
                    peak_ur = max(peak_ur, ur)
                    exit_reason = "oos_end"
                    size = 0.0

        giveback_bp = max(0.0, peak_ur - max(realized, 0.0)) if peak_ur > 0 else 0.0
        fakeout = (mfe < 0.5) and (realized < 0)
        trades.append(
            TradeRec(
                side=side,
                entry_i=entry_i,
                exit_i=exit_i,
                pnl_bp=float(realized),
                mfe_bp=float(mfe),
                mae_bp=float(mae),
                fakeout=bool(fakeout),
                giveback_bp=float(giveback_bp),
                size_path=size_path + f"|exit:{exit_reason}",
            )
        )
        last_exit_ts = int(ts[exit_i])
        i = exit_i + 1
    return trades


def paired_deltas(
    ctrl: List[TradeRec], treat: List[TradeRec]
) -> Tuple[np.ndarray, float, float, float]:
    """Match by entry_i; return deltas treat-ctrl, fakeout_saved, giveback_saved."""
    c_map = {t.entry_i: t for t in ctrl}
    t_map = {t.entry_i: t for t in treat}
    keys = sorted(set(c_map) & set(t_map))
    deltas: List[float] = []
    fakeout_saved = 0.0
    giveback_saved = 0.0
    for k in keys:
        c, t = c_map[k], t_map[k]
        deltas.append(t.pnl_bp - c.pnl_bp)
        if c.fakeout or (c.mfe_bp < 0.5 and c.pnl_bp < 0):
            # ctrl_loss - treat_loss (positive => treatment lost less on fakeout)
            fakeout_saved += (-min(c.pnl_bp, 0.0)) - (-min(t.pnl_bp, 0.0))
        giveback_saved += max(0.0, c.giveback_bp - t.giveback_bp)
    arr = np.asarray(deltas, dtype=np.float64)
    return arr, float(fakeout_saved), float(giveback_saved), float(arr.sum()) if arr.size else 0.0


def p_value_greater_zero(deltas: np.ndarray) -> float:
    if deltas.size < 2:
        return 1.0
    res = stats.ttest_1samp(deltas, 0.0, alternative="greater")
    if res.pvalue is None or (isinstance(res.pvalue, float) and math.isnan(res.pvalue)):
        return 1.0
    return float(res.pvalue)


def time_split(ts: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    n = len(ts)
    order = np.argsort(ts, kind="mergesort")
    split = n // 2
    is_idx = order[:split]
    oos_idx = order[split:]
    if len(is_idx) and len(oos_idx):
        train_max = int(ts[is_idx].max())
        oos_idx = oos_idx[ts[oos_idx] > train_max]
        assert train_max < int(ts[oos_idx].min()), "time split violated"
    is_m = np.zeros(n, dtype=bool)
    oos_m = np.zeros(n, dtype=bool)
    is_m[is_idx] = True
    oos_m[oos_idx] = True
    return is_m, oos_m


def run_once(
    data: Dict[str, np.ndarray],
    sig: np.ndarray,
    oos_m: np.ndarray,
    *,
    probe: float,
    add_thr: float,
) -> Dict[str, Any]:
    ctrl = simulate_lane(
        data, sig, oos_mask=oos_m, probe=probe, add_thr_bp=add_thr, tiered=False
    )
    treat = simulate_lane(
        data, sig, oos_mask=oos_m, probe=probe, add_thr_bp=add_thr, tiered=True
    )
    deltas, fakeout_saved, giveback_saved, net_delta = paired_deltas(ctrl, treat)
    c_m = _metrics([t.pnl_bp for t in ctrl])
    t_m = _metrics([t.pnl_bp for t in treat])
    p = p_value_greater_zero(deltas)
    n = int(deltas.size)
    if n < 30:
        verdict = "NEED_MORE_DATA"
    elif net_delta > 0.0 and p < 0.05:
        verdict = "PASS"
    else:
        verdict = "FAIL"
    return {
        "probe": probe,
        "add_thr_bp": add_thr,
        "N": n,
        "Control": c_m,
        "Treatment": t_m,
        "Net_Delta_bp": float(net_delta),
        "Avg_Delta_bp": float(deltas.mean()) if n else None,
        "median_Delta_bp": float(np.median(deltas)) if n else None,
        "leave_top3_net_Delta_bp": (
            float(deltas.sum() - np.sort(deltas)[::-1][:3].sum()) if n else None
        ),
        "Fakeout_Saved_bp": fakeout_saved,
        "Giveback_Saved_bp": giveback_saved,
        "p_value": p,
        "verdict": verdict,
        "Remaining_Net_Treatment_bp": t_m["Net_bp"],
        "Remaining_Net_Control_bp": c_m["Net_bp"],
    }


def main() -> int:
    print(
        f"[tf_tiered_sizing] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} "
        f"AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )
    print(f"[tf_tiered_sizing] dataset={DATASET}", flush=True)
    data = load_dataset(DATASET)
    _assert_no_leak(list(data.keys()))
    n = len(data["timestamp"])
    print(f"[tf_tiered_sizing] rows={n}", flush=True)
    is_m, oos_m = time_split(data["timestamp"])
    train_max = int(data["timestamp"][is_m].max())
    test_min = int(data["timestamp"][oos_m].min())
    assert train_max < test_min
    print(
        f"[tf_tiered_sizing] split train_max={train_max} test_min={test_min} "
        f"oos_rows={int(oos_m.sum())}",
        flush=True,
    )
    sig = build_signal(data)
    print(
        f"[tf_tiered_sizing] signal_buy={(sig == 1).sum()} "
        f"signal_sell={(sig == -1).sum()} (no ret_past in X)",
        flush=True,
    )

    primary = run_once(
        data, sig, oos_m, probe=DEFAULT_PROBE, add_thr=DEFAULT_ADD_THR
    )
    print(
        f"[PRIMARY] probe={primary['probe']} add_thr={primary['add_thr_bp']} "
        f"N={primary['N']} Net_Delta_bp={primary['Net_Delta_bp']:.6f} "
        f"p={primary['p_value']:.6f} verdict={primary['verdict']}",
        flush=True,
    )
    print(
        f"[PRIMARY] Control Net_bp={primary['Control']['Net_bp']:.6f} "
        f"N={primary['Control']['N']} PF={primary['Control']['PF']} "
        f"MaxDD={primary['Control']['Max_DD_bp']:.6f} "
        f"median={primary['Control']['median_bp']} L3={primary['Control']['leave_top3_net_bp']}",
        flush=True,
    )
    print(
        f"[PRIMARY] Treatment Net_bp={primary['Treatment']['Net_bp']:.6f} "
        f"N={primary['Treatment']['N']} PF={primary['Treatment']['PF']} "
        f"MaxDD={primary['Treatment']['Max_DD_bp']:.6f} "
        f"median={primary['Treatment']['median_bp']} L3={primary['Treatment']['leave_top3_net_bp']}",
        flush=True,
    )
    print(
        f"[PRIMARY] Fakeout_Saved_bp={primary['Fakeout_Saved_bp']:.6f} "
        f"Giveback_Saved_bp={primary['Giveback_Saved_bp']:.6f} "
        f"median_Delta_bp={primary['median_Delta_bp']} "
        f"leave_top3_net_Delta_bp={primary['leave_top3_net_Delta_bp']}",
        flush=True,
    )

    # Plateau grid
    probes = (0.25, 0.33, 0.50)
    add_thrs = (0.3, 0.5, 0.8)
    plateau: List[Dict[str, Any]] = []
    print("[PLATEAU] probe x add_thr grid", flush=True)
    for pr in probes:
        for th in add_thrs:
            r = run_once(data, sig, oos_m, probe=pr, add_thr=th)
            plateau.append(r)
            print(
                f"  probe={pr:.2f} add_thr={th:.1f} N={r['N']} "
                f"Net_Delta_bp={r['Net_Delta_bp']:.6f} p={r['p_value']:.6f} "
                f"verdict={r['verdict']}",
                flush=True,
            )
    n_pos = sum(1 for r in plateau if (r["Net_Delta_bp"] or 0) > 0)
    n_pass = sum(1 for r in plateau if r["verdict"] == "PASS")
    print(
        f"[PLATEAU] cells={len(plateau)} Net_Delta_bp>0: {n_pos}/{len(plateau)} "
        f"PASS: {n_pass}/{len(plateau)}",
        flush=True,
    )

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "hypothesis_id": HYP_ID,
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "dataset": str(DATASET),
        "x_cols": list(X_COLS),
        "split": {"train_max": train_max, "test_min": test_min},
        "cost_model": {
            "half_spread_plus_force_cross_bp": FORCE_CROSS_BP,
            "note": "each size change pays (spread/2 + 1.5) * |delta_size|",
        },
        "primary": primary,
        "plateau": plateau,
        "plateau_summary": {
            "n_cells": len(plateau),
            "n_net_delta_gt0": n_pos,
            "n_pass": n_pass,
        },
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(report, ensure_ascii=False, indent=2, default=str)
    OUT_JSON.write_text(body, encoding="utf-8")
    stdout_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()

    verdict = primary["verdict"]
    ledger_row = {
        "ts_jst": datetime.now(JST).isoformat(),
        "hypothesis_id": HYP_ID,
        "family": "TF_TIERED_SIZING",
        "verdict": verdict,
        "oos_n": primary["N"],
        "n_oos": primary["N"],
        "net_delta_bp": primary["Net_Delta_bp"],
        "Net_bp": primary["Net_Delta_bp"],
        "Avg_bp_per_trade": primary["Avg_Delta_bp"],
        "median_bp": primary["median_Delta_bp"],
        "leave_top3_net_bp": primary["leave_top3_net_Delta_bp"],
        "PF": primary["Treatment"]["PF"],
        "maxDD": primary["Treatment"]["Max_DD_bp"],
        "Fakeout_Saved_bp": primary["Fakeout_Saved_bp"],
        "Giveback_Saved_bp": primary["Giveback_Saved_bp"],
        "p_value": primary["p_value"],
        "probe": DEFAULT_PROBE,
        "add_thr_bp": DEFAULT_ADD_THR,
        "Control": primary["Control"],
        "Treatment": primary["Treatment"],
        "plateau_n_pass": n_pass,
        "plateau_n_delta_gt0": n_pos,
        "features": [c for c in X_COLS if c not in ("timestamp", "mid_price")],
        "stdout_sha256": stdout_sha,
        "WIRE": WIRE,
        "ENFORCE": ENFORCE,
        "LIVE": LIVE,
        "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        "note": (
            "TF tiered sizing OOS CF; Control 1.0x vs Probe/Scale/Taper; "
            "costs=half_spread+1.5bp per |delta_size|; no LIVE apply"
        ),
    }
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(ledger_row, ensure_ascii=False, default=str) + "\n")

    print(
        f"[LEDGER] append {HYP_ID} verdict={verdict} N={primary['N']} "
        f"Net_Delta_bp={primary['Net_Delta_bp']:.6f} p={primary['p_value']:.6f} "
        f"sha256={stdout_sha[:8]} path={LEDGER}",
        flush=True,
    )
    print(f"[OUT] {OUT_JSON}", flush=True)
    print(
        f"OOS_N={primary['N']} | Net_Delta_bp={primary['Net_Delta_bp']:.6f} | "
        f"p_value={primary['p_value']:.6f} | Verdict={verdict}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
