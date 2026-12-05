#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P1 harsh latency/queue stress + runtime100 parity + P2 compact v2 + P1+P2 portfolio.

READ-ONLY. Frozen P1 (t_unwind=15, hs=10) / P2 (stretch=28, hs=12) from
csr_winners_v2_reaudit.py on the same 153.5h tape.
Does NOT touch ledger / LIVE / feeder / shadow / portfolio_runtime production files.
Writes: data/research/signal_interaction/p1_p2_stress_and_parity_v2.{md,json}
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
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scripts.research.csr_winners_v2_reaudit as csr  # noqa: E402
from scripts.research.factor_decomposition_bt import TRAIN_FRAC, compute_factors  # noqa: E402
from scripts.research.governance_v2_gates import evaluate_v2_gates  # noqa: E402
from scripts.research.hybrid_taker_maker_bt import (  # noqa: E402
    BBO_REPEG_MIN_S,
    load_bars,
    maker_exit_px,
    taker_entry_px,
)

OUT_DIR = ROOT / "data" / "research" / "signal_interaction"
OUT_MD = OUT_DIR / "p1_p2_stress_and_parity_v2.md"
OUT_JSON = OUT_DIR / "p1_p2_stress_and_parity_v2.json"

# Frozen winners (CSR winners reaudit)
P1_T_UNWIND = 15.0
P1_HS = 10.0
P1_U_TH = 2.0
P2_STRETCH = 28.0
P2_HS = 12.0
P2_TP = 2.0
P1_TP = csr.TP_BP_MS1

LAT_MS = [120, 250, 500, 1000]
# 1s-bar discretization ladder (conservative stress): cannot resolve sub-second alone
LAT_BARS = {120: 1, 250: 1, 500: 2, 1000: 3}
THROUGH_TICKS = [0, 1]
CTAKER_STRESS = [1.25, 1.50, 2.00]
TICK_JPY = 1.0

P2_STRETCH_GRID = [24.0, 28.0, 32.0]
P2_HS_GRID = [10.0, 12.0, 14.0]
P2_TRIALS = len(P2_STRETCH_GRID) * len(P2_HS_GRID)  # 9

FORBIDDEN = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")


def _lat_bars(lat_ms: int) -> int:
    return int(LAT_BARS[int(lat_ms)])


