#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline improvement validation: (A) re-peg/queue, (B) ModelD reach, (C) TF_OH hold.

Governance:
  WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY=OFF AUTO_APPLY_LIVE=False
  ledger_append=False; does NOT modify distilled_entry_ev_lut / PEG_v3/v4
  Does NOT touch feeder / RT100 / Alpha SHADOW PIDs
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in os.sys.path:
    os.sys.path.insert(0, str(ROOT))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY == "OFF"
assert AUTO_APPLY_LIVE is False

JST = timezone(timedelta(hours=9))
FEATURE_LAKE = ROOT / "data" / "feature_lake"
OUT_DIR = ROOT / "data" / "research" / "signal_interaction"

QUEUE_NEED = 0.011
SIZE_BTC = 0.001
TICK = 1.0
COOLDOWN_S = 30.0
EDGE_STRIDE_S = 5.0
N_WF = 5
LEAK_PREFIXES = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")
X_COLS = [
    "micro_dev",
    "spread_bp",
    "book_replenish_ratio",
    "liquidity_evaporate_tail",
    "queue_depletion_rate_bid",
    "queue_depletion_rate_ask",
    "cancel_spike_no_taker",
]


def assert_no_leak(cols: Sequence[str]) -> None:
    for c in cols:
        low = c.lower()
        for p in LEAK_PREFIXES:
            assert not low.startswith(p), f"LEAK:{c}"


def _pf(arr: np.ndarray) -> float:
    if len(arr) == 0:
        return float("nan")
    pos = float(arr[arr > 0].sum())
    neg = float(-arr[arr < 0].sum())
    if neg < 1e-12:
        return 99.0 if pos > 0 else 0.0
    return pos / neg


def _maxdd(arr: np.ndarray) -> float:
    if len(arr) == 0:
        return 0.0
    eq = np.cumsum(arr)
    return float((eq - np.maximum.accumulate(eq)).min())


def _pnl_bp(side: float, entry: float, exit_: float) -> float:
    if entry <= 0 or exit_ <= 0:
        return 0.0
    return float(side * (exit_ - entry) / entry * 1e4)


def quote_px(side: float, bb: float, ba: float, ticks_off: int) -> float:
    if side > 0:
        return float(bb) - float(ticks_off) * TICK
    return float(ba) + float(ticks_off) * TICK


@dataclass
class Agg:
    placed: int = 0
    fills: int = 0
    nets: List[float] = field(default_factory=list)
    filled: List[float] = field(default_factory=list)
    holds: List[float] = field(default_factory=list)
    repegs: int = 0
    pulls: int = 0

    def summary(self) -> Dict[str, Any]:
        f = np.asarray(self.filled, dtype=np.float64)
        n = np.asarray(self.nets, dtype=np.float64)
        return {
            "placed_n": self.placed,
            "fill_n": self.fills,
            "fill_rate": round(self.fills / self.placed, 4) if self.placed else 0.0,
            "N": int(len(f)),
            "bp_per_fill": round(float(f.mean()), 4) if len(f) else None,
            "bp_per_RT": round(float(f.mean()), 4) if len(f) else None,
            "Net_bp": round(float(n.sum()), 4) if len(n) else 0.0,
            "PF": round(_pf(f), 4) if len(f) else None,
            "MaxDD_bp": round(_maxdd(f), 4) if len(f) else 0.0,
            "mean_hold_s": round(float(np.mean(self.holds)), 2) if self.holds else None,
            "repeg_n": self.repegs,
            "pull_n": self.pulls,
            "WR_pct": round(100.0 * float((f > 0).mean()), 2) if len(f) else None,
        }


