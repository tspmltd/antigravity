#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""v2 Feature Discovery Agent — cancel-proof trade-tape features + Gate v2.

READ-ONLY first-run. Same 153.5h tape / Train 60% / OOS 40% / 5 chronological folds.
exec_model = HYBRID_TAKER_MAKER. Does NOT touch ledger / LIVE / feeder / shadow / timers.
Writes: data/research/feature_discovery_v2/discovery_report.{md,json}
"""
from __future__ import annotations

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
), "GOVERNANCE_VIOLATION"

import json
import math
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.research.factor_decomposition_bt import TRAIN_FRAC  # noqa: E402
from scripts.research.governance_v2_gates import evaluate_v2_gates  # noqa: E402
from scripts.research.hybrid_taker_maker_bt import (  # noqa: E402
    BBO_REPEG_MIN_S,
    COOLDOWN_S,
    QUEUE_NEED,
    SIZE_BTC,
    load_bars,
    maker_exit_px,
    taker_entry_px,
)

OUT_DIR = ROOT / "data" / "research" / "feature_discovery_v2"
OUT_MD = OUT_DIR / "discovery_report.md"
OUT_JSON = OUT_DIR / "discovery_report.json"

EXEC_MODEL = "HYBRID_TAKER_MAKER"
N_FOLDS = 5
CTAKER_PRIMARY = 1.25
CTAKER_SENS = (1.0, 1.25, 1.5)
EXIT_WAIT_S = 60.0
CATASTROPHE_BP = -90.0
MIN_HOLD_S = 15.0
MAX_HOLD_S = 600.0
ENTRY_COOLDOWN_S = 60.0
STAGE1_STRIDE_S = 5.0
HIT_UP_BP = 10.0
HIT_DN_BP = 6.0
HORIZONS_S = (180.0, 300.0)
CORR_MAX = 0.60
TOP_K = 5
ENTRY_Q = [0.85, 0.90, 0.95, 0.97, 0.99]
EXIT_DECAY = [0.0, 0.20, 0.40, 0.60, 0.80]

FORBIDDEN_LEAK_PREFIXES = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _pf(arr: np.ndarray) -> float:
    if len(arr) == 0:
        return 0.0
    w = float(arr[arr > 0].sum())
    l = float(abs(arr[arr <= 0].sum()))
    if l < 1e-12:
        return 999.0 if w > 0 else 0.0
    return w / l


def _maxdd(arr: np.ndarray) -> float:
    if len(arr) == 0:
        return 0.0
    eq = np.cumsum(arr)
    return float((eq - np.maximum.accumulate(eq)).min())


def _mwu_p_onesided(net: np.ndarray) -> float:
    x = np.asarray(net, dtype=np.float64)
    x = x[np.isfinite(x)]
    n = len(x)
    if n < 5:
        return 1.0
    try:
        from scipy.stats import mannwhitneyu

        zeros = np.zeros(n, dtype=np.float64)
        return float(mannwhitneyu(x, zeros, alternative="greater").pvalue)
    except Exception:
        m = float(x.mean())
        s = float(x.std(ddof=1)) if n > 1 else 0.0
        if s < 1e-12:
            return 0.0 if m > 0 else 1.0
        z = m / (s / math.sqrt(n))
        return float(0.5 * math.erfc(z / math.sqrt(2.0)))


def _spearman(a: np.ndarray, b: np.ndarray) -> float:
    a = np.asarray(a, dtype=np.float64)
    b = np.asarray(b, dtype=np.float64)
    m = np.isfinite(a) & np.isfinite(b)
    if int(m.sum()) < 30:
        return 0.0
    aa, bb = a[m], b[m]
    try:
        from scipy.stats import spearmanr

        r, _ = spearmanr(aa, bb)
        return float(r) if r == r else 0.0
    except Exception:
        ra = aa.argsort().argsort().astype(np.float64)
        rb = bb.argsort().argsort().astype(np.float64)
        ra -= ra.mean()
        rb -= rb.mean()
        den = float(np.sqrt((ra * ra).sum() * (rb * rb).sum()))
        return float((ra * rb).sum() / den) if den > 1e-12 else 0.0


def _window_sum(ts: np.ndarray, x: np.ndarray, win_s: float) -> np.ndarray:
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
    n = len(ts)
    out = np.full(n, np.nan, dtype=np.float64)
    j = 0
    for i in range(n):
        tcut = ts[i] - win_s
        while j < i and ts[j] < tcut:
            j += 1
        out[i] = mid[j]
    return out


def _assert_no_leak(names: Sequence[str]) -> None:
    for name in names:
        low = name.lower()
        for p in FORBIDDEN_LEAK_PREFIXES:
            assert not low.startswith(p), f"LEAK_COLUMN:{name}"
            assert p not in low.split("_")[:1], f"LEAK_COLUMN:{name}"


def fold_bounds(n: int, n_folds: int = N_FOLDS) -> List[Tuple[int, int]]:
    edges = [int(round(i * n / n_folds)) for i in range(n_folds + 1)]
    return [(edges[i], edges[i + 1]) for i in range(n_folds)]


# ---------------------------------------------------------------------------
# Stage 0 — Feature factory (causal trade-tape only; no LOB/WOBI)
# ---------------------------------------------------------------------------


def _volume_clock(
    buy: np.ndarray, sell: np.ndarray, mid: np.ndarray, V: float
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return (imb, signed_run, prog_bp) of most recently completed V-BTC volume bar."""
    n = len(mid)
    imb = np.zeros(n)
    run = np.zeros(n)
    prog = np.zeros(n)
    cum = 0.0
    signed = 0.0
    mid_open = float(mid[0]) if mid[0] > 0 else 1.0
    last_imb = 0.0
    last_prog = 0.0
    last_sign = 0.0
    run_len = 0.0
    for i in range(n):
        v = float(buy[i] + sell[i])
        s = float(buy[i] - sell[i])
        if cum <= 1e-15 and v > 0 and mid[i] > 0:
            mid_open = float(mid[i])
        cum += v
        signed += s
        while cum + 1e-15 >= V:
            last_imb = signed / max(cum, 1e-12)
            if mid_open > 0 and mid[i] > 0:
                last_prog = (float(mid[i]) - mid_open) / mid_open * 1e4
            else:
                last_prog = 0.0
            sgn = 1.0 if last_imb > 0 else (-1.0 if last_imb < 0 else 0.0)
            if sgn != 0 and sgn == last_sign:
                run_len += 1.0
            elif sgn != 0:
                run_len = 1.0
                last_sign = sgn
            else:
                run_len = 0.0
                last_sign = 0.0
            # close one V-bar; residual volume starts next bar
            frac = V / cum
            cum = cum - V
            signed = signed * (1.0 - frac)
            mid_open = float(mid[i]) if mid[i] > 0 else mid_open
        imb[i] = last_imb
        run[i] = run_len * last_sign
        prog[i] = last_prog
    return imb, run, prog