def simulate_stressed(
    *,
    bar: Dict[str, Any],
    edge: np.ndarray,
    flow: np.ndarray,
    i0: int,
    i1: int,
    c_taker: float,
    hs_bp: float,
    t_unwind: Optional[float],
    u_th: float = 2.0,
    tp_bp: float = 1.5,
    latency_bars: int = 1,
    extra_through_ticks: int = 0,
    entry_mode: str = "maker",
    max_hold_s: float = 600.0,
) -> csr.SimBundle:
    """P1/P2 sim with explicit latency_bars + extra trade-through ticks."""
    ts, mid, bb, ba = bar["ts"], bar["mid"], bar["bb"], bar["ba"]
    buy, sell = bar["buy"], bar["sell"]
    res = csr.SimBundle()
    # timed trades for portfolio concurrency
    timed: List[Tuple[float, float, float]] = []  # entry_t, exit_t, side
    cool = -1e18
    pos = 0.0
    entry_px = 0.0
    entry_t = -1e18
    entry_i = -1
    quote_px = 0.0
    quoting = False
    exit_quoting = False
    exit_px = 0.0
    exit_t0 = -1e18
    last_repeg = -1e18
    q_left = csr.QUEUE_NEED - csr.SIZE_BTC
    path_min = 0.0
    path_max = 0.0
    mfe_seen = 0.0
    entry_cost = 0.0
    thru = float(extra_through_ticks) * TICK_JPY
    n = len(ts)
    lat = max(1, int(latency_bars))

    def hard_close(j: int, kind: str) -> None:
        nonlocal pos, exit_quoting, quoting
        xpx = float(bb[j] if pos > 0 else ba[j])
        rec = csr._close_rec(
            side=pos,
            entry_px=entry_px,
            exit_px=xpx,
            entry_t=entry_t,
            now=float(ts[j]),
            mid_path_min=path_min,
            mid_path_max=path_max,
            maker=False,
            taker_sl=True,
            kind=kind,
            c_entry=entry_cost,
            c_exit=c_taker,
        )
        res.trades.append(rec)
        timed.append((entry_t, float(ts[j]), pos))
        pos = 0.0
        exit_quoting = False
        quoting = False

    def maker_close(j: int, fill: float, kind: str) -> None:
        nonlocal pos, exit_quoting, quoting
        rec = csr._close_rec(
            side=pos,
            entry_px=entry_px,
            exit_px=fill,
            entry_t=entry_t,
            now=float(ts[j]),
            mid_path_min=path_min,
            mid_path_max=path_max,
            maker=True,
            taker_sl=False,
            kind=kind,
            c_entry=entry_cost,
            c_exit=0.0,
        )
        res.trades.append(rec)
        timed.append((entry_t, float(ts[j]), pos))
        pos = 0.0
        exit_quoting = False
        quoting = False

    def entry_fill_ok(side: float, i: int, qpx: float) -> bool:
        nonlocal q_left
        if side > 0:
            # trade-through: ask punches to quote - thru
            if ba[i] <= qpx - thru + 1e-9:
                return True
            if sell[i] > 0 and bb[i] <= qpx + 1e-9 and thru <= 0:
                eat = float(sell[i])
                if q_left > 0:
                    take = min(q_left, eat)
                    q_left -= take
                    eat -= take
                if eat > 0 and q_left <= 1e-12:
                    return True
            return False
        if bb[i] >= qpx + thru - 1e-9:
            return True
        if buy[i] > 0 and ba[i] >= qpx - 1e-9 and thru <= 0:
            eat = float(buy[i])
            if q_left > 0:
                take = min(q_left, eat)
                q_left -= take
                eat -= take
            if eat > 0 and q_left <= 1e-12:
                return True
        return False

    for i in range(i0, i1):
        if bb[i] <= 0 or ba[i] <= bb[i] or mid[i] <= 0:
            continue
        now = float(ts[i])

        if pos != 0.0:
            path_min = min(path_min, float(mid[i]))
            path_max = max(path_max, float(mid[i]))
            unreal = csr._pnl(pos, entry_px, mid[i])
            hold = now - entry_t
            mfe_seen = max(mfe_seen, unreal)
            if unreal <= -hs_bp:
                hard_close(i, "FLATTEN_HARD")
                cool = now + csr.ENTRY_COOLDOWN_S
                continue
            want_soft = False
            if unreal >= tp_bp:
                want_soft = True
            if hold >= 15.0 and float(flow[i]) * pos < 0.05:
                want_soft = True
            if t_unwind is not None and hold >= max(15.0, t_unwind) and unreal <= -u_th:
                want_soft = True
            if hold >= max_hold_s:
                want_soft = True
            if want_soft and not exit_quoting:
                exit_quoting = True
                exit_t0 = now
                last_repeg = now
                exit_px = maker_exit_px(pos, bb[i], ba[i])
                q_left = csr.QUEUE_NEED - csr.SIZE_BTC
            if exit_quoting:
                tip = maker_exit_px(pos, bb[i], ba[i])
                if abs(tip - exit_px) >= 1.0 - 1e-9 and (now - last_repeg) >= BBO_REPEG_MIN_S:
                    exit_px = tip
                    last_repeg = now
                    q_left = csr.QUEUE_NEED - csr.SIZE_BTC
                filled = False
                if pos > 0:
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
                    maker_close(i, exit_px, "FLATTEN_SOFT")
                    cool = now + csr.ENTRY_COOLDOWN_S
                    continue
                if (now - exit_t0) >= csr.EXIT_WAIT_S:
                    hard_close(i, "SOFT_FALLBACK_TAKER")
                    cool = now + csr.ENTRY_COOLDOWN_S
                    continue
            continue

        if now < cool:
            continue
        side = float(edge[i])
        if side == 0.0:
            quoting = False
            continue

        if entry_mode == "taker":
            j = min(n - 1, i + lat)
            if j >= i1:
                continue
            entry_px = taker_entry_px(side, bb[j], ba[j])
            pos = side
            entry_t = float(ts[j])
            entry_cost = c_taker
            path_min = path_max = float(mid[j])
            mfe_seen = 0.0
            exit_quoting = False
            continue

        if not quoting:
            quoting = True
            quote_px = float(bb[i] if side > 0 else ba[i])
            q_left = csr.QUEUE_NEED - csr.SIZE_BTC
            entry_i = i
            continue
        if i < entry_i + lat:
            continue
        tip = float(bb[i] if side > 0 else ba[i])
        if abs(tip - quote_px) >= 1.0 - 1e-9:
            quote_px = tip
            q_left = csr.QUEUE_NEED - csr.SIZE_BTC
        if edge[i] != 0 and np.sign(edge[i]) != side:
            quoting = False
            continue
        if entry_fill_ok(side, i, quote_px):
            pos = side
            entry_px = quote_px
            entry_t = now
            entry_cost = 0.0
            path_min = path_max = float(mid[i])
            mfe_seen = 0.0
            quoting = False
            exit_quoting = False

    if pos != 0.0:
        hard_close(i1 - 1, "EOD_TAKER")
    res._timed = timed  # type: ignore[attr-defined]
    return res