def load_feature_lake() -> Dict[str, np.ndarray]:
    need = {
        "t_sec",
        "mid",
        "bb",
        "ba",
        "micro_dev",
        "spread_bp",
        "book_replenish_ratio",
        "liquidity_evaporate_tail",
        "queue_depletion_rate_bid",
        "queue_depletion_rate_ask",
        "cancel_spike_no_taker",
    }
    data = {c: [] for c in sorted(need)}
    files = sorted(FEATURE_LAKE.rglob("*.parquet"))
    if not files:
        raise FileNotFoundError(FEATURE_LAKE)
    for f in files:
        names = set(pq.ParquetFile(f).schema_arrow.names)
        cols = [c for c in need if c in names]
        d = pq.read_table(f, columns=cols).to_pydict()
        n = len(next(iter(d.values())))
        for c in need:
            data[c].extend(d[c] if c in d else [float("nan")] * n)
    out = {c: np.nan_to_num(np.asarray(v, dtype=np.float64), nan=0.0) for c, v in data.items()}
    order = np.argsort(out["t_sec"])
    for c in out:
        out[c] = out[c][order]
    return out


def build_edges(fl: Dict[str, np.ndarray], mode: str = "fade") -> np.ndarray:
    """Causal edges. fade=maker mean-reversion; ofi_proxy≈ModelD-like; oh_proxy≈overheat pulse."""
    n = len(fl["t_sec"])
    edges = np.zeros(n, dtype=np.float64)
    last = -1e18
    for i in range(n):
        t = float(fl["t_sec"][i])
        if t - last < EDGE_STRIDE_S:
            continue
        if fl["bb"][i] <= 0 or fl["ba"][i] <= fl["bb"][i] or fl["mid"][i] <= 0:
            continue
        micro = float(fl["micro_dev"][i])
        if mode == "fade":
            if abs(micro) < 0.35:
                continue
            side = -1.0 if micro > 0 else 1.0
        elif mode == "modeld":
            # OFI×WOBI proxy: require stronger micro + replenish not collapsing
            if abs(micro) < 0.5:
                continue
            if float(fl["book_replenish_ratio"][i]) < 0.15:
                continue
            side = -1.0 if micro > 0 else 1.0
        elif mode == "tfoh":
            # overheat-stall proxy: large |micro| then continue with fade side
            if abs(micro) < 0.8:
                continue
            side = -1.0 if micro > 0 else 1.0
        else:
            continue
        edges[i] = side
        last = t
    return edges


# ---------------------------------------------------------------------------
# (A) Re-peg / queue discipline policies
# ---------------------------------------------------------------------------


