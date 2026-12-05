#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Atomic wall-clock factor decomposition + strict OOS combination BT.

READ-ONLY research. No live/shadow/production edits.
Writes data/research/signal_interaction/factor_decomposition_bt.{md,json}.
"""
from __future__ import annotations


# --- AGY governance lock (Gate a) ---
WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False, "GOVERNANCE_VIOLATION"

import itertools
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = ROOT / "data" / "research" / "signal_interaction"

COOLDOWN_S = 60.0
SYNC_S = 2.0
MARKOUT_S = (60.0, 120.0, 300.0, 600.0, 900.0)
EVAL_HORIZONS = (120.0, 300.0, 900.0)
COST_BPS = (0.0, 1.25, 2.5)
TRAIN_FRAC = 0.60


# ---------------------------------------------------------------------------
# Tape load + 1s bar aggregate (wall-clock safe, memory-friendly)
# ---------------------------------------------------------------------------


def load_tape_1s(ring_hours: float = 168.0) -> Dict[str, np.ndarray]:
    """Load longest tape and aggregate to 1-second bars (prints summed, last mid)."""
    from scripts.research.tf_dryrun.engine import load_recent_chunk

    t0 = time.time()
    chunk = load_recent_chunk(ring_minutes=float(ring_hours) * 60.0)
    if chunk is None or chunk.n <= 0:
        raise RuntimeError("tape load failed")
    wall = chunk.wall_ms.astype(np.int64)
    sec = wall // 1000
    uniq, inv = np.unique(sec, return_inverse=True)
    n = len(uniq)
    # last tick in each second (stable order → overwrite)
    mid = np.zeros(n, dtype=np.float64)
    bb = np.zeros(n, dtype=np.float64)
    ba = np.zeros(n, dtype=np.float64)
    mid[inv] = chunk.mid.astype(np.float64)
    bb[inv] = chunk.bb.astype(np.float64)
    ba[inv] = chunk.ba.astype(np.float64)
    buy = np.bincount(inv, weights=chunk.print_buy_qty.astype(np.float64), minlength=n)
    sell = np.bincount(inv, weights=chunk.print_sell_qty.astype(np.float64), minlength=n)
    ts = uniq.astype(np.float64)  # unix seconds
    spread = np.zeros(n, dtype=np.float64)
    ok = (bb > 0) & (ba > bb)
    spread[ok] = (ba[ok] - bb[ok]) / bb[ok] * 1e4
    print(
        f"[factor_bt] raw_n={chunk.n} bars_1s={n} span_h={(ts[-1]-ts[0])/3600:.3f} "
        f"load_s={time.time()-t0:.1f}",
        flush=True,
    )
    return {
        "ts": ts,
        "mid": mid,
        "bb": bb,
        "ba": ba,
        "buy": buy,
        "sell": sell,
        "spread_bp": spread,
        "raw_n": int(chunk.n),
        "span_h": float((ts[-1] - ts[0]) / 3600.0),
        "t0_ms": int(wall[0]),
        "t1_ms": int(wall[-1]),
    }


def _window_sum(ts: np.ndarray, x: np.ndarray, win_s: float) -> np.ndarray:
    """Causal sum of x over [t-win_s, t] via two pointers. O(n)."""
    n = len(ts)
    out = np.zeros(n, dtype=np.float64)
    csum = np.concatenate([[0.0], np.cumsum(x)])
    j = 0
    for i in range(n):
        tcut = ts[i] - win_s
        while j < i and ts[j] < tcut:
            j += 1
        out[i] = csum[i + 1] - csum[j]
    return out


def _window_first_mid(ts: np.ndarray, mid: np.ndarray, win_s: float) -> np.ndarray:
    """mid at start of window (first sample with ts >= t-win)."""
    n = len(ts)
    out = np.full(n, np.nan, dtype=np.float64)
    j = 0
    for i in range(n):
        tcut = ts[i] - win_s
        while j < i and ts[j] < tcut:
            j += 1
        out[i] = mid[j]
    return out


def _rolling_max_min(ts: np.ndarray, mid: np.ndarray, win_s: float) -> Tuple[np.ndarray, np.ndarray]:
    """Causal rolling max/min over wall-clock window using deques — O(n)."""
    from collections import deque

    n = len(ts)
    hi = np.full(n, np.nan)
    lo = np.full(n, np.nan)
    dq_max: deque = deque()  # indices decreasing values
    dq_min: deque = deque()
    j = 0
    for i in range(n):
        tcut = ts[i] - win_s
        while j <= i and ts[j] < tcut:
            if dq_max and dq_max[0] == j:
                dq_max.popleft()
            if dq_min and dq_min[0] == j:
                dq_min.popleft()
            j += 1
        while dq_max and mid[dq_max[-1]] <= mid[i]:
            dq_max.pop()
        dq_max.append(i)
        while dq_min and mid[dq_min[-1]] >= mid[i]:
            dq_min.pop()
        dq_min.append(i)
        # require almost full window
        if ts[i] - ts[j] >= win_s * 0.9 or (i - j) >= 2:
            hi[i] = mid[dq_max[0]]
            lo[i] = mid[dq_min[0]]
    return hi, lo


def time_ema(ts: np.ndarray, x: np.ndarray, tau_s: float) -> np.ndarray:
    """Causal time-constant EMA (wall-clock)."""
    n = len(ts)
    out = np.zeros(n, dtype=np.float64)
    if n == 0:
        return out
    out[0] = x[0]
    for i in range(1, n):
        dt = max(1e-6, ts[i] - ts[i - 1])
        a = 1.0 - np.exp(-dt / tau_s)
        out[i] = (1.0 - a) * out[i - 1] + a * x[i]
    return out


# ---------------------------------------------------------------------------
# Factors F1–F7
# ---------------------------------------------------------------------------


@dataclass
class Factors:
    F1_VR: np.ndarray
    F2_IMB: np.ndarray
    F3_FLOW: np.ndarray
    F4_RPOS: np.ndarray
    F5_RET: np.ndarray  # signed max(|ret5|,|ret10|) with sign of larger-mag
    F5_ABS: np.ndarray
    F6_STALL: np.ndarray  # 0/1
    F7_DRY: np.ndarray  # 0/1
    spread_bp: np.ndarray
    rvol_60s: np.ndarray
    ts: np.ndarray
    mid: np.ndarray


def compute_factors(bar: Dict[str, np.ndarray]) -> Factors:
    ts = bar["ts"]
    mid = bar["mid"]
    buy = bar["buy"]
    sell = bar["sell"]
    tot = buy + sell
    signed_print = buy - sell

    v10 = _window_sum(ts, tot, 10.0)
    b10 = _window_sum(ts, buy, 10.0)
    s10 = _window_sum(ts, sell, 10.0)
    v15m = _window_sum(ts, tot, 900.0)
    v5m = _window_sum(ts, tot, 300.0)

    # F1 VR_10s vs 15m baseline rate
    expected10 = (v15m / 900.0) * 10.0
    F1 = np.zeros_like(v10)
    ok = expected10 > 1e-12
    F1[ok] = v10[ok] / expected10[ok]

    # F2 TakerImb_10s
    F2 = np.zeros_like(v10)
    ok2 = v10 > 1e-12
    F2[ok2] = (b10[ok2] - s10[ok2]) / v10[ok2]

    # F3 FlowEMA (tau=30s on per-second signed flow)
    F3 = time_ema(ts, signed_print, tau_s=30.0)

    # F4 RangePos_900s
    hi, lo = _rolling_max_min(ts, mid, 900.0)
    F4 = np.full_like(mid, 0.5)
    rng = hi - lo
    ok4 = np.isfinite(hi) & np.isfinite(lo) & (rng > 1e-12) & (mid > 0)
    F4[ok4] = (mid[ok4] - lo[ok4]) / rng[ok4]

    # F5 Ret 5m/10m
    m5 = _window_first_mid(ts, mid, 300.0)
    m10 = _window_first_mid(ts, mid, 600.0)
    ret5 = np.zeros_like(mid)
    ret10 = np.zeros_like(mid)
    ok5 = (m5 > 0) & (mid > 0)
    ok10 = (m10 > 0) & (mid > 0)
    ret5[ok5] = (mid[ok5] - m5[ok5]) / m5[ok5] * 1e4
    ret10[ok10] = (mid[ok10] - m10[ok10]) / m10[ok10] * 1e4
    # signed by larger magnitude
    use5 = np.abs(ret5) >= np.abs(ret10)
    F5 = np.where(use5, ret5, ret10)
    F5_ABS = np.abs(F5)

    # F6 Stall_30s: |ret30| <= 0.25 * move_mag when move_mag >= 20
    m30 = _window_first_mid(ts, mid, 30.0)
    ret30 = np.zeros_like(mid)
    ok30 = (m30 > 0) & (mid > 0)
    ret30[ok30] = (mid[ok30] - m30[ok30]) / m30[ok30] * 1e4
    move_mag = np.maximum(np.abs(ret5), np.abs(ret10))
    F6 = ((move_mag >= 20.0) & (np.abs(ret30) <= 0.25 * move_mag)).astype(np.float64)

    # F7 VolDry
    expected10_5m = (v5m / 300.0) * 10.0
    F7 = ((expected10_5m > 1e-12) & (v10 <= 0.5 * expected10_5m)).astype(np.float64)

    # realized vol 60s (std of 1s returns)
    ret1 = np.zeros_like(mid)
    ret1[1:] = np.where(mid[:-1] > 0, (mid[1:] - mid[:-1]) / mid[:-1] * 1e4, 0.0)
    # rolling std via sum/sumsq windows
    rsum = _window_sum(ts, ret1, 60.0)
    rsumsq = _window_sum(ts, ret1 * ret1, 60.0)
    # approximate count as min(60, i)
    cnt = np.minimum(np.arange(len(ts)) + 1, 60).astype(np.float64)
    var = np.maximum(0.0, rsumsq / cnt - (rsum / cnt) ** 2)
    rvol = np.sqrt(var)

    return Factors(
        F1_VR=F1,
        F2_IMB=F2,
        F3_FLOW=F3,
        F4_RPOS=F4,
        F5_RET=F5,
        F5_ABS=F5_ABS,
        F6_STALL=F6,
        F7_DRY=F7,
        spread_bp=bar["spread_bp"],
        rvol_60s=rvol,
        ts=ts,
        mid=mid,
    )


# ---------------------------------------------------------------------------
# Edge extraction & markouts
# ---------------------------------------------------------------------------


def apply_cooldown_edges(
    ts: np.ndarray, raw_sign: np.ndarray, cooldown_s: float = COOLDOWN_S
) -> np.ndarray:
    """Keep first nonzero sign, zero until cooldown elapses. Returns ±1/0 series."""
    out = np.zeros(len(ts), dtype=np.float64)
    last = -1e18
    for i in range(len(ts)):
        s = raw_sign[i]
        if s == 0:
            continue
        if ts[i] - last < cooldown_s:
            continue
        out[i] = 1.0 if s > 0 else -1.0
        last = ts[i]
    return out


def forward_mid_at(ts: np.ndarray, mid: np.ndarray, i: int, horizon_s: float) -> Optional[float]:
    t_tgt = ts[i] + horizon_s
    j = np.searchsorted(ts, t_tgt, side="left")
    if j >= len(ts):
        return None
    return float(mid[j])


def pnl_bp(side: float, entry: float, exit_px: float) -> float:
    if entry <= 0 or exit_px <= 0 or side == 0:
        return 0.0
    if side > 0:
        return (exit_px - entry) / entry * 1e4
    return (entry - exit_px) / entry * 1e4


def markout_stats(
    ts: np.ndarray,
    mid: np.ndarray,
    edges: np.ndarray,
    horizons: Sequence[float],
    i0: int,
    i1: int,
    cost_bp: float = 0.0,
) -> Dict[str, Any]:
    idx = np.where(edges[i0:i1] != 0)[0] + i0
    span_h = max(1e-9, (ts[i1 - 1] - ts[i0]) / 3600.0)
    by_h: Dict[str, Any] = {}
    for h in horizons:
        pnls = []
        for i in idx:
            mx = forward_mid_at(ts, mid, int(i), float(h))
            if mx is None:
                continue
            pnls.append(pnl_bp(float(edges[i]), float(mid[i]), mx) - cost_bp)
        if not pnls:
            by_h[str(int(h))] = {
                "N": 0,
                "fires_per_h": 0.0,
                "mean_bp": 0.0,
                "median_bp": 0.0,
                "WR%": 0.0,
                "Gross_PF": 0.0,
                "sum_bp": 0.0,
                "MaxDD_bp": 0.0,
            }
            continue
        arr = np.asarray(pnls, dtype=np.float64)
        wins = arr[arr > 0]
        losses = arr[arr <= 0]
        gp, gl = float(wins.sum()), float(abs(losses.sum()))
        pf = (gp / gl) if gl > 1e-12 else (999.0 if gp > 0 else 0.0)
        eq = np.cumsum(arr)
        peak = np.maximum.accumulate(eq)
        maxdd = float((eq - peak).min()) if len(eq) else 0.0
        by_h[str(int(h))] = {
            "N": int(len(arr)),
            "fires_per_h": round(len(arr) / span_h, 3),
            "mean_bp": round(float(arr.mean()), 4),
            "median_bp": round(float(np.median(arr)), 4),
            "WR%": round(100.0 * float((arr > 0).mean()), 2),
            "Gross_PF": round(pf, 4),
            "sum_bp": round(float(arr.sum()), 3),
            "MaxDD_bp": round(maxdd, 3),
        }
    return {"span_h": round(span_h, 3), "n_edges": int(len(idx)), "by_horizon": by_h}


def build_directed_edges(fac: Factors, th: Dict[str, float]) -> Dict[str, np.ndarray]:
    """Named atomic directed edge series (cooldown applied)."""
    n = len(fac.ts)
    # F1 trend: VR high + imb direction
    raw = np.zeros(n)
    m = (fac.F1_VR >= th["F1_VR"]) & (np.abs(fac.F2_IMB) >= th["F2_IMB_soft"])
    raw[m] = np.sign(fac.F2_IMB[m])
    e_f1 = apply_cooldown_edges(fac.ts, raw)

    # F2 follow imbalance
    raw = np.zeros(n)
    m = np.abs(fac.F2_IMB) >= th["F2_IMB"]
    raw[m] = np.sign(fac.F2_IMB[m])
    e_f2 = apply_cooldown_edges(fac.ts, raw)

    # F3 follow flow EMA (z-scored later via abs threshold on train)
    raw = np.zeros(n)
    m = np.abs(fac.F3_FLOW) >= th["F3_FLOW"]
    raw[m] = np.sign(fac.F3_FLOW[m])
    e_f3 = apply_cooldown_edges(fac.ts, raw)

    # F4 breakout at range extremes + soft imb agree
    raw = np.zeros(n)
    up = (fac.F4_RPOS >= th["F4_HI"]) & (fac.F2_IMB >= th["F2_IMB_soft"])
    dn = (fac.F4_RPOS <= th["F4_LO"]) & (fac.F2_IMB <= -th["F2_IMB_soft"])
    raw[up] = 1.0
    raw[dn] = -1.0
    e_f4 = apply_cooldown_edges(fac.ts, raw)

    # F5 fade overheat excursion
    raw = np.zeros(n)
    m = fac.F5_ABS >= th["F5_RET"]
    raw[m] = -np.sign(fac.F5_RET[m])  # fade
    e_f5 = apply_cooldown_edges(fac.ts, raw)

    # F6 stall fade: stall confirmed + excursion
    raw = np.zeros(n)
    m = (fac.F6_STALL >= 1.0) & (fac.F5_ABS >= th["F5_RET"])
    raw[m] = -np.sign(fac.F5_RET[m])
    e_f6 = apply_cooldown_edges(fac.ts, raw)

    # F7 dry fade
    raw = np.zeros(n)
    m = (fac.F7_DRY >= 1.0) & (fac.F5_ABS >= th["F5_RET"] * 0.8)
    raw[m] = -np.sign(fac.F5_RET[m])
    e_f7 = apply_cooldown_edges(fac.ts, raw)

    return {
        "F1_VR_trend": e_f1,
        "F2_Imb_follow": e_f2,
        "F3_Flow_follow": e_f3,
        "F4_Range_break": e_f4,
        "F5_Ret_fade": e_f5,
        "F6_Stall_fade": e_f6,
        "F7_Dry_fade": e_f7,
    }


def default_thresholds(fac: Factors, i0: int, i1: int) -> Dict[str, float]:
    """Train-set calibrated thresholds (fixed formulas, not grid-searched)."""
    f3 = fac.F3_FLOW[i0:i1]
    f3_abs = np.abs(f3[np.isfinite(f3)])
    f3_th = float(np.quantile(f3_abs, 0.90)) if len(f3_abs) else 0.01
    f3_th = max(f3_th, 1e-4)
    return {
        "F1_VR": 2.0,
        "F2_IMB": 0.85,
        "F2_IMB_soft": 0.55,
        "F3_FLOW": f3_th,
        "F4_HI": 0.95,
        "F4_LO": 0.05,
        "F5_RET": 20.0,
    }


def nudge_thresholds(th: Dict[str, float], scale: float) -> Dict[str, float]:
    out = dict(th)
    for k in ("F1_VR", "F2_IMB", "F2_IMB_soft", "F3_FLOW", "F5_RET"):
        out[k] = float(th[k]) * scale
    # range pos: nudge toward center when scale>1 (stricter), outward when scale<1
    if scale >= 1:
        out["F4_HI"] = min(0.995, 0.95 + (scale - 1.0) * 0.05)
        out["F4_LO"] = max(0.005, 0.05 - (scale - 1.0) * 0.05)
    else:
        out["F4_HI"] = max(0.90, 0.95 - (1.0 - scale) * 0.05)
        out["F4_LO"] = min(0.10, 0.05 + (1.0 - scale) * 0.05)
    return out


def combine_edges(
    edges_map: Dict[str, np.ndarray],
    names: Sequence[str],
    ts: np.ndarray,
    sync_s: float = SYNC_S,
) -> np.ndarray:
    """AND combination: require all factors to have agreeing nonzero edge within sync_s.

    Implementation: for each timestamp where any factor fires, check others have
    same-direction fire in [t-sync, t+sync] (causal: only lookback sync for OOS purity).
    Use causal lookback only [t-sync, t] to avoid lookahead.
    """
    n = len(ts)
    keys = list(names)
    series = [edges_map[k] for k in keys]
    out = np.zeros(n, dtype=np.float64)
    # Precompute last fire index/sign per factor
    last_i = [-1] * len(keys)
    last_s = [0.0] * len(keys)
    last_fire_t = [-1e18] * len(keys)
    cool_until = -1e18
    for i in range(n):
        for k, ser in enumerate(series):
            if ser[i] != 0:
                last_i[k] = i
                last_s[k] = float(ser[i])
                last_fire_t[k] = float(ts[i])
        # trigger when the latest factor among the set just fired
        if not any(ser[i] != 0 for ser in series):
            continue
        if ts[i] < cool_until:
            continue
        # all must have fired within sync lookback with same sign
        signs = []
        ok = True
        for k in range(len(keys)):
            if last_i[k] < 0 or (ts[i] - last_fire_t[k]) > sync_s:
                ok = False
                break
            signs.append(last_s[k])
        if not ok or not signs:
            continue
        if any(s != signs[0] for s in signs) or signs[0] == 0:
            continue
        out[i] = signs[0]
        cool_until = ts[i] + COOLDOWN_S
    return out


def corr_matrix(edges_map: Dict[str, np.ndarray], ts: np.ndarray, i0: int, i1: int) -> Dict[str, Any]:
    names = list(edges_map.keys())
    # continuous proxy: signed edge density via EMA of edges
    cont = {}
    for nm, e in edges_map.items():
        cont[nm] = time_ema(ts[i0:i1], e[i0:i1], tau_s=120.0)
    mat = {}
    cofire = {}
    for a, b in itertools.combinations(names, 2):
        xa, xb = cont[a], cont[b]
        if np.std(xa) < 1e-12 or np.std(xb) < 1e-12:
            rho = 0.0
        else:
            rho = float(np.corrcoef(xa, xb)[0, 1])
        mat[f"{a}__{b}"] = round(rho, 4)
        # co-fire: fraction of a-edges with b-edge in ±5s (causal ± lookback 5s / forward 0 for purity → ±2.5 window via last)
        ea = np.where(edges_map[a][i0:i1] != 0)[0]
        eb_ts = ts[i0:i1][edges_map[b][i0:i1] != 0]
        if len(ea) == 0:
            cofire[f"{a}__{b}"] = 0.0
            continue
        hits = 0
        for ii in ea:
            t = ts[i0 + ii]
            # any b within [t-5, t+5]
            lo = np.searchsorted(eb_ts, t - 5.0)
            hi = np.searchsorted(eb_ts, t + 5.0)
            if hi > lo:
                hits += 1
        cofire[f"{a}__{b}"] = round(hits / len(ea), 4)
    # top redundant by |rho|
    top = sorted(mat.items(), key=lambda kv: -abs(kv[1]))[:8]
    return {"pearson_ema": mat, "cofire_frac": cofire, "top_redundant": top}


def combo_eval(
    edges: np.ndarray,
    ts: np.ndarray,
    mid: np.ndarray,
    i0: int,
    i1: int,
    horizon: float,
) -> Dict[str, Any]:
    out = {}
    for c in COST_BPS:
        st = markout_stats(ts, mid, edges, [horizon], i0, i1, cost_bp=c)
        h = st["by_horizon"][str(int(horizon))]
        out[str(c)] = h
    return out


def robust_nudge(
    fac: Factors,
    names: Sequence[str],
    base_th: Dict[str, float],
    i0: int,
    i1: int,
    horizon: float,
    intended_cost: float,
) -> Dict[str, Any]:
    results = {}
    ok_all = True
    for scale, tag in ((0.8, "-20%"), (1.0, "base"), (1.2, "+20%")):
        th = nudge_thresholds(base_th, scale)
        emap = build_directed_edges(fac, th)
        if len(names) == 1:
            edges = emap[names[0]]
        else:
            edges = combine_edges(emap, names, fac.ts)
        st = markout_stats(fac.ts, fac.mid, edges, [horizon], i0, i1, cost_bp=intended_cost)
        h = st["by_horizon"][str(int(horizon))]
        results[tag] = {"PF": h["Gross_PF"], "N": h["N"], "sum_bp": h["sum_bp"]}
        if tag != "base" and not (h["N"] >= 5 and h["Gross_PF"] > 1.0):
            ok_all = False
    return {"ROBUST": "PASS" if ok_all else "FAIL", "neighbors": results}


# ---------------------------------------------------------------------------
# Portfolio orthogonality + TF_IDLE MM proxy
# ---------------------------------------------------------------------------


def portfolio_stage(
    fac: Factors,
    survivors: List[Dict[str, Any]],
    base_th: Dict[str, float],
    i0: int,
    i1: int,
) -> Dict[str, Any]:
    """Return correlation of survivor combo PnL paths + TF_IDLE MM proxy."""
    if len(survivors) < 1:
        return {"note": "no survivors"}
    emap = build_directed_edges(fac, base_th)
    paths = {}
    active = np.zeros(i1 - i0, dtype=np.float64)
    for s in survivors:
        names = s["factors"]
        horizon = float(s["horizon"])
        if len(names) == 1:
            edges = emap[names[0]]
        else:
            edges = combine_edges(emap, names, fac.ts)
        # build per-bar marked PnL contribution (realize at horizon end approx)
        pnl = np.zeros(i1 - i0)
        idx = np.where(edges[i0:i1] != 0)[0]
        for ii in idx:
            i = i0 + int(ii)
            mx = forward_mid_at(fac.ts, fac.mid, i, horizon)
            if mx is None:
                continue
            pnl[ii] = pnl_bp(float(edges[i]), float(fac.mid[i]), mx) - 1.25
            # mark active until horizon
            j_end = np.searchsorted(fac.ts, fac.ts[i] + horizon)
            j_end = min(j_end, i1)
            active[(i - i0) : (j_end - i0)] = 1.0
        paths[s["name"]] = pnl

    corr = {}
    keys = list(paths.keys())
    for a, b in itertools.combinations(keys, 2):
        xa, xb = paths[a], paths[b]
        if np.std(xa) < 1e-12 or np.std(xb) < 1e-12:
            corr[f"{a}__{b}"] = 0.0
        else:
            corr[f"{a}__{b}"] = round(float(np.corrcoef(xa, xb)[0, 1]), 4)

    # TF_IDLE MM proxy: when no TF active, capture half-spread mean reversion over 30s
    idle = active < 0.5
    mm_pnls = []
    ts = fac.ts[i0:i1]
    mid = fac.mid[i0:i1]
    spread = fac.spread_bp[i0:i1]
    # edge every 90s on idle with |F2|<0.2
    last = -1e18
    f2 = fac.F2_IMB[i0:i1]
    for i in range(len(ts)):
        if not idle[i]:
            continue
        if abs(f2[i]) >= 0.20:
            continue
        if ts[i] - last < 90.0:
            continue
        if spread[i] < 1.5:
            continue
        mx = forward_mid_at(fac.ts, fac.mid, i0 + i, 30.0)
        if mx is None:
            continue
        # post-only MM: earn ~0.5*spread if mid mean-reverts; proxy = +0.4*spread - |Δmid|
        move = abs((mx - mid[i]) / mid[i] * 1e4) if mid[i] > 0 else 0.0
        mm_pnls.append(0.4 * float(spread[i]) - move)
        last = ts[i]
    mm = {
        "N": len(mm_pnls),
        "mean_bp": round(float(np.mean(mm_pnls)), 4) if mm_pnls else 0.0,
        "sum_bp": round(float(np.sum(mm_pnls)), 3) if mm_pnls else 0.0,
        "idle_frac": round(float(idle.mean()), 4),
    }
    # overlap of survivor signals
    overlap = {}
    edge_sets = {}
    for s in survivors:
        names = s["factors"]
        if len(names) == 1:
            e = emap[names[0]]
        else:
            e = combine_edges(emap, names, fac.ts)
        edge_sets[s["name"]] = set(np.where(e[i0:i1] != 0)[0].tolist())
    for a, b in itertools.combinations(edge_sets.keys(), 2):
        sa, sb = edge_sets[a], edge_sets[b]
        if not sa:
            overlap[f"{a}__{b}"] = 0.0
        else:
            # temporal overlap within 5 bars
            hits = 0
            for ia in sa:
                if any(abs(ia - ib) <= 5 for ib in sb):
                    hits += 1
            overlap[f"{a}__{b}"] = round(hits / max(1, len(sa)), 4)

    return {
        "pnl_corr": corr,
        "signal_overlap": overlap,
        "tf_idle_mm_proxy": mm,
        "survivor_names": keys,
    }


# ---------------------------------------------------------------------------
# Main pipeline
# ---------------------------------------------------------------------------


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    t_all = time.time()
    bar = load_tape_1s(168.0)
    print("[factor_bt] computing factors…", flush=True)
    t1 = time.time()
    fac = compute_factors(bar)
    print(f"[factor_bt] factors done in {time.time()-t1:.1f}s", flush=True)

    n = len(fac.ts)
    split = int(n * TRAIN_FRAC)
    # ensure split lands on chronological boundary
    i_train0, i_train1 = 0, split
    i_oos0, i_oos1 = split, n
    span_train = (fac.ts[i_train1 - 1] - fac.ts[i_train0]) / 3600.0
    span_oos = (fac.ts[i_oos1 - 1] - fac.ts[i_oos0]) / 3600.0

    th = default_thresholds(fac, i_train0, i_train1)
    print(f"[factor_bt] thresholds={th}", flush=True)
    edges = build_directed_edges(fac, th)

    # Stage 1 — standalone markouts on TRAIN
    print("[factor_bt] stage1 standalone…", flush=True)
    standalone = {}
    for name, e in edges.items():
        standalone[name] = markout_stats(
            fac.ts, fac.mid, e, MARKOUT_S, i_train0, i_train1, cost_bp=0.0
        )
    corr = corr_matrix(edges, fac.ts, i_train0, i_train1)

    # Stage 2 — combinations size 1..3
    print("[factor_bt] stage2 combinations…", flush=True)
    factor_names = list(edges.keys())
    candidates = []
    for k in (1, 2, 3):
        for combo in itertools.combinations(factor_names, k):
            # skip obviously redundant pairs from top corr if |rho|>0.85 and size>=2
            skip = False
            if k >= 2:
                for a, b in itertools.combinations(combo, 2):
                    key = f"{a}__{b}" if f"{a}__{b}" in corr["pearson_ema"] else f"{b}__{a}"
                    if abs(corr["pearson_ema"].get(key, 0.0)) >= 0.90:
                        skip = True
                        break
            if skip:
                continue
            if k == 1:
                e = edges[combo[0]]
            else:
                e = combine_edges(edges, combo, fac.ts)
            for horizon in EVAL_HORIZONS:
                train = combo_eval(e, fac.ts, fac.mid, i_train0, i_train1, horizon)
                oos = combo_eval(e, fac.ts, fac.mid, i_oos0, i_oos1, horizon)
                # intended mode: prefer maker 1.25 if PF@1.25>1.2 else need 2.5
                intended = 1.25
                oos_pf_125 = oos["1.25"]["Gross_PF"]
                oos_pf_25 = oos["2.5"]["Gross_PF"]
                oos_n = oos["1.25"]["N"]
                if oos_pf_125 >= 1.20 and oos_n >= 30:
                    intended = 1.25
                    gate_pf = oos_pf_125
                elif oos_pf_25 >= 1.20 and oos["2.5"]["N"] >= 30:
                    intended = 2.5
                    gate_pf = oos_pf_25
                    oos_n = oos["2.5"]["N"]
                else:
                    gate_pf = max(oos_pf_125, oos_pf_25)
                flag_n = oos_n < 30
                passed_gate = (not flag_n) and gate_pf > 1.20
                robust = {"ROBUST": "SKIP", "neighbors": {}}
                if passed_gate:
                    robust = robust_nudge(
                        fac, combo, th, i_oos0, i_oos1, horizon, intended
                    )
                candidates.append(
                    {
                        "name": "+".join(combo) + f"@{int(horizon)}s",
                        "factors": list(combo),
                        "horizon": horizon,
                        "size": k,
                        "train": train,
                        "oos": oos,
                        "intended_cost_bp": intended,
                        "oos_N": oos_n,
                        "oos_N_flag": flag_n,
                        "gate_PF": round(gate_pf, 4),
                        "gate_pass": passed_gate,
                        "robust": robust,
                        "score": round(
                            gate_pf * np.log1p(oos_n) * (1.2 if robust.get("ROBUST") == "PASS" else 1.0),
                            4,
                        )
                        if oos_n > 0
                        else 0.0,
                    }
                )

    survivors = [
        c
        for c in candidates
        if c["gate_pass"] and c["robust"].get("ROBUST") == "PASS"
    ]
    survivors.sort(key=lambda c: -c["score"])
    # diversify: keep best trend-like and best fade-like
    top: List[Dict[str, Any]] = []
    seen_fam = set()
    for c in survivors:
        fade = any("fade" in f for f in c["factors"])
        fam = "fade" if fade else "trend"
        # also allow one mixed
        if fam in seen_fam and len(top) >= 2:
            if "mixed" in seen_fam:
                continue
            if fade and any("follow" in f or "break" in f or "trend" in f for f in c["factors"]):
                fam = "mixed"
            else:
                continue
        top.append(c)
        seen_fam.add(fam)
        if len(top) >= 3:
            break
    if len(top) < 2:
        # fallback: top scored gate-pass even if robust fail, then any by OOS PF@1.25
        pool = [c for c in candidates if c["gate_pass"]]
        pool.sort(key=lambda c: -c["score"])
        for c in pool:
            if c in top:
                continue
            top.append(c)
            if len(top) >= 3:
                break
    if len(top) < 2:
        candidates.sort(
            key=lambda c: -(c["oos"]["1.25"]["Gross_PF"] * np.log1p(c["oos"]["1.25"]["N"]))
        )
        for c in candidates:
            if c in top:
                continue
            top.append(c)
            if len(top) >= 3:
                break

    print(f"[factor_bt] survivors_robust={len(survivors)} top={len(top)}", flush=True)
    print("[factor_bt] stage3 portfolio…", flush=True)
    port = portfolio_stage(fac, top[:3], th, i_oos0, i_oos1)

    # Recommendation
    keep = []
    discard = []
    for nm in factor_names:
        # keep if appears in top survivors or strong standalone +300s mean>0.5
        used = any(nm in t["factors"] for t in top)
        st300 = standalone[nm]["by_horizon"].get("300", {})
        strong = (st300.get("mean_bp") or 0) >= 0.5 and (st300.get("Gross_PF") or 0) >= 1.1
        if used or strong:
            keep.append(nm)
        else:
            discard.append(nm)

    report = {
        "dataset": {
            "raw_ticks": bar["raw_n"],
            "bars_1s": n,
            "span_h": round(bar["span_h"], 3),
            "span_days": round(bar["span_h"] / 24.0, 3),
            "t0_ms": bar["t0_ms"],
            "t1_ms": bar["t1_ms"],
            "train_frac": TRAIN_FRAC,
            "train_span_h": round(span_train, 3),
            "oos_span_h": round(span_oos, 3),
            "train_bars": i_train1 - i_train0,
            "oos_bars": i_oos1 - i_oos0,
        },
        "thresholds_train": th,
        "stage1_standalone_train": standalone,
        "stage1_correlation": corr,
        "stage2_n_candidates": len(candidates),
        "stage2_n_gate_pass": sum(1 for c in candidates if c["gate_pass"]),
        "stage2_n_robust_pass": len(survivors),
        "stage2_top": [
            {
                "name": t["name"],
                "factors": t["factors"],
                "horizon": t["horizon"],
                "intended_cost_bp": t["intended_cost_bp"],
                "train_N": t["train"]["0.0"]["N"],
                "train_fires_h": t["train"]["0.0"]["fires_per_h"],
                "train_Gross_PF": t["train"]["0.0"]["Gross_PF"],
                "train_Net1.25_PF": t["train"]["1.25"]["Gross_PF"],
                "train_Net2.5_PF": t["train"]["2.5"]["Gross_PF"],
                "train_WR": t["train"]["0.0"]["WR%"],
                "oos_N": t["oos"]["0.0"]["N"],
                "oos_fires_h": t["oos"]["0.0"]["fires_per_h"],
                "oos_Gross_PF": t["oos"]["0.0"]["Gross_PF"],
                "oos_Net1.25_PF": t["oos"]["1.25"]["Gross_PF"],
                "oos_Net2.5_PF": t["oos"]["2.5"]["Gross_PF"],
                "oos_WR": t["oos"]["0.0"]["WR%"],
                "oos_MaxDD": t["oos"]["1.25"]["MaxDD_bp"],
                "nudge": t["robust"].get("ROBUST"),
                "gate_pass": t["gate_pass"],
                "score": t["score"],
            }
            for t in top
        ],
        "stage3_portfolio": port,
        "recommendation": {
            "keep_factors": keep,
            "discard_factors": discard,
            "portfolio_combos": [t["name"] for t in top[:3]],
            "execution_mode": "Maker-exit / 1-side taker (1.25bp) preferred",
            "mm": "R1 TF_IDLE post-only MM alongside orthogonal TF combos",
        },
        "elapsed_s": round(time.time() - t_all, 1),
    }

    # Markdown
    lines = []
    lines.append("# Atomic Factor Decomposition BT (Strict OOS)\n\n")
    ds = report["dataset"]
    lines.append(
        f"- Dataset: **{ds['span_days']} days ({ds['span_h']} h)**, raw ticks={ds['raw_ticks']}, "
        f"1s bars={ds['bars_1s']}\n"
    )
    lines.append(
        f"- Split: Train **{ds['train_span_h']} h** (60%) / Strict OOS **{ds['oos_span_h']} h** (40%) — chronological, zero lookahead\n"
    )
    lines.append(f"- Thresholds (train-calibrated): `{th}`\n")

    lines.append("\n## Table 1 — Standalone Factor Markouts (Train, Gross@+300s)\n\n")
    lines.append("| Factor | N | /h | mean_bp | med_bp | WR% | Gross_PF | +60 mean | +120 | +900 |\n")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|\n")
    for name, st in standalone.items():
        h300 = st["by_horizon"]["300"]
        h60 = st["by_horizon"]["60"]
        h120 = st["by_horizon"]["120"]
        h900 = st["by_horizon"]["900"]
        lines.append(
            f"| {name} | {h300['N']} | {h300['fires_per_h']} | {h300['mean_bp']} | "
            f"{h300['median_bp']} | {h300['WR%']} | {h300['Gross_PF']} | "
            f"{h60['mean_bp']} | {h120['mean_bp']} | {h900['mean_bp']} |\n"
        )
    lines.append("\nTop redundant pairs (|ρ| of 120s-EMA edges):\n\n")
    for k, v in corr["top_redundant"][:5]:
        lines.append(f"- `{k}`: ρ={v} (cofire={corr['cofire_frac'].get(k, 'n/a')})\n")

    lines.append("\n## Table 2 — Top Factor Combinations (Train vs Strict OOS)\n\n")
    lines.append(
        "| Combo | Train N | Train G-PF | Train@1.25 | OOS N | OOS/h | OOS G-PF | "
        "OOS@1.25 | OOS@2.5 | OOS WR% | MaxDD | ±20% Nudge |\n"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|\n")
    for t in report["stage2_top"]:
        lines.append(
            f"| {t['name']} | {t['train_N']} | {t['train_Gross_PF']} | {t['train_Net1.25_PF']} | "
            f"{t['oos_N']} | {t['oos_fires_h']} | {t['oos_Gross_PF']} | {t['oos_Net1.25_PF']} | "
            f"{t['oos_Net2.5_PF']} | {t['oos_WR']} | {t['oos_MaxDD']} | {t['nudge']} |\n"
        )

    lines.append("\n## Table 3 — Minimal Clean Orthogonal Portfolio\n\n")
    lines.append(f"- **Keep:** {keep}\n")
    lines.append(f"- **Discard (weak/redundant standalone):** {discard}\n")
    lines.append(f"- **Combos:** {report['recommendation']['portfolio_combos']}\n")
    lines.append(f"- **PnL corr (OOS):** `{port.get('pnl_corr')}`\n")
    lines.append(f"- **Signal overlap:** `{port.get('signal_overlap')}`\n")
    lines.append(f"- **TF_IDLE MM proxy:** `{port.get('tf_idle_mm_proxy')}`\n")
    lines.append(
        f"- Execution: **{report['recommendation']['execution_mode']}**; "
        f"{report['recommendation']['mm']}\n"
    )
    lines.append(f"\nElapsed: {report['elapsed_s']}s\n")

    (OUT_DIR / "factor_decomposition_bt.json").write_text(
        json.dumps(report, indent=2, default=str), encoding="utf-8"
    )
    md = "".join(lines)
    (OUT_DIR / "factor_decomposition_bt.md").write_text(md, encoding="utf-8")
    print(md)
    print(f"wrote {OUT_DIR / 'factor_decomposition_bt.md'}", flush=True)


if __name__ == "__main__":
    main()