def fold_metrics(sim_fn, n: int, c: float) -> Tuple[List[Dict[str, Any]], int]:
    folds = []
    for fi, (a, b) in enumerate(csr.fold_bounds(n)):
        m = sim_fn(a, b, c).metrics()
        folds.append(
            {
                "fold": fi + 1,
                "pf": m["Net_PF"],
                "N": m["N"],
                "net_bp": m["Net_sum_bp"],
                "WR%": m["WR%"],
                "MaxDD_bp": m["MaxDD_bp"],
                "MakerExit%": m["MakerExit%"],
                "TakerSL%": m["TakerSL%"],
            }
        )
    wf = sum(1 for f in folds if f["pf"] > 1.0)
    return folds, wf


def summarize_slice(m: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in m.items() if k != "nets"}


# ---------------------------------------------------------------------------
# Step A-1 stress
# ---------------------------------------------------------------------------


def run_p1_stress(bar, feats, split: int) -> List[Dict[str, Any]]:
    print("[stress] A-1 P1 stress matrix…", flush=True)
    n = len(bar["ts"])
    edge = feats["ms1_edge"]
    flow = feats["F3_FLOW"]
    rows = []
    for lat in LAT_MS:
        lb = _lat_bars(lat)
        for thru in THROUGH_TICKS:
            for ct in CTAKER_STRESS:

                def sim(a, b, c, _lb=lb, _thru=thru, _ct=ct):
                    # c_taker for SL/fallback uses cell ct; ignore c arg for primary cell
                    return simulate_stressed(
                        bar=bar,
                        edge=edge,
                        flow=flow,
                        i0=a,
                        i1=b,
                        c_taker=_ct,
                        hs_bp=P1_HS,
                        t_unwind=P1_T_UNWIND,
                        u_th=P1_U_TH,
                        tp_bp=P1_TP,
                        latency_bars=_lb,
                        extra_through_ticks=_thru,
                        entry_mode="maker",
                    )

                tr = sim(0, split, ct).metrics()
                oo = sim(split, n, ct).metrics()
                folds, wf = fold_metrics(sim, n, ct)
                rows.append(
                    {
                        "lat_ms": lat,
                        "latency_bars": lb,
                        "extra_through_ticks": thru,
                        "c_taker": ct,
                        "train": summarize_slice(tr),
                        "oos": summarize_slice(oo),
                        "wf_pass": wf,
                        "wf_folds": folds,
                    }
                )
                print(
                    f"  lat={lat} thru={thru} ct={ct} "
                    f"TrainPF={tr['Net_PF']} OOS_PF={oo['Net_PF']} N={oo['N']} WF={wf}/5",
                    flush=True,
                )
    return rows


# ---------------------------------------------------------------------------
# Step A-2 parity (static, read-only)
# ---------------------------------------------------------------------------