def simulate_quote_policy(
    fl: Dict[str, np.ndarray],
    edges: np.ndarray,
    i0: int,
    i1: int,
    *,
    min_rest_s: float,
    max_repeg: int,
    freeze_after_max: bool,
    ticks_off: int,
    quote_hold_s: float,
    mark_horizon_s: float,
) -> Agg:
    """Maker tip quote with bounded tip-chase. No PEGCross / no PEG_v3 package."""
    agg = Agg()
    ts = fl["t_sec"]
    n = len(ts)
    cool = -1e18
    idx = np.where(edges[i0:i1] != 0)[0] + i0
    for i in idx:
        if float(ts[i]) < cool:
            continue
        side = float(edges[i])
        bb0, ba0 = float(fl["bb"][i]), float(fl["ba"][i])
        px = quote_px(side, bb0, ba0, ticks_off)
        posted = float(ts[i])
        q_left = QUEUE_NEED - SIZE_BTC
        repegs = 0
        t_end = posted + quote_hold_s
        j_end = int(np.searchsorted(ts, t_end, side="right"))
        filled = False
        fill_j = None
        agg.placed += 1
        for j in range(i + 1, min(j_end, n)):
            now = float(ts[j])
            age = now - posted
            desired = quote_px(side, float(fl["bb"][j]), float(fl["ba"][j]), ticks_off)
            if age >= min_rest_s and abs(desired - px) >= TICK - 1e-9:
                if repegs < max_repeg:
                    px = desired
                    q_left = QUEUE_NEED - SIZE_BTC
                    posted = now
                    repegs += 1
                    agg.repegs += 1
                elif freeze_after_max:
                    pass  # hold stale limit; do not chase
                else:
                    # pull (cancel) — counts as over-pull risk path
                    agg.pulls += 1
                    break
            # fill model
            hit = max(0.0, float(fl["queue_depletion_rate_bid"][j] if side > 0 else fl["queue_depletion_rate_ask"][j]))
            dt = max(1e-6, float(ts[j] - ts[j - 1]))
            eat = hit * dt
            if side > 0:
                if float(fl["ba"][j]) <= px + 1e-9:
                    filled = True
                    fill_j = j
                    break
                if float(fl["bb"][j]) <= px + 1e-9:
                    if q_left > 0:
                        take = min(q_left, eat)
                        q_left -= take
                        eat -= take
                    if eat > 0 and q_left <= 1e-12:
                        filled = True
                        fill_j = j
                        break
            else:
                if float(fl["bb"][j]) >= px - 1e-9:
                    filled = True
                    fill_j = j
                    break
                if float(fl["ba"][j]) >= px - 1e-9:
                    if q_left > 0:
                        take = min(q_left, eat)
                        q_left -= take
                        eat -= take
                    if eat > 0 and q_left <= 1e-12:
                        filled = True
                        fill_j = j
                        break
        if filled and fill_j is not None:
            j_ex = int(np.searchsorted(ts, float(ts[fill_j]) + mark_horizon_s, side="left"))
            exit_mid = float(fl["mid"][j_ex if j_ex < n else n - 1])
            bp = _pnl_bp(side, float(px), exit_mid)
            agg.fills += 1
            agg.filled.append(bp)
            agg.nets.append(bp)
            agg.holds.append(float(ts[fill_j]) - float(ts[i]))
        else:
            agg.nets.append(0.0)
        cool = float(ts[i]) + COOLDOWN_S
    return agg


# ---------------------------------------------------------------------------
# (B) ModelD placement / reachability
# ---------------------------------------------------------------------------


def simulate_modeld_placement(
    fl: Dict[str, np.ndarray],
    edges: np.ndarray,
    i0: int,
    i1: int,
    *,
    ticks_off: int,
    min_opp_vel: float,
    quote_hold_s: float,
    min_rest_s: float,
    max_repeg: int,
    mark_horizon_s: float,
) -> Agg:
    """Eligibility gate on opp queue-depletion; optional no-skew tip join."""
    agg = Agg()
    ts = fl["t_sec"]
    n = len(ts)
    cool = -1e18
    idx = np.where(edges[i0:i1] != 0)[0] + i0
    for i in idx:
        if float(ts[i]) < cool:
            continue
        side = float(edges[i])
        opp = float(fl["queue_depletion_rate_bid"][i] if side > 0 else fl["queue_depletion_rate_ask"][i])
        if opp < min_opp_vel:
            # skip place — improves fill_rate of placed, may cut N
            continue
        # reuse quote engine with bounded chase
        # synthetic single-edge array slice
        e2 = np.zeros_like(edges)
        e2[i] = side
        sub = simulate_quote_policy(
            fl,
            e2,
            i,
            min(i + 1, n),
            min_rest_s=min_rest_s,
            max_repeg=max_repeg,
            freeze_after_max=True,
            ticks_off=ticks_off,
            quote_hold_s=quote_hold_s,
            mark_horizon_s=mark_horizon_s,
        )
        # merge (only this edge can place)
        agg.placed += sub.placed
        agg.fills += sub.fills
        agg.nets.extend(sub.nets)
        agg.filled.extend(sub.filled)
        agg.holds.extend(sub.holds)
        agg.repegs += sub.repegs
        agg.pulls += sub.pulls
        cool = float(ts[i]) + COOLDOWN_S
    return agg


# ---------------------------------------------------------------------------
# (C) TF_OH hold / reversal exit (post-fill path rules; L0 soft-first preserved)
# ---------------------------------------------------------------------------