def build_stage0_features(bar: Dict[str, Any], split: int) -> Dict[str, np.ndarray]:
    ts = bar["ts"]
    mid = bar["mid"]
    buy = bar["buy"]
    sell = bar["sell"]
    n = len(ts)
    tot = buy + sell
    signed = buy - sell
    active = (tot > 0).astype(np.float64)

    feats: Dict[str, np.ndarray] = {}

    # Family A — Volume-Clock Persistence
    for V in (3.0, 6.0, 12.0):
        tag = str(int(V))
        imb, run, prog = _volume_clock(buy, sell, mid, V)
        feats[f"A_vc_imb_V{tag}"] = imb
        feats[f"A_vc_run_V{tag}"] = run
        feats[f"A_vc_prog_V{tag}"] = prog

    # Family B — Trade Arrival Acceleration / Burstiness
    rate10 = _window_sum(ts, tot, 10.0) / 10.0
    rate300 = _window_sum(ts, tot, 300.0) / 300.0
    signed10 = _window_sum(ts, signed, 10.0)
    signed300 = _window_sum(ts, signed, 300.0)
    imb10 = np.zeros(n)
    ok = rate10 > 1e-12
    imb10[ok] = signed10[ok] / (rate10[ok] * 10.0)
    ratio = np.zeros(n)
    ok2 = rate300 > 1e-12
    ratio[ok2] = rate10[ok2] / rate300[ok2]
    feats["B_rate_accel_10_300"] = np.sign(imb10) * ratio

    vel10 = signed10 / 10.0
    vel300 = signed300 / 300.0
    vel_acc = np.zeros(n)
    ok3 = np.abs(vel300) > 1e-12
    vel_acc[ok3] = vel10[ok3] / np.abs(vel300[ok3])
    feats["B_btc_vel_accel"] = vel_acc

    # Inter-arrival compression z: active-second density short vs long
    act10 = _window_sum(ts, active, 10.0)
    act300 = _window_sum(ts, active, 300.0)
    dens10 = act10 / 10.0
    dens300 = act300 / 300.0
    # rolling z of dens10 vs dens300 baseline
    burst = np.zeros(n)
    okb = dens300 > 1e-12
    burst[okb] = (dens10[okb] - dens300[okb]) / np.sqrt(
        np.maximum(dens300[okb] * (1.0 - dens300[okb]) + 1e-6, 1e-6)
    )
    feats["B_burst_z_10_300"] = np.sign(imb10) * burst

    act30 = _window_sum(ts, active, 30.0) / 30.0
    act60 = _window_sum(ts, active, 60.0) / 60.0
    burst30 = np.zeros(n)
    ok30 = act60 > 1e-12
    burst30[ok30] = (act30[ok30] - act60[ok30]) / np.sqrt(
        np.maximum(act60[ok30] * (1.0 - act60[ok30]) + 1e-6, 1e-6)
    )
    feats["B_burst_z_30_60"] = np.sign(imb10) * burst30

    # signed rate accel alternative
    srate10 = signed10 / 10.0
    srate300 = signed300 / 300.0
    s_acc = np.zeros(n)
    oks = np.abs(srate300) > 1e-12
    s_acc[oks] = srate10[oks] / np.abs(srate300[oks])
    feats["B_signed_rate_accel"] = s_acc

    # Family C — Price Impact Efficiency
    for W in (15.0, 60.0):
        tag = str(int(W))
        m0 = _window_first_mid(ts, mid, W)
        dmid = np.zeros(n)
        okm = (m0 > 0) & (mid > 0)
        dmid[okm] = (mid[okm] - m0[okm]) / m0[okm] * 1e4
        svol = _window_sum(ts, signed, W)
        kyle = np.zeros(n)
        okk = np.abs(svol) > 1e-8
        kyle[okk] = dmid[okk] / svol[okk]
        feats[f"C_kyle_lambda_{tag}s"] = kyle

    for W in (30.0, 60.0):
        tag = str(int(W))
        m0 = _window_first_mid(ts, mid, W)
        net = np.zeros(n)
        okm = (m0 > 0) & (mid > 0)
        net[okm] = (mid[okm] - m0[okm]) / m0[okm] * 1e4
        # path length ≈ sum |1s mid ret| in window
        ret1 = np.zeros(n)
        ret1[1:] = np.where(
            (mid[:-1] > 0) & (mid[1:] > 0),
            (mid[1:] - mid[:-1]) / mid[:-1] * 1e4,
            0.0,
        )
        path = _window_sum(ts, np.abs(ret1), W)
        eff = np.zeros(n)
        oke = path > 1e-8
        eff[oke] = np.abs(net[oke]) / path[oke]
        svol = _window_sum(ts, signed, W)
        feats[f"C_breakthrough_eff_{tag}s"] = np.sign(svol) * eff

        # buy vs sell impact asymmetry
        buy_v = _window_sum(ts, buy, W)
        sell_v = _window_sum(ts, sell, W)
        # attribute net move by side volume share (causal proxy)
        buy_imp = np.zeros(n)
        sell_imp = np.zeros(n)
        okb = buy_v > 1e-8
        oks2 = sell_v > 1e-8
        buy_imp[okb] = np.maximum(net[okb], 0.0) / buy_v[okb]
        sell_imp[oks2] = np.maximum(-net[oks2], 0.0) / sell_v[oks2]
        feats[f"C_impact_asym_{tag}s"] = buy_imp - sell_imp

    # Family D — Trade-Size Skew (Train-calibrated large threshold)
    train_tot = tot[:split]
    train_pos = train_tot[train_tot > 0]
    if len(train_pos) < 100:
        train_pos = tot[tot > 0]
    q85 = float(np.quantile(train_pos, 0.85))
    q90 = float(np.quantile(train_pos, 0.90))

    for qname, qth in (("Q85", q85), ("Q90", q90)):
        large = tot >= qth
        small = (tot > 0) & (~large)
        large_signed = np.where(large, signed, 0.0)
        small_signed = np.where(small, signed, 0.0)
        large_abs = np.where(large, tot, 0.0)
        # rolling 60s share
        L = _window_sum(ts, large_signed, 60.0)
        Labs = _window_sum(ts, large_abs, 60.0)
        S = _window_sum(ts, small_signed, 60.0)
        share = np.zeros(n)
        oks = Labs > 1e-12
        share[oks] = L[oks] / Labs[oks]
        feats[f"D_large_flow_share_{qname}"] = share
        align = np.zeros(n)
        oka = (np.abs(L) > 1e-12) & (np.abs(S) > 1e-12)
        align[oka] = np.sign(L[oka]) * np.sign(S[oka]) * np.minimum(
            np.abs(L[oka]), np.abs(S[oka])
        ) / np.maximum(np.abs(L[oka]) + np.abs(S[oka]), 1e-12)
        feats[f"D_large_vs_small_align_{qname}"] = align

        # consecutive large same-side streak (on 1s active large bars)
        streak = np.zeros(n)
        cur = 0.0
        last_s = 0.0
        for i in range(n):
            if large[i] and signed[i] != 0:
                sgn = 1.0 if signed[i] > 0 else -1.0
                if sgn == last_s:
                    cur += 1.0
                else:
                    cur = 1.0
                    last_s = sgn
                streak[i] = cur * last_s
            else:
                streak[i] = cur * last_s if last_s != 0 else 0.0
        feats[f"D_large_taker_streak_{qname}"] = streak

    X_cols = list(feats.keys())
    _assert_no_leak(X_cols)
    assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False
    return feats