def build_parity_table() -> List[Dict[str, str]]:
    """Static RO comparison: frozen P1 vs runtime100→LaneBMakerEngine."""
    return [
        {
            "component": "1. Entry condition & side",
            "p1_spec": (
                "WOBI≥0.20 ∩ OFI same-sign ∧ spread≥1.25bp ∧ cancel_spike<0.85 "
                "(1s cancel=0) ∧ sticky 5s"
            ),
            "runtime100_current": (
                "Delegates to LaneBMakerEngine._entry_signal: "
                "MS1x2_PROT_MODEL_D uses OFI×WOBI only (no spread≥1.25, no cancel_spike); "
                "MS1_D2xS10_PROT uses spread≥1.5 + cancel_spread + td_2s (different)"
            ),
            "file_line": (
                "runtime100.py:61-65,285-288,560-568; "
                "lane_b_maker.py:227-252; "
                "csr_winners_v2_reaudit.py:203-219"
            ),
            "status": "MISMATCH",
        },
        {
            "component": "2. Resting Maker placement & re-peg",
            "p1_spec": (
                "Post BBO; re-peg on |Δtip|≥1 JPY; latency_bars=1 (~120ms); "
                "QUEUE_NEED=0.011 BTC queue ahead"
            ),
            "runtime100_current": (
                "Entry at BBO then Model-D may skew; fill via _maker_fill print/BBO "
                "touch (no QUEUE_NEED model); REPEG_MIN_INTERVAL_S=1.0 on flatten; "
                "no explicit entry latency_bars guard"
            ),
            "file_line": (
                "lane_b_maker.py:38,253-277,444-467,562-597; "
                "csr_winners_v2_reaudit.py:62-65,699-750"
            ),
            "status": "MISMATCH",
        },
        {
            "component": "3. FLATTEN_SOFT exit",
            "p1_spec": (
                "Passive opposite-BBO Maker re-peg; wait=60s; fallback cross c_taker; "
                "TP=1.5bp"
            ),
            "runtime100_current": (
                "TP=1.5bp MATCH-ish; defensive flatten posts opposite BBO; "
                "NO 60s timeout / NO taker fallback (taker orders prohibited "
                "lane_b_maker.py:600-605)"
            ),
            "file_line": (
                "lane_b_maker.py:39-40,503-522,600-605; "
                "csr_winners_v2_reaudit.py:628-672"
            ),
            "status": "MISMATCH",
        },
        {
            "component": "4. CSR-521 conditional unwind",
            "p1_spec": (
                "L0 hold<15s never unwind; t_unwind=15 ∧ unreal≤−2bp → FLATTEN_SOFT"
            ),
            "runtime100_current": (
                "No CSR-521 t_unwind/u_th. SL_BP=−4 flatten regardless of L0; "
                "Model-D IH (hold≥10s, dd≥2) separate path — L0 not protected as specified"
            ),
            "file_line": (
                "lane_b_maker.py:40,327-361; "
                "csr_winners_v2_reaudit.py:612-616; "
                "csr521_conditional_unwind_v1_spec.py (OBSERVE only)"
            ),
            "status": "MISSING",
        },
        {
            "component": "5. FLATTEN_HARD hs=10bp",
            "p1_spec": "unreal≤−10bp → immediate Market (c_taker); no Soft@bid escalation",
            "runtime100_current": (
                "SL_BP=−4 → post-only FLATTEN quote (not immediate market); "
                "taker impossible by construction"
            ),
            "file_line": "lane_b_maker.py:40,333-336,503-522,600-605; csr_winners_v2_reaudit.py:599-603",
            "status": "MISMATCH",
        },
        {
            "component": "6. Single-slot & post-SL cooldown",
            "p1_spec": "±1 unit single slot; ENTRY_COOLDOWN_S=30s after exit",
            "runtime100_current": (
                "Two Lane-B strategies each ≤0.001 (gross≤0.002); "
                "exit clears leg with NO 30s cooldown before re-entry"
            ),
            "file_line": (
                "lane_b_maker.py:30-37,140-174,430-442,547-597; "
                "csr_winners_v2_reaudit.py:64,602,667"
            ),
            "status": "MISMATCH",
        },
    ]


# ---------------------------------------------------------------------------
# Step B-1 P2 compact 3×3
# ---------------------------------------------------------------------------