def simulate_tfoh_exits(
    fl: Dict[str, np.ndarray],
    edges: np.ndarray,
    i0: int,
    i1: int,
    *,
    hold_cap_s: float,
    reverse_bp: float,
    min_hold_before_rev_s: float,
    entry_ticks_off: int,
    quote_hold_s: float,
    baseline_horizon_s: float,
) -> Agg:
    """Fill at tip then exit by TP soft proxy / hold_cap / reverse MAE — no FLATTEN_HARD change.

    Soft-first: exits are mark-to-mid at rule time (maker-ish), not forced PEGCross.
    FLATTEN_HARD floor (-90 research) left untouched as catastrophic only if mid ≤ -90.
    """
    agg = Agg()
    ts = fl["t_sec"]
    mid = fl["mid"]
    n = len(ts)
    cool = -1e18
    idx = np.where(edges[i0:i1] != 0)[0] + i0
    for i in idx:
        if float(ts[i]) < cool:
            continue
        side = float(edges[i])
        # entry fill attempt (bounded no-chase tip)
        e2 = np.zeros_like(edges)
        e2[i] = side
        ent = simulate_quote_policy(
            fl,
            e2,
            i,
            min(i + 1, n),
            min_rest_s=2.5,
            max_repeg=0,
            freeze_after_max=True,
            ticks_off=entry_ticks_off,
            quote_hold_s=quote_hold_s,
            mark_horizon_s=1.0,  # placeholder; we recompute exit below
        )
        if ent.fills == 0:
            cool = float(ts[i]) + COOLDOWN_S
            continue
        # find fill index approximately: search first touch after i
        px = quote_px(side, float(fl["bb"][i]), float(fl["ba"][i]), entry_ticks_off)
        fill_j = None
        q_left = QUEUE_NEED - SIZE_BTC
        j_end = int(np.searchsorted(ts, float(ts[i]) + quote_hold_s, side="right"))
        for j in range(i + 1, min(j_end, n)):
            hit = max(0.0, float(fl["queue_depletion_rate_bid"][j] if side > 0 else fl["queue_depletion_rate_ask"][j]))
            dt = max(1e-6, float(ts[j] - ts[j - 1]))
            eat = hit * dt
            if side > 0 and float(fl["ba"][j]) <= px + 1e-9:
                fill_j = j
                break
            if side < 0 and float(fl["bb"][j]) >= px - 1e-9:
                fill_j = j
                break
            if side > 0 and float(fl["bb"][j]) <= px + 1e-9:
                if q_left > 0:
                    take = min(q_left, eat)
                    q_left -= take
                    eat -= take
                if eat > 0 and q_left <= 1e-12:
                    fill_j = j
                    break
            if side < 0 and float(fl["ba"][j]) >= px - 1e-9:
                if q_left > 0:
                    take = min(q_left, eat)
                    q_left -= take
                    eat -= take
                if eat > 0 and q_left <= 1e-12:
                    fill_j = j
                    break
        if fill_j is None:
            cool = float(ts[i]) + COOLDOWN_S
            continue
        entry_px = float(px)
        # path exit — mirrors Alpha soft-first: EXIT_FLOW arms at >=15s, waits 60s (SOFT_60S)
        t_fill = float(ts[fill_j])
        j_hard = int(np.searchsorted(ts, t_fill + baseline_horizon_s, side="left"))
        exit_j = min(j_hard, n - 1)
        reason = "MAX_HOLD_HORIZON"
        peak_fav = 0.0
        soft_deadline = None  # unix time when soft wait completes
        for j in range(fill_j + 1, min(j_hard + 1, n)):
            now = float(ts[j])
            hold = now - t_fill
            m = float(mid[j])
            u = _pnl_bp(side, entry_px, m)
            peak_fav = max(peak_fav, u)
            # catastrophic floor (unchanged; TF SL=-90) — urgency cross path not modeled as extra fee
            if u <= -90:
                exit_j = j
                reason = "FLATTEN_HARD"
                break
            if u >= 15:
                exit_j = j
                reason = "TP"
                break
            # arm EXIT_FLOW soft wait (Alpha: soft then SOFT_60S_TAKER after 60s)
            if soft_deadline is None and hold >= 15 and float(fl["micro_dev"][j]) * side > 0.05:
                soft_deadline = now + 60.0
            if soft_deadline is not None and now >= soft_deadline:
                exit_j = j
                reason = "SOFT_60S_AFTER_EXIT_FLOW"
                break
            # candidate: hold cap (soft mark exit; does not alter FLATTEN_HARD)
            if hold_cap_s < baseline_horizon_s and hold >= hold_cap_s:
                exit_j = j
                reason = "HOLD_CAP"
                break
            # candidate: reversal giveback from peak
            if hold >= min_hold_before_rev_s and peak_fav >= 3.0 and (peak_fav - u) >= reverse_bp:
                exit_j = j
                reason = "REVERSAL_GIVEBACK"
                break
        bp = _pnl_bp(side, entry_px, float(mid[exit_j]))
        hold_s = float(ts[exit_j]) - t_fill
        agg.placed += 1
        agg.fills += 1
        agg.filled.append(bp)
        agg.nets.append(bp)
        agg.holds.append(hold_s)
        cool = float(ts[i]) + COOLDOWN_S
    return agg