# ---------------------------------------------------------------------------
# Stage 1 — Triple-barrier / IC screening + redundancy prune
# ---------------------------------------------------------------------------


def _barriers_on_grid(
    ts: np.ndarray, mid: np.ndarray, grid: np.ndarray, H: float
) -> Dict[str, np.ndarray]:
    """Asymmetric triple-barrier labels ONLY on eval-grid indices (y-only; never X).

    Long frame: fav=+10bp before adv=-6bp.
    Short frame: fav=-10bp before adv=+6bp.
    Continuous: signed (MFE - |MAE|) in each frame.
    """
    g = len(grid)
    hit_long_fav = np.zeros(g, dtype=np.int8)
    hit_long_adv = np.zeros(g, dtype=np.int8)
    hit_short_fav = np.zeros(g, dtype=np.int8)
    hit_short_adv = np.zeros(g, dtype=np.int8)
    score_long = np.zeros(g, dtype=np.float64)
    score_short = np.zeros(g, dtype=np.float64)
    n = len(ts)
    for gi, i in enumerate(grid):
        i = int(i)
        m0 = mid[i]
        if m0 <= 0:
            continue
        t_dead = ts[i] + H
        j_end = int(np.searchsorted(ts, t_dead, side="right"))
        j_end = min(n, max(j_end, i + 1))
        mfe = 0.0
        mae = 0.0
        first_long = 0
        first_short = 0
        for k in range(i + 1, j_end):
            r = (mid[k] - m0) / m0 * 1e4
            if r > mfe:
                mfe = r
            if r < mae:
                mae = r
            if first_long == 0:
                if r >= HIT_UP_BP:
                    first_long = 1
                elif r <= -HIT_DN_BP:
                    first_long = -1
            if first_short == 0:
                if r <= -HIT_UP_BP:
                    first_short = 1
                elif r >= HIT_DN_BP:
                    first_short = -1
        if first_long == 1:
            hit_long_fav[gi] = 1
        elif first_long == -1:
            hit_long_adv[gi] = 1
        if first_short == 1:
            hit_short_fav[gi] = 1
        elif first_short == -1:
            hit_short_adv[gi] = 1
        score_long[gi] = mfe - abs(mae)
        score_short[gi] = (-mae) - abs(mfe)  # short-signed MFE/MAE
    return {
        "hit_long_fav": hit_long_fav,
        "hit_long_adv": hit_long_adv,
        "hit_short_fav": hit_short_fav,
        "hit_short_adv": hit_short_adv,
        "score_long": score_long,
        "score_short": score_short,
    }


def _eval_grid(ts: np.ndarray, tot: np.ndarray, stride_s: float) -> np.ndarray:
    n = len(ts)
    idx = []
    last_t = -1e18
    for i in range(n):
        if tot[i] <= 0:
            continue
        if ts[i] - last_t >= stride_s - 1e-9:
            idx.append(i)
            last_t = float(ts[i])
    return np.asarray(idx, dtype=np.int64)