def run_p2_compact(bar, feats, split: int) -> Dict[str, Any]:
    print("[stress] B-1 P2 compact 3×3…", flush=True)
    n = len(bar["ts"])
    flow = feats["F3_FLOW"]
    nx, ny = len(P2_STRETCH_GRID), len(P2_HS_GRID)
    g_tr = np.zeros((nx, ny))
    g_oo = np.zeros((nx, ny))
    g_n = np.zeros((nx, ny))
    cells = []
    for xi, st in enumerate(P2_STRETCH_GRID):
        edge = csr.vr1_edge(feats, st)
        for yi, hs in enumerate(P2_HS_GRID):
            def sim(a, b, c, _e=edge, _hs=hs, _lat=1):
                return simulate_stressed(
                    bar=bar,
                    edge=_e,
                    flow=flow,
                    i0=a,
                    i1=b,
                    c_taker=c,
                    hs_bp=_hs,
                    t_unwind=None,
                    tp_bp=P2_TP,
                    latency_bars=_lat,
                    extra_through_ticks=0,
                    entry_mode="maker",
                )

            tr = sim(0, split, 1.25).metrics()
            oo = sim(split, n, 1.25).metrics()
            g_tr[xi, yi] = tr["Net_PF"]
            g_oo[xi, yi] = oo["Net_PF"]
            g_n[xi, yi] = oo["N"]
            # stress 250ms + c=2.0 on same cell
            oo250 = simulate_stressed(
                bar=bar, edge=edge, flow=flow, i0=split, i1=n, c_taker=1.25,
                hs_bp=hs, t_unwind=None, tp_bp=P2_TP, latency_bars=_lat_bars(250),
                entry_mode="maker",
            ).metrics()
            oo2 = simulate_stressed(
                bar=bar, edge=edge, flow=flow, i0=split, i1=n, c_taker=2.0,
                hs_bp=hs, t_unwind=None, tp_bp=P2_TP, latency_bars=1,
                entry_mode="maker",
            ).metrics()
            cells.append(
                {
                    "stretch": st,
                    "hs_bp": hs,
                    "xi": xi,
                    "yi": yi,
                    "edge": edge,
                    "train": summarize_slice(tr),
                    "oos": summarize_slice(oo),
                    "oos_lat250": summarize_slice(oo250),
                    "oos_ct2": summarize_slice(oo2),
                }
            )
    # Train-frozen best
    best = max(
        cells,
        key=lambda c: (
            c["train"]["N"] >= 30,
            c["train"]["Net_PF"],
            c["train"]["Net_sum_bp"],
            c["train"]["N"],
        ),
    )
    plat = csr.plateau_3x3(g_tr, g_oo, g_n, best["xi"], best["yi"])
    edge = best["edge"]
    hs = best["hs_bp"]

    def sim_best(a, b, c):
        return simulate_stressed(
            bar=bar, edge=edge, flow=flow, i0=a, i1=b, c_taker=c,
            hs_bp=hs, t_unwind=None, tp_bp=P2_TP, latency_bars=1, entry_mode="maker",
        )

    folds, wf = fold_metrics(sim_best, n, 1.25)
    tr = sim_best(0, split, 1.25).metrics()
    oo = sim_best(split, n, 1.25).metrics()
    p_raw = csr._mwu_p(np.asarray(oo["nets"], dtype=np.float64))
    p_adj = min(1.0, p_raw * float(P2_TRIALS))
    entry = {
        "audit_schema_version": 2,
        "verdict": "PASS",
        "exec_model": "HONEST_MAKER",
        "train_pf": tr["Net_PF"],
        "oos_pf": oo["Net_PF"],
        "oos_n": oo["N"],
        "oos_net_bp": oo["Net_sum_bp"],
        "plateau_3x3_pass": bool(plat),
        "trials_tested": P2_TRIALS,
        "p_value": float(p_raw),
        "adjusted_p_value": float(p_adj),
        "wf_folds": [{"pf": f["pf"]} for f in folds],
    }
    ok, reasons = evaluate_v2_gates(entry)
    return {
        "trials_tested": P2_TRIALS,
        "best_params": {"stretch": best["stretch"], "hs_bp": hs},
        "train": summarize_slice(tr),
        "oos": summarize_slice(oo),
        "wf_pass": wf,
        "wf_folds": folds,
        "plateau_3x3_pass": bool(plat),
        "p_raw": round(p_raw, 6),
        "p_adj": round(p_adj, 6),
        "gate_v2_pass": bool(ok),
        "gate_reasons": reasons,
        "verdict": "VERIFIED_PASS_V2" if ok else "FAIL",
        "cells": [
            {
                "stretch": c["stretch"],
                "hs_bp": c["hs_bp"],
                "train_pf": c["train"]["Net_PF"],
                "train_n": c["train"]["N"],
                "oos_pf": c["oos"]["Net_PF"],
                "oos_n": c["oos"]["N"],
                "oos_sum": c["oos"]["Net_sum_bp"],
                "oos_lat250_pf": c["oos_lat250"]["Net_PF"],
                "oos_ct2_pf": c["oos_ct2"]["Net_PF"],
            }
            for c in cells
        ],
        "frozen_baseline_stretch28_hs12": next(
            (
                {
                    "train_pf": c["train"]["Net_PF"],
                    "oos_pf": c["oos"]["Net_PF"],
                    "oos_n": c["oos"]["N"],
                    "oos_sum": c["oos"]["Net_sum_bp"],
                }
                for c in cells
                if c["stretch"] == 28.0 and c["hs_bp"] == 12.0
            ),
            None,
        ),
    }


# ---------------------------------------------------------------------------
# Step B-2 portfolio
# ---------------------------------------------------------------------------


def _concurrent_peak(timed_a: List[Tuple[float, float, float]], timed_b: List[Tuple[float, float, float]]) -> float:
    """Peak |gross| units when both books open (each trade = 1 unit)."""
    events = []
    for e, x, _ in timed_a:
        events.append((e, +1))
        events.append((x, -1))
    for e, x, _ in timed_b:
        events.append((e, +1))
        events.append((x, -1))
    events.sort()
    cur = 0
    peak = 0
    for _, d in events:
        cur += d
        peak = max(peak, cur)
    return float(peak)


def _overlap_rate(timed_a, timed_b, span_s: float) -> float:
    """Fraction of time both have an open position."""
    if span_s <= 0:
        return 0.0
    # sweep line
    events = []
    for e, x, _ in timed_a:
        events.append((e, 0, +1))
        events.append((x, 0, -1))
    for e, x, _ in timed_b:
        events.append((e, 1, +1))
        events.append((x, 1, -1))
    events.sort()
    ca = cb = 0
    both = 0.0
    prev = None
    for t, which, d in events:
        if prev is not None and ca > 0 and cb > 0:
            both += t - prev
        if which == 0:
            ca += d
        else:
            cb += d
        prev = t
    return both / span_s