def wf_nets(fl, edges, split, n, runner) -> Tuple[str, List[float]]:
    folds = np.array_split(np.arange(split, n), N_WF)
    nets = []
    for fold in folds:
        if len(fold) == 0:
            continue
        f0, f1 = int(fold[0]), int(fold[-1]) + 1
        s = runner(f0, f1).summary()
        nets.append(float(s["Net_bp"]))
    wins = sum(1 for x in nets if x > 0)
    return f"{wins}/{len(nets)}", nets


def gate_vs_base(cand: Dict[str, Any], base: Dict[str, Any]) -> Dict[str, Any]:
    n = cand.get("N") or 0
    gates = {
        "g_N_ge_30": n >= 30,
        "g_net_ge_base": float(cand["Net_bp"]) >= float(base["Net_bp"]),
        "g_bp_fill_ge_base": (
            cand.get("bp_per_fill") is not None
            and base.get("bp_per_fill") is not None
            and cand["bp_per_fill"] >= base["bp_per_fill"]
        ),
        "g_fill_rate_not_collapse": float(cand["fill_rate"]) >= 0.5 * float(base["fill_rate"]) if base["fill_rate"] > 0 else True,
        "g_WF_ge_3_of_5": False,  # filled later
    }
    return gates


def main() -> int:
    t0 = time.time()
    assert_no_leak(X_COLS)
    fl = load_feature_lake()
    n = len(fl["t_sec"])
    split = int(n * 0.60)
    assert float(fl["t_sec"][:split].max()) < float(fl["t_sec"][split:].min())

    edges_fade = build_edges(fl, "fade")
    edges_md = build_edges(fl, "modeld")
    edges_oh = build_edges(fl, "tfoh")

    report: Dict[str, Any] = {
        "ts_jst": datetime.now(JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY": AUTO_APPLY,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            "ledger_append": False,
            "lut_modified": False,
            "peg_v3_v4": "NOT_PROMOTED",
            "services_untouched": True,
        },
        "hypotheses": {
            "A": "Bound tip-chase (max_repeg) / freeze after max to avoid JoinQueue 0.011 resets without mass pull",
            "B": "ModelD: remove defensive skew (ticks_off=0) + opp_vel eligibility to raise fill reach without over-posting",
            "C": "TF_OH: hold_cap 90–180s and/or reversal giveback exit to cut long-hold flip drag; keep FLATTEN_HARD=-90",
        },
        "data": {
            "rows": n,
            "split": split,
            "span_h": round((float(fl["t_sec"][-1]) - float(fl["t_sec"][0])) / 3600.0, 3),
            "n_edges_fade_oos": int(np.sum(edges_fade[split:] != 0)),
            "n_edges_modeld_oos": int(np.sum(edges_md[split:] != 0)),
            "n_edges_tfoh_oos": int(np.sum(edges_oh[split:] != 0)),
        },
        "A_repeg": [],
        "B_modeld": [],
        "C_tfoh": [],
    }

    # ---- A ----
    a_cfgs = [
        ("A0_baseline_chase_inf", dict(min_rest_s=2.5, max_repeg=99, freeze_after_max=True, ticks_off=0)),
        ("A1_max_repeg1_freeze", dict(min_rest_s=2.5, max_repeg=1, freeze_after_max=True, ticks_off=0)),
        ("A2_no_chase_freeze", dict(min_rest_s=2.5, max_repeg=0, freeze_after_max=True, ticks_off=0)),
        ("A3_minrest5_maxrepeg2", dict(min_rest_s=5.0, max_repeg=2, freeze_after_max=True, ticks_off=0)),
        ("A4_max_repeg1_then_pull", dict(min_rest_s=2.5, max_repeg=1, freeze_after_max=False, ticks_off=0)),
    ]
    a_rows = []
    for name, kw in a_cfgs:
        def runner(f0, f1, kw=kw):
            return simulate_quote_policy(
                fl, edges_fade, f0, f1, quote_hold_s=60.0, mark_horizon_s=60.0, **kw
            )
        oos = runner(split, n).summary()
        wf, fold_nets = wf_nets(fl, edges_fade, split, n, runner)
        oos["policy"] = name
        oos["WF"] = wf
        oos["WF_fold_net_bp"] = [round(x, 3) for x in fold_nets]
        a_rows.append(oos)
    base_a = next(r for r in a_rows if r["policy"].startswith("A0"))
    for r in a_rows:
        g = gate_vs_base(r, base_a)
        g["g_WF_ge_3_of_5"] = int(r["WF"].split("/")[0]) >= 3 if "/" in r["WF"] else False
        # A0 is reference
        if r["policy"].startswith("A0"):
            r["verdict"] = "REF_BASELINE"
            r["gates"] = g
            r["gate_pass_all"] = None
        else:
            # for A: allow net>=base OR bp_fill improve without fill_rate collapse and N>=30
            r["gates"] = g
            ok = g["g_N_ge_30"] and g["g_fill_rate_not_collapse"] and (g["g_net_ge_base"] or g["g_bp_fill_ge_base"]) and g["g_WF_ge_3_of_5"]
            r["gate_pass_all"] = ok
            r["verdict"] = "PASS_RESEARCH" if ok else ("NEED_MORE_DATA" if not g["g_N_ge_30"] else "FAIL_RESEARCH")
        report["A_repeg"].append(r)

    # ---- B ----
    b_cfgs = [
        ("B0_skew1_baseline", dict(ticks_off=1, min_opp_vel=0.0, max_repeg=1)),
        ("B1_tip0_no_skew", dict(ticks_off=0, min_opp_vel=0.0, max_repeg=1)),
        ("B2_tip0_oppvel_gate", dict(ticks_off=0, min_opp_vel=0.002, max_repeg=1)),
        ("B3_skew1_oppvel_gate", dict(ticks_off=1, min_opp_vel=0.002, max_repeg=1)),
        ("B4_tip0_no_chase_oppvel", dict(ticks_off=0, min_opp_vel=0.002, max_repeg=0)),
    ]
    b_rows = []
    for name, kw in b_cfgs:
        def runner(f0, f1, kw=kw):
            return simulate_modeld_placement(
                fl,
                edges_md,
                f0,
                f1,
                quote_hold_s=60.0,
                min_rest_s=2.5,
                mark_horizon_s=60.0,
                **kw,
            )
        oos = runner(split, n).summary()
        wf, fold_nets = wf_nets(fl, edges_md, split, n, runner)
        oos["policy"] = name
        oos["WF"] = wf
        oos["WF_fold_net_bp"] = [round(x, 3) for x in fold_nets]
        b_rows.append(oos)
    base_b = next(r for r in b_rows if r["policy"].startswith("B0"))
    for r in b_rows:
        g = gate_vs_base(r, base_b)
        g["g_WF_ge_3_of_5"] = int(r["WF"].split("/")[0]) >= 3 if "/" in r["WF"] else False
        if r["policy"].startswith("B0"):
            r["verdict"] = "REF_BASELINE"
            r["gates"] = g
            r["gate_pass_all"] = None
        else:
            r["gates"] = g
            ok = g["g_N_ge_30"] and g["g_fill_rate_not_collapse"] and (g["g_net_ge_base"] or g["g_bp_fill_ge_base"]) and g["g_WF_ge_3_of_5"]
            r["gate_pass_all"] = ok
            r["verdict"] = "PASS_RESEARCH" if ok else ("NEED_MORE_DATA" if not g["g_N_ge_30"] else "FAIL_RESEARCH")
        report["B_modeld"].append(r)

    # ---- C ----
    c_cfgs = [
        ("C0_baseline_h900", dict(hold_cap_s=900.0, reverse_bp=99.0, min_hold_before_rev_s=9999.0)),
        ("C1_holdcap_90s", dict(hold_cap_s=90.0, reverse_bp=99.0, min_hold_before_rev_s=9999.0)),
        ("C2_holdcap_180s", dict(hold_cap_s=180.0, reverse_bp=99.0, min_hold_before_rev_s=9999.0)),
        ("C3_reversal_8bp", dict(hold_cap_s=900.0, reverse_bp=8.0, min_hold_before_rev_s=30.0)),
        ("C4_hold90_rev8", dict(hold_cap_s=90.0, reverse_bp=8.0, min_hold_before_rev_s=20.0)),
    ]
    c_rows = []
    for name, kw in c_cfgs:
        def runner(f0, f1, kw=kw):
            return simulate_tfoh_exits(
                fl,
                edges_oh,
                f0,
                f1,
                entry_ticks_off=0,
                quote_hold_s=60.0,
                baseline_horizon_s=900.0,
                **kw,
            )
        oos = runner(split, n).summary()
        wf, fold_nets = wf_nets(fl, edges_oh, split, n, runner)
        oos["policy"] = name
        oos["WF"] = wf
        oos["WF_fold_net_bp"] = [round(x, 3) for x in fold_nets]
        c_rows.append(oos)
    base_c = next(r for r in c_rows if r["policy"].startswith("C0"))
    for r in c_rows:
        g = gate_vs_base(r, base_c)
        g["g_WF_ge_3_of_5"] = int(r["WF"].split("/")[0]) >= 3 if "/" in r["WF"] else False
        g["g_maxdd_not_worse"] = float(r["MaxDD_bp"]) >= float(base_c["MaxDD_bp"]) - 1e-9  # less negative is larger
        if r["policy"].startswith("C0"):
            r["verdict"] = "REF_BASELINE"
            r["gates"] = g
            r["gate_pass_all"] = None
        else:
            r["gates"] = g
            ok = (
                g["g_N_ge_30"]
                and g["g_net_ge_base"]
                and g["g_WF_ge_3_of_5"]
                and g["g_maxdd_not_worse"]
            )
            r["gate_pass_all"] = ok
            r["verdict"] = "PASS_RESEARCH" if ok else ("NEED_MORE_DATA" if not g["g_N_ge_30"] else "FAIL_RESEARCH")
        report["C_tfoh"].append(r)

    report["summary"] = {
        "A_pass": [r["policy"] for r in report["A_repeg"] if r.get("gate_pass_all")],
        "B_pass": [r["policy"] for r in report["B_modeld"] if r.get("gate_pass_all")],
        "C_pass": [r["policy"] for r in report["C_tfoh"] if r.get("gate_pass_all")],
        "overall": "PASS_ANY" if any(
            r.get("gate_pass_all") for block in (report["A_repeg"], report["B_modeld"], report["C_tfoh"]) for r in block
        ) else "FAIL_NO_CANDIDATE_PASS",
    }
    report["elapsed_s"] = round(time.time() - t0, 3)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stem = "imp_val_repeg_modeld_tfoh"
    jp = OUT_DIR / f"{stem}.json"
    mp = OUT_DIR / f"{stem}.md"
    jp.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")

    lines = [
        "# Improvement Validation — Re-peg / ModelD / TF_OH (bp)\n",
        f"- ts_jst: `{report['ts_jst']}`\n",
        "- governance: WIRE=NO LIVE=OFF AUTO_APPLY=OFF ledger_append=False peg_v3/v4 not promoted\n",
        f"- rows={report['data']['rows']} span_h={report['data']['span_h']} elapsed_s={report['elapsed_s']}\n",
        "\n## A Re-peg / Queue\n\n",
        "| policy | fill_rate | N | bp/fill | Net_bp | PF | MaxDD_bp | WF | verdict |\n",
        "|---|---:|---:|---:|---:|---:|---:|---|---|\n",
    ]
    for r in report["A_repeg"]:
        lines.append(
            f"| {r['policy']} | {r['fill_rate']} | {r['N']} | {r['bp_per_fill']} | {r['Net_bp']} | {r['PF']} | {r['MaxDD_bp']} | {r['WF']} | {r['verdict']} |\n"
        )
    lines += [
        "\n## B ModelD Reach\n\n",
        "| policy | fill_rate | N | bp/fill | Net_bp | PF | MaxDD_bp | WF | verdict |\n",
        "|---|---:|---:|---:|---:|---:|---:|---|---|\n",
    ]
    for r in report["B_modeld"]:
        lines.append(
            f"| {r['policy']} | {r['fill_rate']} | {r['N']} | {r['bp_per_fill']} | {r['Net_bp']} | {r['PF']} | {r['MaxDD_bp']} | {r['WF']} | {r['verdict']} |\n"
        )
    lines += [
        "\n## C TF_OH Hold / Reversal\n\n",
        "| policy | N | bp/RT | Net_bp | PF | MaxDD_bp | mean_hold_s | WF | verdict |\n",
        "|---|---:|---:|---:|---:|---:|---:|---|---|\n",
    ]
    for r in report["C_tfoh"]:
        lines.append(
            f"| {r['policy']} | {r['N']} | {r['bp_per_RT']} | {r['Net_bp']} | {r['PF']} | {r['MaxDD_bp']} | {r['mean_hold_s']} | {r['WF']} | {r['verdict']} |\n"
        )
    lines.append(f"\n## Summary\n\n```\n{json.dumps(report['summary'], ensure_ascii=False)}\n```\n")
    mp.write_text("".join(lines))
    sha = hashlib.sha256(jp.read_bytes()).hexdigest()
    with mp.open("a") as fh:
        fh.write(f"\nSHA256(json)={sha}\nSHA256[:8]={sha[:8]}\n")

    print("REPORT_JSON", jp)
    print("REPORT_MD", mp)
    print("SHA256_8", sha[:8])
    print("SUMMARY", json.dumps(report["summary"]))
    for block in ("A_repeg", "B_modeld", "C_tfoh"):
        for r in report[block]:
            print(
                "ROW",
                block,
                r["policy"],
                "fr",
                r["fill_rate"],
                "N",
                r["N"],
                "bp",
                r.get("bp_per_fill") or r.get("bp_per_RT"),
                "net",
                r["Net_bp"],
                "PF",
                r["PF"],
                "dd",
                r["MaxDD_bp"],
                "hold",
                r.get("mean_hold_s"),
                "WF",
                r["WF"],
                r["verdict"],
            )
    print("ELAPSED_S", report["elapsed_s"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