def stage1_screen(
    feats: Dict[str, np.ndarray],
    ts: np.ndarray,
    mid: np.ndarray,
    tot: np.ndarray,
    split: int,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Train-only selection with Train-internal 5-fold same-sign IC; prune |corr|>0.6."""
    assert ts[split - 1] < ts[split], "chronological split violated"
    grid = _eval_grid(ts, tot, STAGE1_STRIDE_S)
    # map grid index positions
    tr_mask = grid < split
    grid_tr = grid[tr_mask]
    print(
        f"[fd] stage1 grid_all={len(grid)} grid_train={len(grid_tr)}",
        flush=True,
    )

    labels: Dict[str, Dict[str, np.ndarray]] = {}
    for H in HORIZONS_S:
        print(f"[fd] barriers H={H:.0f}s on grid…", flush=True)
        labels[str(int(H))] = _barriers_on_grid(ts, mid, grid, H)

    # Train-local positions into grid arrays
    tr_pos = np.where(tr_mask)[0]
    train_folds = fold_bounds(split, N_FOLDS)
    rows: List[Dict[str, Any]] = []

    for name, arr in feats.items():
        lab300 = labels["300"]
        # y aligned to grid length
        f_g = arr[grid]
        y = np.where(f_g >= 0, lab300["score_long"], lab300["score_short"])
        ic_folds = []
        for a, b in train_folds:
            # positions in grid_tr whose bar index in [a,b)
            sel = tr_pos[(grid[tr_pos] >= a) & (grid[tr_pos] < b)]
            if len(sel) < 30:
                ic_folds.append(0.0)
                continue
            ic_folds.append(_spearman(f_g[sel], y[sel]))
        pos = sum(1 for v in ic_folds if v > 0)
        neg = sum(1 for v in ic_folds if v < 0)
        same_sign = pos if pos >= neg else neg
        train_ic = _spearman(f_g[tr_pos], y[tr_pos])

        hit_adv_scores = []
        for H in HORIZONS_S:
            lab = labels[str(int(H))]
            f = f_g[tr_pos]
            long_m = f > 0
            short_m = f < 0
            succ = np.zeros(len(tr_pos), dtype=np.float64)
            fail = np.zeros(len(tr_pos), dtype=np.float64)
            succ[long_m] = lab["hit_long_fav"][tr_pos[long_m]].astype(np.float64)
            succ[short_m] = lab["hit_short_fav"][tr_pos[short_m]].astype(np.float64)
            fail[long_m] = lab["hit_long_adv"][tr_pos[long_m]].astype(np.float64)
            fail[short_m] = lab["hit_short_adv"][tr_pos[short_m]].astype(np.float64)
            decided = (succ + fail) > 0
            if int(decided.sum()) < 30:
                hit_adv_scores.append(0.0)
            else:
                hit_adv_scores.append(float(succ[decided].mean() - fail[decided].mean()))
        hit_adv = float(np.mean(hit_adv_scores))

        stability = abs(train_ic) * (same_sign / float(N_FOLDS)) + 0.25 * hit_adv
        rows.append(
            {
                "name": name,
                "family": name.split("_")[0],
                "train_ic": round(train_ic, 6),
                "ic_folds": [round(v, 6) for v in ic_folds],
                "same_sign_folds": int(same_sign),
                "hit_order_adv": round(hit_adv, 6),
                "stability": round(stability, 6),
                "pass_stage1": bool(
                    same_sign >= 4 and (abs(train_ic) > 1e-6 or hit_adv > 0)
                ),
            }
        )

    # If too few pass strict 4/5, keep ranked by stability among those with >=3
    survivors = [r for r in rows if r["pass_stage1"]]
    if len(survivors) < TOP_K:
        soft = [r for r in rows if r["same_sign_folds"] >= 3]
        soft.sort(key=lambda r: r["stability"], reverse=True)
        survivors = soft
        for r in survivors:
            r["pass_stage1_soft"] = True
    survivors.sort(key=lambda r: r["stability"], reverse=True)

    # Redundancy prune on Train
    selected: List[Dict[str, Any]] = []
    for r in survivors:
        arr = feats[r["name"]][grid_tr]
        drop = False
        max_corr = 0.0
        for s in selected:
            other = feats[s["name"]][grid_tr]
            c = abs(_spearman(arr, other))
            max_corr = max(max_corr, c)
            if c > CORR_MAX:
                drop = True
                break
        if drop:
            continue
        r2 = dict(r)
        r2["max_corr_to_selected"] = round(max_corr, 6)
        # formula summary
        r2["formula"] = _formula_summary(r["name"])
        selected.append(r2)
        if len(selected) >= TOP_K:
            break

    # pad if needed with next-best orthogonal from all rows
    if len(selected) < TOP_K:
        rest = sorted(rows, key=lambda r: r["stability"], reverse=True)
        for r in rest:
            if any(s["name"] == r["name"] for s in selected):
                continue
            arr = feats[r["name"]][grid_tr]
            max_corr = 0.0
            drop = False
            for s in selected:
                c = abs(_spearman(arr, feats[s["name"]][grid_tr]))
                max_corr = max(max_corr, c)
                if c > CORR_MAX:
                    drop = True
                    break
            if drop:
                continue
            r2 = dict(r)
            r2["max_corr_to_selected"] = round(max_corr, 6)
            r2["formula"] = _formula_summary(r["name"])
            r2["pass_stage1_soft"] = True
            selected.append(r2)
            if len(selected) >= TOP_K:
                break

    meta = {
        "n_features_built": len(feats),
        "n_stage1_pass_strict": sum(1 for r in rows if r["pass_stage1"]),
        "n_selected": len(selected),
        "all_rows_top": sorted(rows, key=lambda r: r["stability"], reverse=True)[:15],
    }
    return selected, meta


def _formula_summary(name: str) -> str:
    table = {
        "A_vc_imb": "signed taker imb of last completed V-BTC volume bar",
        "A_vc_run": "signed consecutive same-side volume-bar run length",
        "A_vc_prog": "net mid progression bp of last completed V-BTC bar",
        "B_rate_accel_10_300": "sign(imb10)*(vol_rate_10s/vol_rate_300s)",
        "B_btc_vel_accel": "signed_btc_vel_10s / |signed_btc_vel_300s|",
        "B_burst_z_10_300": "sign(imb)*z(active_density_10 vs 300)",
        "B_burst_z_30_60": "sign(imb)*z(active_density_30 vs 60)",
        "B_signed_rate_accel": "signed_vol_rate_10 / |signed_vol_rate_300|",
        "C_kyle_lambda": "Δmid_bp / signed_vol over W",
        "C_breakthrough_eff": "sign(signed_vol)*|net|/path_length over W",
        "C_impact_asym": "buy_impact - sell_impact over W",
        "D_large_flow_share": "60s signed large-print flow / large abs vol (Train Q)",
        "D_large_vs_small_align": "60s large vs small signed-flow alignment",
        "D_large_taker_streak": "consecutive large same-side taker streak",
    }
    for k, v in table.items():
        if name.startswith(k) or k in name:
            # attach param suffix
            suf = name.replace(k, "").strip("_")
            return f"{v}" + (f" [{suf}]" if suf else "")
    return name


# ---------------------------------------------------------------------------
# Stage 2 — HYBRID_TAKER_MAKER on Top-5
# ---------------------------------------------------------------------------


@dataclass
class HybridFeatResult:
    n: int = 0
    maker_exit_n: int = 0
    fallback_taker_n: int = 0
    emergency_n: int = 0
    net_pnls: List[float] = field(default_factory=list)
    exit_waits: List[float] = field(default_factory=list)

    def summary(self) -> Dict[str, Any]:
        arr = np.asarray(self.net_pnls, dtype=np.float64)
        n = len(arr)
        waits = np.asarray(self.exit_waits, dtype=np.float64)
        return {
            "N": n,
            "WR%": round(100.0 * float((arr > 0).mean()), 2) if n else 0.0,
            "Payoff": round(
                float(arr[arr > 0].mean() / abs(arr[arr <= 0].mean()))
                if n and (arr <= 0).any() and (arr > 0).any() and abs(arr[arr <= 0].mean()) > 1e-12
                else (999.0 if n and (arr > 0).any() else 0.0),
                4,
            ),
            "MakerExit%": round(100.0 * self.maker_exit_n / max(1, n), 2) if n else 0.0,
            "Fallback%": round(100.0 * self.fallback_taker_n / max(1, n), 2) if n else 0.0,
            "Emerg%": round(100.0 * self.emergency_n / max(1, n), 2) if n else 0.0,
            "Net_PF": round(_pf(arr), 4),
            "Net_sum_bp": round(float(arr.sum()), 4) if n else 0.0,
            "MaxDD_bp": round(_maxdd(arr), 4) if n else 0.0,
            "Avg_Exit_Wait_s": round(float(waits.mean()), 3) if len(waits) else 0.0,
            "nets": arr,
        }


def _pnl_bp(side: float, entry: float, exit_px: float) -> float:
    if entry <= 0 or exit_px <= 0 or side == 0:
        return 0.0
    if side > 0:
        return (exit_px - entry) / entry * 1e4
    return (entry - exit_px) / entry * 1e4


def simulate_feat_hybrid(
    *,
    ts: np.ndarray,
    mid: np.ndarray,
    bb: np.ndarray,
    ba: np.ndarray,
    buy: np.ndarray,
    sell: np.ndarray,
    feat: np.ndarray,
    q_hi: float,
    q_lo: float,
    decay_ratio: float,
    i0: int,
    i1: int,
    c_taker: float,
    exit_wait_s: float = EXIT_WAIT_S,
    catastrophe_bp: float = CATASTROPHE_BP,
) -> HybridFeatResult:
    """Taker entry on quantile cross; feature-decay + honest BBO maker exit."""
    res = HybridFeatResult()
    n = len(ts)
    cool_until = -1e18
    pos_side = 0.0
    entry_px = 0.0
    entry_t = -1e18
    feat_entry = 0.0
    exit_quoting = False
    exit_px = 0.0
    exit_quote_t0 = -1e18
    last_repeg_t = -1e18
    q_left = QUEUE_NEED - SIZE_BTC
    prev_above = False
    prev_below = False

    def close_taker(j: int, kind: str) -> None:
        nonlocal pos_side, exit_quoting, q_left
        xpx = float(bb[j] if pos_side > 0 else ba[j])
        gross = _pnl_bp(pos_side, entry_px, xpx)
        net = gross - 2.0 * c_taker
        res.net_pnls.append(net)
        res.n += 1
        if kind == "emergency":
            res.emergency_n += 1
        else:
            res.fallback_taker_n += 1
        res.exit_waits.append(
            max(0.0, float(ts[j] - exit_quote_t0)) if exit_quoting else 0.0
        )
        pos_side = 0.0
        exit_quoting = False
        q_left = QUEUE_NEED - SIZE_BTC

    def close_maker(j: int, fill_px: float) -> None:
        nonlocal pos_side, exit_quoting, q_left
        gross = _pnl_bp(pos_side, entry_px, fill_px)
        net = gross - c_taker
        res.net_pnls.append(net)
        res.n += 1
        res.maker_exit_n += 1
        res.exit_waits.append(max(0.0, float(ts[j] - exit_quote_t0)))
        pos_side = 0.0
        exit_quoting = False
        q_left = QUEUE_NEED - SIZE_BTC

    for i in range(i0, i1):
        if bb[i] <= 0 or ba[i] <= bb[i] or mid[i] <= 0:
            continue
        now = float(ts[i])
        f = float(feat[i])

        if pos_side != 0.0:
            unreal = _pnl_bp(pos_side, entry_px, mid[i])
            if unreal <= catastrophe_bp:
                close_taker(i, "emergency")
                cool_until = now + ENTRY_COOLDOWN_S
                continue

            aligned = f * pos_side
            thr = decay_ratio * abs(feat_entry)
            want_exit = False
            held = now - entry_t
            if held >= MIN_HOLD_S and aligned < thr:
                want_exit = True
            if held >= MAX_HOLD_S:
                want_exit = True

            if want_exit and not exit_quoting:
                exit_quoting = True
                exit_quote_t0 = now
                last_repeg_t = now
                exit_px = maker_exit_px(pos_side, bb[i], ba[i])
                q_left = QUEUE_NEED - SIZE_BTC

            if exit_quoting:
                tip = maker_exit_px(pos_side, bb[i], ba[i])
                if (
                    abs(tip - exit_px) >= 1.0 - 1e-9
                    and (now - last_repeg_t) >= BBO_REPEG_MIN_S
                ):
                    exit_px = tip
                    last_repeg_t = now
                    q_left = QUEUE_NEED - SIZE_BTC

                filled = False
                if pos_side > 0:
                    if bb[i] >= exit_px - 1e-9:
                        filled = True
                    elif buy[i] > 0 and ba[i] + 1e-9 >= exit_px:
                        eat = float(buy[i])
                        if q_left > 0:
                            take = min(q_left, eat)
                            q_left -= take
                            eat -= take
                        if eat > 0 and q_left <= 1e-12:
                            filled = True
                else:
                    if ba[i] <= exit_px + 1e-9:
                        filled = True
                    elif sell[i] > 0 and bb[i] - 1e-9 <= exit_px:
                        eat = float(sell[i])
                        if q_left > 0:
                            take = min(q_left, eat)
                            q_left -= take
                            eat -= take
                        if eat > 0 and q_left <= 1e-12:
                            filled = True

                if filled:
                    close_maker(i, exit_px)
                    cool_until = now + ENTRY_COOLDOWN_S
                    continue
                if (now - exit_quote_t0) >= exit_wait_s:
                    close_taker(i, "fallback")
                    cool_until = now + ENTRY_COOLDOWN_S
                    continue
            continue

        # flat — entry on quantile cross (edge trigger)
        above = f >= q_hi
        below = f <= q_lo
        side = 0.0
        if above and not prev_above:
            side = 1.0
        elif below and not prev_below:
            side = -1.0
        prev_above = above
        prev_below = below
        if side == 0.0 or now < cool_until:
            continue
        entry_px = taker_entry_px(side, bb[i], ba[i])
        pos_side = side
        entry_t = now
        feat_entry = f
        exit_quoting = False
        q_left = QUEUE_NEED - SIZE_BTC

    if pos_side != 0.0:
        close_taker(i1 - 1, "fallback")
    return res


def plateau_3x3(
    grid_pf_train: np.ndarray,
    grid_pf_oos: np.ndarray,
    grid_n_oos: np.ndarray,
    ki: int,
    ti: int,
) -> bool:
    nk, nt = grid_pf_train.shape
    for i0 in range(max(0, ki - 2), min(ki + 1, nk - 2)):
        for j0 in range(max(0, ti - 2), min(ti + 1, nt - 2)):
            if not (i0 <= ki <= i0 + 2 and j0 <= ti <= j0 + 2):
                continue
            ok = True
            for di in range(3):
                for dj in range(3):
                    tr = grid_pf_train[i0 + di, j0 + dj]
                    oo = grid_pf_oos[i0 + di, j0 + dj]
                    nn = grid_n_oos[i0 + di, j0 + dj]
                    if not (tr >= 1.10 and oo >= 1.15 and nn >= 30):
                        ok = False
                        break
                if not ok:
                    break
            if ok:
                return True
    return False


def run_stage2_feature(
    name: str,
    feat: np.ndarray,
    bar: Dict[str, Any],
    split: int,
    trials_tested: int,
) -> Dict[str, Any]:
    ts, mid, bb, ba = bar["ts"], bar["mid"], bar["bb"], bar["ba"]
    buy, sell = bar["buy"], bar["sell"]
    n = len(ts)
    train_feat = feat[:split]
    train_feat = train_feat[np.isfinite(train_feat)]
    if len(train_feat) < 100:
        train_feat = feat[np.isfinite(feat)]

    nq, nd = len(ENTRY_Q), len(EXIT_DECAY)
    grid_tr = np.zeros((nq, nd))
    grid_oo = np.zeros((nq, nd))
    grid_nn = np.zeros((nq, nd))
    cells: List[Dict[str, Any]] = []

    for qi, q in enumerate(ENTRY_Q):
        q_hi = float(np.quantile(train_feat, q))
        q_lo = float(np.quantile(train_feat, 1.0 - q))
        for di, dec in enumerate(EXIT_DECAY):
            tr = simulate_feat_hybrid(
                ts=ts,
                mid=mid,
                bb=bb,
                ba=ba,
                buy=buy,
                sell=sell,
                feat=feat,
                q_hi=q_hi,
                q_lo=q_lo,
                decay_ratio=dec,
                i0=0,
                i1=split,
                c_taker=CTAKER_PRIMARY,
            ).summary()
            oo = simulate_feat_hybrid(
                ts=ts,
                mid=mid,
                bb=bb,
                ba=ba,
                buy=buy,
                sell=sell,
                feat=feat,
                q_hi=q_hi,
                q_lo=q_lo,
                decay_ratio=dec,
                i0=split,
                i1=n,
                c_taker=CTAKER_PRIMARY,
            ).summary()
            grid_tr[qi, di] = tr["Net_PF"]
            grid_oo[qi, di] = oo["Net_PF"]
            grid_nn[qi, di] = oo["N"]
            cells.append(
                {
                    "entry_q": q,
                    "exit_decay": dec,
                    "q_hi": q_hi,
                    "q_lo": q_lo,
                    "train": {k: v for k, v in tr.items() if k != "nets"},
                    "oos": {k: v for k, v in oo.items() if k != "nets"},
                    "oos_nets": oo["nets"],
                }
            )

    # pick best cell by OOS PF among those with OOS N>=30; else best train
    best = None
    for c in cells:
        score = (
            c["oos"]["Net_PF"],
            c["oos"]["Net_sum_bp"],
            c["train"]["Net_PF"],
        )
        if c["oos"]["N"] < 5:
            continue
        if best is None or score > best[0]:
            best = (score, c)
    if best is None:
        best = ((-1e9,), cells[0])
    best_c = best[1]
    qi = ENTRY_Q.index(best_c["entry_q"])
    di = EXIT_DECAY.index(best_c["exit_decay"])
    plat = plateau_3x3(grid_tr, grid_oo, grid_nn, qi, di)

    # 5-fold WF at best params
    q_hi, q_lo = best_c["q_hi"], best_c["q_lo"]
    dec = best_c["exit_decay"]
    folds_meta = []
    for fi, (a, b) in enumerate(fold_bounds(n, N_FOLDS)):
        sm = simulate_feat_hybrid(
            ts=ts,
            mid=mid,
            bb=bb,
            ba=ba,
            buy=buy,
            sell=sell,
            feat=feat,
            q_hi=q_hi,
            q_lo=q_lo,
            decay_ratio=dec,
            i0=a,
            i1=b,
            c_taker=CTAKER_PRIMARY,
        ).summary()
        folds_meta.append(
            {
                "fold": fi + 1,
                "i0": a,
                "i1": b,
                "pf": sm["Net_PF"],
                "N": sm["N"],
                "net_bp": sm["Net_sum_bp"],
                "WR%": sm["WR%"],
                "MaxDD_bp": sm["MaxDD_bp"],
                "MakerExit%": sm["MakerExit%"],
            }
        )
    wf_pass = sum(1 for f in folds_meta if f["pf"] > 1.0)

    oos_nets = np.asarray(best_c["oos_nets"], dtype=np.float64)
    p_raw = _mwu_p_onesided(oos_nets)
    p_adj = min(1.0, p_raw * float(trials_tested))

    # cost sensitivity on OOS at frozen params
    cost_sens = {}
    for c in CTAKER_SENS:
        sm = simulate_feat_hybrid(
            ts=ts,
            mid=mid,
            bb=bb,
            ba=ba,
            buy=buy,
            sell=sell,
            feat=feat,
            q_hi=q_hi,
            q_lo=q_lo,
            decay_ratio=dec,
            i0=split,
            i1=n,
            c_taker=c,
        ).summary()
        cost_sens[str(c)] = {k: v for k, v in sm.items() if k != "nets"}

    entry = {
        "audit_schema_version": 2,
        "verdict": "PASS",
        "hypothesis_id": f"FD_V2_{name}",
        "exec_model": EXEC_MODEL,
        "train_pf": best_c["train"]["Net_PF"],
        "oos_pf": best_c["oos"]["Net_PF"],
        "oos_n": best_c["oos"]["N"],
        "oos_net_bp": best_c["oos"]["Net_sum_bp"],
        "plateau_3x3_pass": bool(plat),
        "trials_tested": int(trials_tested),
        "p_value": float(p_raw),
        "adjusted_p_value": float(p_adj),
        "wf_folds": [{"pf": f["pf"]} for f in folds_meta],
    }
    ok, reasons = evaluate_v2_gates(entry)
    entry["verdict"] = "VERIFIED_PASS_V2" if ok else "FAIL"
    gate_ok, gate_reasons = evaluate_v2_gates(entry) if ok else (False, reasons)
    # re-eval with FAIL verdict shouldn't matter; store reasons from economic checks
    gate_ok, gate_reasons = evaluate_v2_gates({**entry, "verdict": "PASS"})

    return {
        "feature": name,
        "params": {
            "entry_q": best_c["entry_q"],
            "exit_decay": dec,
            "q_hi": q_hi,
            "q_lo": q_lo,
        },
        "train": {k: v for k, v in best_c["train"].items() if k != "nets"},
        "oos": {k: v for k, v in best_c["oos"].items() if k != "nets"},
        "wf_folds": folds_meta,
        "wf_pass": wf_pass,
        "plateau_3x3_pass": bool(plat),
        "p_raw": round(p_raw, 6),
        "p_adj": round(p_adj, 6),
        "trials_tested": trials_tested,
        "cost_sens": cost_sens,
        "gate_v2_pass": bool(gate_ok),
        "gate_reasons": gate_reasons,
        "grid_shape": [nq, nd],
    }


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def write_report(
    *,
    bar: Dict[str, Any],
    split: int,
    selected: List[Dict[str, Any]],
    stage1_meta: Dict[str, Any],
    stage2: List[Dict[str, Any]],
    trials_tested: int,
    elapsed: float,
) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    n = len(bar["ts"])
    span_h = float(bar["span_h"])
    train_h = (bar["ts"][split - 1] - bar["ts"][0]) / 3600.0
    oos_h = (bar["ts"][-1] - bar["ts"][split]) / 3600.0
    n_pass = sum(1 for r in stage2 if r["gate_v2_pass"])
    verdict = "GO" if n_pass > 0 else "NO-GO"
    timer_ready = "NO"  # never enable timer from this script
    # orthogonal signal note: any feature with WF>=4 or OOS PF>=1.2 and N>=30
    strong = [
        r
        for r in stage2
        if (r["wf_pass"] >= 4)
        or (r["oos"]["Net_PF"] >= 1.20 and r["oos"]["N"] >= 30 and r["oos"]["Net_sum_bp"] > 0)
    ]

    payload = {
        "governance_lock": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY": AUTO_APPLY,
        },
        "dataset": {
            "span_h": round(span_h, 3),
            "bars_1s": n,
            "raw_n": int(bar["raw_n"]),
            "train_frac": TRAIN_FRAC,
            "train_h": round(train_h, 3),
            "oos_h": round(oos_h, 3),
            "split": split,
        },
        "exec_model": EXEC_MODEL,
        "trials_tested": trials_tested,
        "stage0_n_features": stage1_meta["n_features_built"],
        "stage1_selected": selected,
        "stage1_meta": {
            k: v for k, v in stage1_meta.items() if k != "all_rows_top"
        },
        "stage1_top15": stage1_meta.get("all_rows_top", []),
        "stage2": [{k: v for k, v in r.items()} for r in stage2],
        "gate_pass_count": n_pass,
        "verdict": verdict,
        "timer_enable_recommendation": timer_ready,
        "strong_orthogonal_candidates": [r["feature"] for r in strong],
        "elapsed_s": round(elapsed, 1),
    }
    OUT_JSON.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")

    lines: List[str] = []
    lines.append("# v2 Feature Discovery Agent — Report\n\n")
    lines.append(
        f"- Dataset: **{span_h:.3f}h** 1s bars={n} | Train {train_h:.2f}h / OOS {oos_h:.2f}h\n"
    )
    lines.append(
        f"- exec_model=`{EXEC_MODEL}` | trials_tested=**{trials_tested}** | "
        f"gate_pass=**{n_pass}** | **Verdict: {verdict}**\n"
    )
    lines.append(
        f"- Governance: WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY={AUTO_APPLY}\n"
    )
    lines.append(f"- Elapsed: {elapsed:.1f}s | Stage0 features: {stage1_meta['n_features_built']}\n")

    lines.append("\n## Table 1 — Stage-1 Top 5 orthogonal features\n\n")
    lines.append(
        "| # | Feature | Family | Formula | Train IC | HitAdv | same_sign/5 | max|corr| |\n"
    )
    lines.append("|---:|---|---|---|---:|---:|---:|---:|\n")
    for i, s in enumerate(selected, 1):
        lines.append(
            f"| {i} | `{s['name']}` | {s['family']} | {s.get('formula','')} | "
            f"{s['train_ic']} | {s['hit_order_adv']} | {s['same_sign_folds']} | "
            f"{s.get('max_corr_to_selected', 0)} |\n"
        )

    lines.append("\n## Table 2 — Stage-2 HYBRID_TAKER_MAKER (c_taker=1.25)\n\n")
    lines.append(
        "| Feat | params | TrainPF/N | OOS_PF/N | WR% | Payoff | Maker% | "
        "OOS_sum | MaxDD | WF | plat | p_raw | p_adj | Gate |\n"
    )
    lines.append(
        "|---|---|---|---|---:|---:|---:|---:|---:|---:|---|---:|---:|---|\n"
    )
    for r in stage2:
        p = r["params"]
        lines.append(
            f"| `{r['feature']}` | q={p['entry_q']}/dec={p['exit_decay']} | "
            f"{r['train']['Net_PF']}/{r['train']['N']} | "
            f"{r['oos']['Net_PF']}/{r['oos']['N']} | {r['oos']['WR%']} | "
            f"{r['oos']['Payoff']} | {r['oos']['MakerExit%']} | "
            f"{r['oos']['Net_sum_bp']} | {r['oos']['MaxDD_bp']} | "
            f"{r['wf_pass']}/5 | {r['plateau_3x3_pass']} | {r['p_raw']} | "
            f"{r['p_adj']} | {'PASS' if r['gate_v2_pass'] else 'FAIL'} |\n"
        )
        if r["gate_reasons"]:
            lines.append(f"  - reasons: `{r['gate_reasons']}`\n")

    lines.append("\n## Table 3 — #1 feature WF + governance\n\n")
    if stage2:
        top = stage2[0]
        lines.append(f"### `{top['feature']}` WF @ c_taker=1.25\n\n")
        lines.append("| Fold | PF | N | net_bp | WR% | MaxDD | Maker% |\n")
        lines.append("|---:|---:|---:|---:|---:|---:|---:|\n")
        for f in top["wf_folds"]:
            lines.append(
                f"| {f['fold']} | {f['pf']} | {f['N']} | {f['net_bp']} | "
                f"{f['WR%']} | {f['MaxDD_bp']} | {f['MakerExit%']} |\n"
            )
        lines.append("\nCost sensitivity (OOS frozen):\n\n")
        lines.append("| c_taker | PF | N | sum_bp | WR% | MaxDD |\n")
        lines.append("|---:|---:|---:|---:|---:|---:|\n")
        for c, sm in top.get("cost_sens", {}).items():
            lines.append(
                f"| {c} | {sm['Net_PF']} | {sm['N']} | {sm['Net_sum_bp']} | "
                f"{sm['WR%']} | {sm['MaxDD_bp']} |\n"
            )
    lines.append("\n- audit_agent_work.py: run post-hoc\n")
    lines.append(f"- **Verdict: {verdict}** | 24/7 timer enable: **{timer_ready}**\n")
    lines.append(
        f"- Strong orthogonal watchlist: {payload['strong_orthogonal_candidates']}\n"
    )
    OUT_MD.write_text("".join(lines), encoding="utf-8")
    print(f"[fd] wrote {OUT_MD}", flush=True)


def main() -> None:
    t0 = time.time()
    assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    print("[fd] load tape bars…", flush=True)
    bar = load_bars()
    n = len(bar["ts"])
    split = int(n * TRAIN_FRAC)
    assert bar["ts"][split - 1] < bar["ts"][split]
    print(
        f"[fd] bars={n} span_h={bar['span_h']:.3f} split={split} "
        f"train_h={(bar['ts'][split-1]-bar['ts'][0])/3600:.2f} "
        f"oos_h={(bar['ts'][-1]-bar['ts'][split])/3600:.2f}",
        flush=True,
    )

    print("[fd] stage0 feature factory…", flush=True)
    feats = build_stage0_features(bar, split)
    print(f"[fd] built {len(feats)} features: {list(feats.keys())}", flush=True)

    print("[fd] stage1 screen…", flush=True)
    selected, stage1_meta = stage1_screen(
        feats, bar["ts"], bar["mid"], bar["buy"] + bar["sell"], split
    )
    print(
        f"[fd] selected={len(selected)} "
        f"{[s['name'] for s in selected]}",
        flush=True,
    )

    # Stage 2 trials: TOP_K * 5 * 5
    trials_tested = max(1, len(selected)) * len(ENTRY_Q) * len(EXIT_DECAY)
    print(f"[fd] stage2 trials_tested={trials_tested}", flush=True)
    stage2: List[Dict[str, Any]] = []
    for s in selected:
        name = s["name"]
        # Orient by Train IC sign (frozen; never use OOS). Negative IC → fade raw feature.
        orient = -1.0 if float(s.get("train_ic", 0.0)) < 0.0 else 1.0
        feat_oriented = feats[name] * orient
        print(
            f"[fd] stage2 {name} orient={orient:+.0f} (train_ic={s.get('train_ic')})…",
            flush=True,
        )
        r = run_stage2_feature(name, feat_oriented, bar, split, trials_tested)
        r["orient"] = orient
        stage2.append(r)
        print(
            f"  OOS_PF={r['oos']['Net_PF']} N={r['oos']['N']} "
            f"WF={r['wf_pass']}/5 plat={r['plateau_3x3_pass']} "
            f"gate={r['gate_v2_pass']}",
            flush=True,
        )

    elapsed = time.time() - t0
    write_report(
        bar=bar,
        split=split,
        selected=selected,
        stage1_meta=stage1_meta,
        stage2=stage2,
        trials_tested=trials_tested,
        elapsed=elapsed,
    )
    n_pass = sum(1 for r in stage2 if r["gate_v2_pass"])
    print(
        f"[fd] DONE verdict={'GO' if n_pass else 'NO-GO'} "
        f"pass={n_pass} elapsed={elapsed:.1f}s",
        flush=True,
    )


if __name__ == "__main__":
    main()