def _hourly_corr(timed_a, timed_b, t0: float, t1: float) -> float:
    """PnL proxy: +1 at exit times into hourly buckets (sign*1) — use net from timed only as count.
    Better: use trade nets if available — timed doesn't have net. Return nan if sparse.
    """
    # Build hourly signed exit counts as weak proxy; prefer returning None
    return float("nan")


def run_portfolio(bar, feats, split: int, p2_params: Dict[str, float]) -> Dict[str, Any]:
    print("[stress] B-2 P1+P2 portfolio M1/M2…", flush=True)
    n = len(bar["ts"])
    flow = feats["F3_FLOW"]
    e1 = feats["ms1_edge"]
    e2 = csr.vr1_edge(feats, float(p2_params["stretch"]))
    hs2 = float(p2_params["hs_bp"])

    def sim_p1(a, b, c):
        return simulate_stressed(
            bar=bar, edge=e1, flow=flow, i0=a, i1=b, c_taker=c,
            hs_bp=P1_HS, t_unwind=P1_T_UNWIND, u_th=P1_U_TH, tp_bp=P1_TP,
            latency_bars=1, entry_mode="maker",
        )

    def sim_p2(a, b, c):
        return simulate_stressed(
            bar=bar, edge=e2, flow=flow, i0=a, i1=b, c_taker=c,
            hs_bp=hs2, t_unwind=None, tp_bp=P2_TP, latency_bars=1, entry_mode="maker",
        )

    def combine_m1(a, b, c) -> csr.SimBundle:
        s1 = sim_p1(a, b, c)
        s2 = sim_p2(a, b, c)
        out = csr.SimBundle()
        out.trades = list(s1.trades) + list(s2.trades)
        out._timed = list(getattr(s1, "_timed", [])) + list(getattr(s2, "_timed", []))  # type: ignore
        out._timed1 = getattr(s1, "_timed", [])  # type: ignore
        out._timed2 = getattr(s2, "_timed", [])  # type: ignore
        out._nets1 = [t.net_bp for t in s1.trades]  # type: ignore
        out._nets2 = [t.net_bp for t in s2.trades]  # type: ignore
        return out

    def combine_m2(a, b, c) -> csr.SimBundle:
        """Shared single slot: first-trigger wins with P1 priority on same bar."""
        # Event-driven merge using edges; reuse stressed sim with OR edge where P1 wins ties
        # Build priority edge: if both fire, keep P1
        edge = e1.copy()
        for i in range(len(edge)):
            if edge[i] == 0 and e2[i] != 0:
                edge[i] = e2[i]
        # HS/unwind: use P1 rules when P1-origin; approximate with P1 hs/unwind always
        # (conservative for shared slot research)
        return simulate_stressed(
            bar=bar, edge=edge, flow=flow, i0=a, i1=b, c_taker=c,
            hs_bp=P1_HS, t_unwind=P1_T_UNWIND, u_th=P1_U_TH, tp_bp=P1_TP,
            latency_bars=1, entry_mode="maker",
        )

    def pack(name: str, sim_fn) -> Dict[str, Any]:
        tr = sim_fn(0, split, 1.25).metrics()
        oo_b = sim_fn(split, n, 1.25)
        oo = oo_b.metrics()
        folds, wf = fold_metrics(sim_fn, n, 1.25)
        calmar = (
            abs(oo["Net_sum_bp"] / oo["MaxDD_bp"])
            if oo["MaxDD_bp"] < -1e-9
            else (999.0 if oo["Net_sum_bp"] > 0 else 0.0)
        )
        return {
            "name": name,
            "train": summarize_slice(tr),
            "oos": summarize_slice(oo),
            "wf_pass": wf,
            "wf_folds": folds,
            "calmar": round(calmar, 4),
            "_bundle_oos": oo_b,
        }

    p1 = pack("P1_standalone", sim_p1)
    p2 = pack("P2_standalone", sim_p2)
    m1 = pack("M1_independent", combine_m1)
    m2 = pack("M2_shared_slot", combine_m2)

    # overlap / corr from M1 OOS timed
    b1 = sim_p1(split, n, 1.25)
    b2 = sim_p2(split, n, 1.25)
    t1 = getattr(b1, "_timed", [])
    t2 = getattr(b2, "_timed", [])
    span = float(bar["ts"][-1] - bar["ts"][split])
    overlap = _overlap_rate(t1, t2, span)
    peak = _concurrent_peak(t1, t2)
    # hourly PnL corr: bucket trade nets by exit hour
    def hour_series(bundle: csr.SimBundle) -> np.ndarray:
        timed = getattr(bundle, "_timed", [])
        if not timed or not bundle.trades:
            return np.asarray([])
        # align nets with timed
        buckets: Dict[int, float] = {}
        for (e, x, _s), tr in zip(timed, bundle.trades):
            h = int((x - bar["ts"][0]) // 3600)
            buckets[h] = buckets.get(h, 0.0) + tr.net_bp
        if not buckets:
            return np.asarray([])
        h0, h1 = min(buckets), max(buckets)
        return np.asarray([buckets.get(h, 0.0) for h in range(h0, h1 + 1)], dtype=np.float64)

    ha = hour_series(b1)
    hb = hour_series(b2)
    corr = float("nan")
    if len(ha) >= 5 and len(hb) >= 5:
        L = min(len(ha), len(hb))
        if np.std(ha[:L]) > 1e-12 and np.std(hb[:L]) > 1e-12:
            corr = float(np.corrcoef(ha[:L], hb[:L])[0, 1])

    for p in (p1, p2, m1, m2):
        p.pop("_bundle_oos", None)

    return {
        "p2_params_used": p2_params,
        "P1": p1,
        "P2": p2,
        "M1": m1,
        "M2": m2,
        "overlap_time_frac_oos": round(overlap, 6),
        "peak_concurrent_units_oos": peak,
        "hourly_pnl_corr_oos": None if corr != corr else round(corr, 6),
    }


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def write_report(payload: Dict[str, Any]) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    lines: List[str] = []
    lines.append("# P1 Stress / Parity + P2 Compact + P1+P2 Portfolio\n\n")
    ds = payload["dataset"]
    lines.append(
        f"- Dataset: **{ds['span_h']:.3f}h** | Train {ds['train_h']:.2f}h / OOS {ds['oos_h']:.2f}h\n"
    )
    lines.append(
        f"- Frozen P1: t_unwind={P1_T_UNWIND}/hs={P1_HS} | "
        f"P2 baseline stretch={P2_STRETCH}/hs={P2_HS}\n"
    )
    lines.append(
        f"- Governance: WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY={AUTO_APPLY}\n"
    )
    lines.append(f"- Elapsed: {payload['elapsed_s']:.1f}s\n")
    lines.append(
        f"- lat_bars map: `{LAT_BARS}` (1s-bar discretization)\n"
    )

    lines.append("\n## Table 1 — P1 Stress Matrix\n\n")
    lines.append(
        "| lat_ms | bars | thru | c_taker | TrainPF/N | OOS_PF/N | WR% | Maker% | "
        "TakerSL% | OOS_sum | MaxDD | WF |\n"
    )
    lines.append(
        "|---:|---:|---:|---:|---|---|---:|---:|---:|---:|---:|---:|\n"
    )
    for r in payload["p1_stress"]:
        lines.append(
            f"| {r['lat_ms']} | {r['latency_bars']} | {r['extra_through_ticks']} | "
            f"{r['c_taker']} | {r['train']['Net_PF']}/{r['train']['N']} | "
            f"{r['oos']['Net_PF']}/{r['oos']['N']} | {r['oos']['WR%']} | "
            f"{r['oos']['MakerExit%']} | {r['oos']['TakerSL%']} | "
            f"{r['oos']['Net_sum_bp']} | {r['oos']['MaxDD_bp']} | {r['wf_pass']}/5 |\n"
        )

    lines.append("\n## Table 2 — runtime100 vs P1 Parity Gap\n\n")
    lines.append("| Component | P1 Spec | runtime100 Current | File:Line | Status |\n")
    lines.append("|---|---|---|---|---|\n")
    for g in payload["parity"]:
        lines.append(
            f"| {g['component']} | {g['p1_spec']} | {g['runtime100_current']} | "
            f"`{g['file_line']}` | **{g['status']}** |\n"
        )

    lines.append("\n## Table 3 — P2 compact + Portfolio + governance\n\n")
    p2 = payload["p2_compact"]
    lines.append(
        f"### B-1 P2 3×3 (trials={p2['trials_tested']}) best=`{p2['best_params']}` "
        f"gate={p2['gate_v2_pass']} verdict={p2['verdict']}\n\n"
    )
    lines.append(
        f"| TrainPF/N | OOS_PF/N | WF | plat | p_raw | p_adj | reasons |\n"
        f"|---|---|---:|---|---:|---:|---|\n"
        f"| {p2['train']['Net_PF']}/{p2['train']['N']} | "
        f"{p2['oos']['Net_PF']}/{p2['oos']['N']} | {p2['wf_pass']}/5 | "
        f"{p2['plateau_3x3_pass']} | {p2['p_raw']} | {p2['p_adj']} | "
        f"`{p2['gate_reasons']}` |\n"
    )
    lines.append("\nCells:\n\n| stretch | hs | TrainPF/N | OOS_PF/N | sum | lat250_PF | ct2_PF |\n")
    lines.append("|---:|---:|---|---|---:|---:|---:|\n")
    for c in p2["cells"]:
        lines.append(
            f"| {c['stretch']} | {c['hs_bp']} | {c['train_pf']}/{c['train_n']} | "
            f"{c['oos_pf']}/{c['oos_n']} | {c['oos_sum']} | {c['oos_lat250_pf']} | "
            f"{c['oos_ct2_pf']} |\n"
        )

    port = payload["portfolio"]
    lines.append("\n### B-2 Portfolio comparison @ c_taker=1.25\n\n")
    lines.append(
        f"- overlap_time_frac_oos={port['overlap_time_frac_oos']} | "
        f"peak_concurrent_units={port['peak_concurrent_units_oos']} | "
        f"hourly_pnl_corr={port['hourly_pnl_corr_oos']}\n\n"
    )
    lines.append(
        "| Book | TrainPF/N | OOS_PF/N | OOS_sum | MaxDD | Calmar | WF |\n"
        "|---|---|---|---:|---:|---:|---:|\n"
    )
    for key in ("P1", "P2", "M1", "M2"):
        b = port[key]
        lines.append(
            f"| {b['name']} | {b['train']['Net_PF']}/{b['train']['N']} | "
            f"{b['oos']['Net_PF']}/{b['oos']['N']} | {b['oos']['Net_sum_bp']} | "
            f"{b['oos']['MaxDD_bp']} | {b['calmar']} | {b['wf_pass']}/5 |\n"
        )
    lines.append("\nM1 WF folds:\n\n| Fold | PF | N | net |\n|---:|---:|---:|---:|\n")
    for f in port["M1"]["wf_folds"]:
        lines.append(f"| {f['fold']} | {f['pf']} | {f['N']} | {f['net_bp']} |\n")

    lines.append("\n- audit_agent_work.py: run post-hoc\n")
    OUT_MD.write_text("".join(lines), encoding="utf-8")
    print(f"[stress] wrote {OUT_MD}", flush=True)


def main() -> None:
    t0 = time.time()
    assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False
    assert P2_TRIALS == 9
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    print("[stress] load tape…", flush=True)
    bar = load_bars()
    n = len(bar["ts"])
    split = int(n * TRAIN_FRAC)
    assert bar["ts"][split - 1] < bar["ts"][split]
    fac = compute_factors(bar)
    feats = csr.build_package_features(bar, fac)
    feats.pop("_cancel_spike_note", None)
    feats.pop("_meta_cancel_spike", None)
    for name in feats:
        if isinstance(feats[name], np.ndarray):
            low = name.lower()
            for p in FORBIDDEN:
                assert not low.startswith(p), f"LEAK:{name}"

    print(
        f"[stress] bars={n} span_h={bar['span_h']:.3f} split={split}",
        flush=True,
    )

    stress = run_p1_stress(bar, feats, split)
    parity = build_parity_table()
    p2c = run_p2_compact(bar, feats, split)
    p2_params = p2c["best_params"]
    # Prefer frozen stretch=28/hs=12 if present in compact grid for portfolio
    port = run_portfolio(
        bar,
        feats,
        split,
        {"stretch": P2_STRETCH, "hs_bp": P2_HS},
    )

    elapsed = time.time() - t0
    # baseline stress cell
    base = next(
        r
        for r in stress
        if r["lat_ms"] == 120 and r["extra_through_ticks"] == 0 and r["c_taker"] == 1.25
    )
    payload = {
        "governance_lock": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY": AUTO_APPLY,
        },
        "dataset": {
            "span_h": round(float(bar["span_h"]), 3),
            "bars_1s": n,
            "train_frac": TRAIN_FRAC,
            "train_h": round((bar["ts"][split - 1] - bar["ts"][0]) / 3600.0, 3),
            "oos_h": round((bar["ts"][-1] - bar["ts"][split]) / 3600.0, 3),
            "split": split,
        },
        "frozen": {
            "P1": {"t_unwind": P1_T_UNWIND, "hs_bp": P1_HS, "u_th": P1_U_TH},
            "P2": {"stretch": P2_STRETCH, "hs_bp": P2_HS},
        },
        "lat_bars_map": LAT_BARS,
        "p1_stress": stress,
        "p1_baseline_cell": base,
        "parity": parity,
        "parity_match_count": sum(1 for g in parity if g["status"] == "MATCH"),
        "p2_compact": p2c,
        "portfolio": port,
        "elapsed_s": round(elapsed, 1),
    }
    write_report(payload)
    print(
        f"[stress] DONE elapsed={elapsed:.1f}s "
        f"P2_gate={p2c['gate_v2_pass']} parity_MATCH={payload['parity_match_count']}/6",
        flush=True,
    )


if __name__ == "__main__":
    main()
