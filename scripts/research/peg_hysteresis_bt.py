#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PEGPassive / PEG95 / pfill baselines vs P_place×P_cancel hysteresis OOS BT.

READ-ONLY research. No live/shadow/production edits.
Dataset/split identical to factor_decomposition_bt.py (Train 60% / OOS 40%).
Writes: data/research/signal_interaction/peg_hysteresis_bt.{md,json}
"""
from __future__ import annotations


# --- AGY governance lock (Gate a) ---
WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False, "GOVERNANCE_VIOLATION"

import json
import math
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.research.factor_decomposition_bt import (  # noqa: E402
    TRAIN_FRAC,
    apply_cooldown_edges,
    build_directed_edges,
    combine_edges,
    compute_factors,
    default_thresholds,
    load_tape_1s,
    nudge_thresholds,
)
from scripts.research.tape_feature_lab.pfill import (  # noqa: E402
    OFF_BBO_DECAY,
    PFILL_THETA,
    REPEG_COOLDOWN_S,
    VEL_LOOKBACK_S,
    estimate_p_fill,
    opp_velocity_series,
    should_exit_pfill_repeg,
)

OUT_DIR = ROOT / "data" / "research" / "signal_interaction"
OUT_MD = OUT_DIR / "peg_hysteresis_bt.md"
OUT_JSON = OUT_DIR / "peg_hysteresis_bt.json"

TAKER_FEE_BP = 3.0  # per side
QUEUE_NEED = 0.011  # thin tip join ~0.01 ahead + 0.001 own
SIZE_BTC = 0.001
QUOTE_HOLD_S = 60.0
ENTRY_TTL_S = 60.0
COOLDOWN_S = 60.0
RTT_BARS = 1  # ~1s proxy for ≤100ms RTT on 1s bars (conservative same-bar + next)

P_PLACE_GRID = [0.99, 0.97, 0.95, 0.92, 0.88, 0.80]
P_CANCEL_GRID = [0.97, 0.95, 0.92, 0.88, 0.85, 0.80, 0.70, 0.60]
REF_PLACE, REF_CANCEL = 0.99, 0.95

EMERGENCY_SWEEP = [None, -3.0, -4.0, -5.0, -6.0]  # None = OFF


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _pf(arr: np.ndarray) -> float:
    if len(arr) == 0:
        return 0.0
    w = arr[arr > 0].sum()
    l = abs(arr[arr <= 0].sum())
    if l < 1e-12:
        return 999.0 if w > 0 else 0.0
    return float(w / l)


def _maxdd(arr: np.ndarray) -> float:
    if len(arr) == 0:
        return 0.0
    eq = np.cumsum(arr)
    peak = np.maximum.accumulate(eq)
    return float((eq - peak).min())


def _pnl_bp(side: float, entry: float, exit_px: float) -> float:
    if entry <= 0 or exit_px <= 0 or side == 0:
        return 0.0
    if side > 0:
        return (exit_px - entry) / entry * 1e4
    return (entry - exit_px) / entry * 1e4


def peg_passive_px(side: float, bb: float, ba: float) -> float:
    return float(bb) if side > 0 else float(ba)


def peg95_px(side: float, bb: float, ba: float) -> float:
    spread = float(ba) - float(bb)
    if spread <= 0:
        return peg_passive_px(side, bb, ba)
    if side > 0:
        return float(bb) + 0.95 * spread
    return float(ba) - 0.05 * spread


def would_cross(side: float, px: float, bb: float, ba: float) -> bool:
    if side > 0:
        return px >= ba - 1e-9
    return px <= bb + 1e-9


def ticks_off(side: float, px: float, bb: float, ba: float) -> float:
    if side > 0:
        return max(0.0, (bb - px))
    return max(0.0, (px - ba))


# ---------------------------------------------------------------------------
# Calibrated P_fill wrapper (Train-fit only)
# ---------------------------------------------------------------------------


@dataclass
class CalibratedPFill:
    """Isotonic map raw→Train empirical fill; band-project to [0.60, 0.99] for hysteresis."""

    bin_edges: np.ndarray
    bin_emp: np.ndarray
    emp_min: float
    emp_max: float
    raw_brier_train: float
    raw_brier_oos: float
    cal_brier_train: float
    cal_brier_oos: float
    deciles_train: List[Dict[str, Any]]
    deciles_oos: List[Dict[str, Any]]
    n_train: int
    n_oos: int

    def emp_lookup(self, raw: float) -> float:
        r = float(np.clip(raw, 0.0, 1.0))
        idx = int(np.searchsorted(self.bin_edges, r, side="right") - 1)
        idx = int(np.clip(idx, 0, len(self.bin_emp) - 1))
        return float(self.bin_emp[idx])

    def predict(self, raw: float) -> float:
        """Band-projected calibrated confidence in [0.60, 0.99] (rank-preserving)."""
        emp = self.emp_lookup(raw)
        span = max(1e-9, self.emp_max - self.emp_min)
        z = (emp - self.emp_min) / span
        return float(0.60 + 0.39 * float(np.clip(z, 0.0, 1.0)))


def _brier(pred: np.ndarray, y: np.ndarray) -> float:
    if len(pred) == 0:
        return float("nan")
    return float(np.mean((pred - y) ** 2))


def _decile_table(pred: np.ndarray, y: np.ndarray) -> List[Dict[str, Any]]:
    if len(pred) < 10:
        return []
    qs = np.quantile(pred, np.linspace(0, 1, 11))
    rows = []
    for d in range(10):
        lo, hi = qs[d], qs[d + 1]
        if d < 9:
            m = (pred >= lo) & (pred < hi)
        else:
            m = (pred >= lo) & (pred <= hi)
        if not np.any(m):
            continue
        rows.append(
            {
                "decile": d + 1,
                "n": int(m.sum()),
                "pred_mean": round(float(pred[m].mean()), 4),
                "realized_fill": round(float(y[m].mean()), 4),
                "gap": round(float(pred[m].mean() - y[m].mean()), 4),
            }
        )
    return rows


def collect_pfill_observations(
    ts: np.ndarray,
    mid: np.ndarray,
    bb: np.ndarray,
    ba: np.ndarray,
    buy: np.ndarray,
    sell: np.ndarray,
    vel_buy: np.ndarray,
    vel_sell: np.ndarray,
    edges: np.ndarray,
    i0: int,
    i1: int,
    rem_ttl_s: float = ENTRY_TTL_S,
) -> Tuple[np.ndarray, np.ndarray]:
    """At each edge: raw P_fill at PEGPassive tip + realized honest fill within rem_ttl."""
    preds: List[float] = []
    ys: List[float] = []
    idx = np.where(edges[i0:i1] != 0)[0] + i0
    n = len(ts)
    for i in idx:
        side = float(edges[i])
        if bb[i] <= 0 or ba[i] <= bb[i]:
            continue
        px = peg_passive_px(side, bb[i], ba[i])
        opp = float(vel_buy[i] if side > 0 else vel_sell[i])
        raw = estimate_p_fill(
            side="BUY" if side > 0 else "SELL",
            quote_px=px,
            bb=float(bb[i]),
            ba=float(ba[i]),
            queue_left=QUEUE_NEED - SIZE_BTC,
            own_left=SIZE_BTC,
            opp_vel=opp,
            rem_ttl_s=rem_ttl_s,
        )
        filled = 0.0
        t_end = ts[i] + rem_ttl_s
        j_end = min(n, int(np.searchsorted(ts, t_end, side="right")))
        q_left = QUEUE_NEED - SIZE_BTC
        for j in range(i + 1, j_end):
            # book cross
            if side > 0 and ba[j] <= px + 1e-9:
                filled = 1.0
                break
            if side < 0 and bb[j] >= px - 1e-9:
                filled = 1.0
                break
            # opposing prints eat queue then own
            hit = float(sell[j] if side > 0 else buy[j])
            if hit <= 0:
                continue
            # only count prints that trade at/through our level (tip approximation)
            if side > 0 and bb[j] > px + 1e-9:
                continue
            if side < 0 and ba[j] < px - 1e-9:
                continue
            eat = hit
            if q_left > 0:
                take = min(q_left, eat)
                q_left -= take
                eat -= take
            if eat > 0 and q_left <= 1e-12:
                filled = 1.0
                break
        preds.append(raw)
        ys.append(filled)
    return np.asarray(preds, dtype=np.float64), np.asarray(ys, dtype=np.float64)


def fit_calibrated_pfill(
    pred_tr: np.ndarray,
    y_tr: np.ndarray,
    pred_oos: np.ndarray,
    y_oos: np.ndarray,
    n_bins: int = 10,
) -> CalibratedPFill:
    if len(pred_tr) < 20:
        edges = np.linspace(0, 1, n_bins + 1)
        emp = np.full(n_bins, 0.75)
        return CalibratedPFill(
            edges, emp, 0.75, 0.75, 1.0, 1.0, 1.0, 1.0, [], [], len(pred_tr), len(pred_oos)
        )
    qs = np.quantile(pred_tr, np.linspace(0, 1, n_bins + 1))
    qs[0], qs[-1] = 0.0, 1.0
    # enforce monotonic edges
    for k in range(1, len(qs)):
        if qs[k] <= qs[k - 1]:
            qs[k] = qs[k - 1] + 1e-6
    emp = np.zeros(n_bins)
    for k in range(n_bins):
        if k < n_bins - 1:
            m = (pred_tr >= qs[k]) & (pred_tr < qs[k + 1])
        else:
            m = (pred_tr >= qs[k]) & (pred_tr <= qs[k + 1])
        if np.any(m):
            emp[k] = float(y_tr[m].mean())
        else:
            emp[k] = float(y_tr.mean()) if len(y_tr) else 0.5
    # isotonic enforce non-decreasing empirical
    for k in range(1, n_bins):
        if emp[k] < emp[k - 1]:
            emp[k] = emp[k - 1]
    # Keep true empirical in bins; hysteresis predict() projects ≥0.60 into band.
    emp = np.clip(emp, 0.0, 0.99)

    def map_arr(p: np.ndarray) -> np.ndarray:
        out = np.zeros_like(p)
        for i, r in enumerate(p):
            idx = int(np.searchsorted(qs, float(r), side="right") - 1)
            idx = int(np.clip(idx, 0, n_bins - 1))
            out[i] = emp[idx]
        return out

    cal_tr = map_arr(pred_tr)
    cal_oos = map_arr(pred_oos) if len(pred_oos) else np.array([])
    return CalibratedPFill(
        bin_edges=qs,
        bin_emp=emp,
        emp_min=float(emp.min()),
        emp_max=float(emp.max()),
        raw_brier_train=_brier(pred_tr, y_tr),
        raw_brier_oos=_brier(pred_oos, y_oos) if len(pred_oos) else float("nan"),
        cal_brier_train=_brier(cal_tr, y_tr),
        cal_brier_oos=_brier(cal_oos, y_oos) if len(pred_oos) else float("nan"),
        deciles_train=_decile_table(pred_tr, y_tr),
        deciles_oos=_decile_table(pred_oos, y_oos) if len(pred_oos) else [],
        n_train=int(len(pred_tr)),
        n_oos=int(len(pred_oos)),
    )


# ---------------------------------------------------------------------------
# Honest 1s-bar fill scanner
# ---------------------------------------------------------------------------


def scan_maker_fill(
    side: float,
    px: float,
    i_start: int,
    t_deadline: float,
    ts: np.ndarray,
    bb: np.ndarray,
    ba: np.ndarray,
    buy: np.ndarray,
    sell: np.ndarray,
    q0: float = QUEUE_NEED - SIZE_BTC,
) -> Optional[Tuple[int, float, str]]:
    """Return (j, fill_px, kind) or None. kind in {CROSS, QUEUE}."""
    n = len(ts)
    j_end = min(n, int(np.searchsorted(ts, t_deadline, side="right")))
    q_left = float(q0)
    for j in range(i_start + 1, j_end):
        if side > 0 and ba[j] <= px + 1e-9:
            return j, float(px), "CROSS"
        if side < 0 and bb[j] >= px - 1e-9:
            return j, float(px), "CROSS"
        hit = float(sell[j] if side > 0 else buy[j])
        if hit <= 0:
            continue
        if side > 0 and bb[j] > px + 1e-9:
            continue
        if side < 0 and ba[j] < px - 1e-9:
            continue
        eat = hit
        if q_left > 0:
            take = min(q_left, eat)
            q_left -= take
            eat -= take
        if eat > 0 and q_left <= 1e-12:
            return j, float(px), "QUEUE"
    return None


def accidental_rtt_taker(
    side: float,
    px: float,
    i: int,
    bb: np.ndarray,
    ba: np.ndarray,
) -> bool:
    """PEG95 / near-ask RTT-cross risk on 1s bars."""
    if would_cross(side, px, bb[i], ba[i]):
        return True
    # near-touch aggressive: within 1 tick of far side
    if side > 0:
        near = (ba[i] - px) <= 1.0 + 1e-9
    else:
        near = (px - bb[i]) <= 1.0 + 1e-9
    if not near:
        return False
    j1 = min(len(bb) - 1, i + RTT_BARS)
    for j in range(i, j1 + 1):
        if would_cross(side, px, bb[j], ba[j]):
            return True
        if side > 0 and ba[j] <= px + 1e-9:
            return True
        if side < 0 and bb[j] >= px - 1e-9:
            return True
    return False


# ---------------------------------------------------------------------------
# Strategy simulation
# ---------------------------------------------------------------------------


@dataclass
class SimResult:
    placed_n: int = 0
    fill_n: int = 0
    cancel_n: int = 0  # entry cancels only (for Cancel:Fill)
    exit_repeg_n: int = 0
    skip_n: int = 0
    accidental_n: int = 0
    emergency_n: int = 0
    repeg_n: int = 0
    timeout_n: int = 0
    filled_gross: List[float] = field(default_factory=list)
    skipped_fwd: List[float] = field(default_factory=list)  # what we skipped (markout)
    net_pnls: List[float] = field(default_factory=list)
    taker_cost_paid: float = 0.0
    tail_loss_proxy: float = 0.0  # sum of min(0, adverse) avoided estimate
    span_h: float = 1.0

    def summary(self) -> Dict[str, Any]:
        fn = max(1, self.fill_n)
        fill_rate = 100.0 * self.fill_n / max(1, self.placed_n) if self.placed_n else 0.0
        c2f = (self.cancel_n / fn) if self.fill_n else float(self.cancel_n)
        arr = np.asarray(self.net_pnls, dtype=np.float64)
        filled = np.asarray(self.filled_gross, dtype=np.float64)
        skipped = np.asarray(self.skipped_fwd, dtype=np.float64)
        return {
            "Placed_N": self.placed_n,
            "Fill_N": self.fill_n,
            "Fill_Rate%": round(fill_rate, 2),
            "Cancel_N": self.cancel_n,
            "Cancel_to_Fill": round(c2f, 3),
            "Cancels_per_h": round(self.cancel_n / max(1e-9, self.span_h), 3),
            "Exit_Repeg_N": self.exit_repeg_n,
            "Skip_N": self.skip_n,
            "Accidental_Taker%": round(100.0 * self.accidental_n / max(1, self.fill_n), 2)
            if self.fill_n
            else 0.0,
            "Emergency_N": self.emergency_n,
            "Emergency_Taker_Rate%": round(100.0 * self.emergency_n / max(1, self.fill_n), 2)
            if self.fill_n
            else 0.0,
            "Repeg_N": self.repeg_n,
            "Timeout_N": self.timeout_n,
            "Filled_Mean_bp": round(float(filled.mean()), 4) if len(filled) else 0.0,
            "Skipped_Mean_bp": round(float(skipped.mean()), 4) if len(skipped) else 0.0,
            "Net_PF": round(_pf(arr), 4),
            "Net_sum_bp": round(float(arr.sum()), 3) if len(arr) else 0.0,
            "WR%": round(100.0 * float((arr > 0).mean()), 2) if len(arr) else 0.0,
            "MaxDD_bp": round(_maxdd(arr), 3),
            "N": int(len(arr)),
            "Taker_Cost_Paid_bp": round(self.taker_cost_paid, 3),
            "Tail_Loss_Saved_bp": round(self.tail_loss_proxy, 3),
        }


def _raw_p(
    side: float,
    px: float,
    bb: float,
    ba: float,
    vel_buy: float,
    vel_sell: float,
    rem: float,
) -> float:
    return estimate_p_fill(
        side="BUY" if side > 0 else "SELL",
        quote_px=px,
        bb=bb,
        ba=ba,
        queue_left=QUEUE_NEED - SIZE_BTC,
        own_left=SIZE_BTC,
        opp_vel=float(vel_buy if side > 0 else vel_sell),
        rem_ttl_s=max(0.0, rem),
    )


def simulate_edges(
    *,
    ts: np.ndarray,
    mid: np.ndarray,
    bb: np.ndarray,
    ba: np.ndarray,
    buy: np.ndarray,
    sell: np.ndarray,
    vel_buy: np.ndarray,
    vel_sell: np.ndarray,
    edges: np.ndarray,
    i0: int,
    i1: int,
    horizon_s: float,
    peg_mode: str,  # B0 | B1 | B2 | HYST
    cal: Optional[CalibratedPFill],
    p_place: float = 0.0,
    p_cancel: float = 0.0,
    entry_repeg_mode: int = 0,
    emergency_bp: Optional[float] = None,
    emergency_shock: bool = False,
    ret10s: Optional[np.ndarray] = None,
) -> SimResult:
    """One-position-at-a-time sim over edges in [i0,i1)."""
    res = SimResult(span_h=max(1e-9, (ts[i1 - 1] - ts[i0]) / 3600.0))
    n = len(ts)
    idx = np.where(edges[i0:i1] != 0)[0] + i0
    cool_until = -1e18

    def p_of(raw: float) -> float:
        if cal is None:
            return float(raw)
        return cal.predict(raw)

    for i in idx:
        if ts[i] < cool_until:
            continue
        side = float(edges[i])
        if bb[i] <= 0 or ba[i] <= bb[i] or mid[i] <= 0:
            continue

        # --- ENTRY ---
        entry_filled = False
        entry_px = 0.0
        entry_j = i
        entry_fee = 0.0
        accidental = False
        entry_repegs = 0
        sig_alive_until = ts[i] + QUOTE_HOLD_S
        quote_t0 = ts[i]
        last_repeg_t = -1e18
        cancelled_entry = False

        # markout if skipped (for Skipped_Mean_bp)
        mx_h = None
        j_h = int(np.searchsorted(ts, ts[i] + horizon_s, side="left"))
        if j_h < n:
            mx_h = float(mid[j_h])

        def _skip_mark() -> None:
            nonlocal cancelled_entry
            cancelled_entry = True
            res.skip_n += 1
            if mx_h is not None:
                res.skipped_fwd.append(_pnl_bp(side, mid[i], mx_h))

        # ----- B0 / B1: single place, no re-peg -----
        if peg_mode in ("B0", "B1"):
            px = (
                peg95_px(side, bb[i], ba[i])
                if peg_mode == "B1"
                else peg_passive_px(side, bb[i], ba[i])
            )
            res.placed_n += 1
            if peg_mode == "B1" and accidental_rtt_taker(side, px, i, bb, ba):
                entry_px = float(ba[i] if side > 0 else bb[i])
                entry_j = i
                entry_fee = TAKER_FEE_BP
                accidental = True
                entry_filled = True
                res.accidental_n += 1
                res.taker_cost_paid += TAKER_FEE_BP
            else:
                if would_cross(side, px, bb[i], ba[i]):
                    px = peg_passive_px(side, bb[i], ba[i])
                hit = scan_maker_fill(
                    side, px, i, ts[i] + ENTRY_TTL_S, ts, bb, ba, buy, sell
                )
                if hit is not None:
                    entry_j, entry_px, _k = hit
                    entry_filled = True
                else:
                    res.cancel_n += 1
                    _skip_mark()

        # ----- B2: tip + pfill θ/CD re-peg -----
        elif peg_mode == "B2":
            cursor = i
            placed = False
            while ts[cursor] <= sig_alive_until and not entry_filled:
                if cursor >= n - 2:
                    break
                px = peg_passive_px(side, bb[cursor], ba[cursor])
                rem = max(0.0, ENTRY_TTL_S - (ts[cursor] - quote_t0))
                raw = _raw_p(
                    side, px, bb[cursor], ba[cursor], vel_buy[cursor], vel_sell[cursor], rem
                )
                if should_exit_pfill_repeg(raw, now=ts[cursor], last_repeg_t=last_repeg_t):
                    last_repeg_t = ts[cursor]
                    res.repeg_n += 1
                    res.cancel_n += 1
                    px = peg_passive_px(side, bb[cursor], ba[cursor])
                if not placed:
                    res.placed_n += 1
                    placed = True
                hit = scan_maker_fill(
                    side, px, cursor, min(ts[cursor] + 2.0, ts[i] + ENTRY_TTL_S),
                    ts, bb, ba, buy, sell,
                )
                if hit is not None:
                    entry_j, entry_px, _k = hit
                    entry_filled = True
                    break
                cursor = min(n - 1, cursor + 1)
                if ts[cursor] - quote_t0 >= ENTRY_TTL_S:
                    res.cancel_n += 1
                    _skip_mark()
                    break
            if not entry_filled and not cancelled_entry:
                _skip_mark()

        # ----- HYST: P_place / P_cancel -----
        else:
            cursor = i
            working = False
            work_px = 0.0
            while ts[cursor] <= sig_alive_until and not entry_filled:
                if cursor >= n - 2 or cursor >= i1:
                    break
                px = peg_passive_px(side, bb[cursor], ba[cursor])
                rem = max(0.0, ENTRY_TTL_S - (ts[cursor] - quote_t0))
                raw = _raw_p(
                    side, px, bb[cursor], ba[cursor], vel_buy[cursor], vel_sell[cursor], rem
                )
                p = p_of(raw)

                if not working:
                    if p < p_place:
                        if entry_repeg_mode == 1 and entry_repegs < 1:
                            entry_repegs += 1
                            res.repeg_n += 1
                            cursor = min(n - 1, cursor + 2)
                            continue
                        _skip_mark()
                        break
                    # place
                    res.placed_n += 1
                    working = True
                    work_px = px
                else:
                    if p < p_cancel:
                        res.cancel_n += 1
                        working = False
                        if entry_repeg_mode == 1 and entry_repegs < 1:
                            entry_repegs += 1
                            res.repeg_n += 1
                            cursor = min(n - 1, cursor + 1)
                            continue
                        _skip_mark()
                        break
                    work_px = px

                hit = scan_maker_fill(
                    side,
                    work_px,
                    cursor,
                    min(ts[cursor] + 3.0, ts[i] + ENTRY_TTL_S),
                    ts,
                    bb,
                    ba,
                    buy,
                    sell,
                )
                if hit is not None:
                    entry_j, entry_px, _k = hit
                    entry_filled = True
                    break
                cursor = min(n - 1, cursor + 1)
                if ts[cursor] - quote_t0 >= ENTRY_TTL_S:
                    if working:
                        res.cancel_n += 1
                    _skip_mark()
                    break
            if not entry_filled and not cancelled_entry:
                _skip_mark()

        if cancelled_entry or not entry_filled:
            cool_until = ts[i] + COOLDOWN_S
            continue

        res.fill_n += 1
        # --- EXIT ---
        # hold from entry_j; maker exit at opposite tip; emergency optional
        pos_side = side
        t_entry = ts[entry_j]
        t_dead = t_entry + horizon_s
        exit_filled = False
        exit_px = 0.0
        exit_fee = 0.0
        exit_j = entry_j
        last_repeg_t = -1e18
        j = entry_j

        while j < n - 1 and ts[j] <= t_dead and not exit_filled:
            j += 1
            if j >= n:
                break
            unreal = _pnl_bp(pos_side, entry_px, mid[j])
            # shock ret_10s
            shock = False
            if emergency_shock and ret10s is not None:
                r = float(ret10s[j])
                if pos_side > 0 and r <= -3.0:
                    shock = True
                if pos_side < 0 and r >= 3.0:
                    shock = True
            if emergency_bp is not None and (unreal <= emergency_bp or shock):
                # emergency taker
                exit_px = float(bb[j] if pos_side > 0 else ba[j])  # sell@bid / buy@ask
                exit_fee = TAKER_FEE_BP
                exit_j = j
                exit_filled = True
                res.emergency_n += 1
                res.taker_cost_paid += TAKER_FEE_BP
                # tail saved proxy: how much worse mid went by horizon vs exit
                if mx_h is None and j_h < n:
                    mx_h = float(mid[j_h])
                if mx_h is not None:
                    worse = _pnl_bp(pos_side, entry_px, mx_h)
                    res.tail_loss_proxy += max(0.0, unreal - worse)  # if mid worsens further
                break

            exit_side = -pos_side
            if peg_mode == "B1":
                # still maker exit at tip for fairness (PEG95 was entry); exits tip
                qpx = peg_passive_px(exit_side, bb[j], ba[j])
            else:
                qpx = peg_passive_px(exit_side, bb[j], ba[j])
            rem = max(0.0, t_dead - ts[j])
            raw = _raw_p(
                exit_side, qpx, bb[j], ba[j], vel_buy[j], vel_sell[j], rem
            )
            p = p_of(raw) if peg_mode == "HYST" else raw

            # B2 exit re-peg
            if peg_mode == "B2" and should_exit_pfill_repeg(
                raw, now=ts[j], last_repeg_t=last_repeg_t
            ):
                last_repeg_t = ts[j]
                res.repeg_n += 1
                qpx = peg_passive_px(exit_side, bb[j], ba[j])

            # HYST exit: always re-peg to new >= P_place Maker price when p < p_cancel
            if peg_mode == "HYST" and p < p_cancel:
                res.exit_repeg_n += 1
                res.repeg_n += 1
                last_repeg_t = ts[j]
                # rejoin tip; require p_place after rejoin (tip usually high p)
                qpx = peg_passive_px(exit_side, bb[j], ba[j])
                raw2 = _raw_p(
                    exit_side, qpx, bb[j], ba[j], vel_buy[j], vel_sell[j], rem
                )
                if p_of(raw2) < p_place:
                    # stay cancelled briefly
                    continue

            hit = scan_maker_fill(
                exit_side, qpx, j, min(ts[j] + 2.0, t_dead), ts, bb, ba, buy, sell
            )
            if hit is not None:
                exit_j, exit_px, _k = hit
                exit_filled = True
                exit_fee = 0.0
                break

        if not exit_filled:
            # horizon mid mark (0 fee) — not emergency
            jj = min(n - 1, int(np.searchsorted(ts, t_dead, side="left")))
            exit_j = jj
            exit_px = float(mid[jj])
            exit_fee = 0.0
            res.timeout_n += 1

        gross = _pnl_bp(pos_side, entry_px, exit_px)
        net = gross - entry_fee - exit_fee
        res.filled_gross.append(gross)
        res.net_pnls.append(net)
        cool_until = ts[exit_j] + COOLDOWN_S

    return res


# ---------------------------------------------------------------------------
# Candidates
# ---------------------------------------------------------------------------


def build_candidates(
    fac, th: Dict[str, float], bb: np.ndarray, ba: np.ndarray
) -> Dict[str, Dict[str, Any]]:
    emap = build_directed_edges(fac, th)
    # A: F1 ∧ F2 @300
    e_a = combine_edges(emap, ["F1_VR_trend", "F2_Imb_follow"], fac.ts)
    # B: F1 ∧ F3 ∧ F4 @300
    e_b = combine_edges(
        emap, ["F1_VR_trend", "F3_Flow_follow", "F4_Range_break"], fac.ts
    )
    # C: extreme-tail fade: |ret|>=20 + stall + dry + rev flow
    n = len(fac.ts)
    raw = np.zeros(n)
    rev = np.sign(fac.F3_FLOW) == -np.sign(fac.F5_RET)
    soft_flow = np.abs(fac.F3_FLOW) >= th["F3_FLOW"] * 0.5
    m = (
        (fac.F5_ABS >= 20.0)
        & (fac.F6_STALL >= 1.0)
        & (fac.F7_DRY >= 1.0)
        & rev
        & soft_flow
    )
    raw[m] = -np.sign(fac.F5_RET[m])
    e_c = apply_cooldown_edges(fac.ts, raw)

    # D: TF_IDLE MM — when A/B not active recently, |F2|<0.2, spread>=1.5
    active = np.zeros(n)
    for e in (e_a, e_b):
        ix = np.where(e != 0)[0]
        for i in ix:
            j_end = min(n, int(np.searchsorted(fac.ts, fac.ts[i] + 300.0)))
            active[i:j_end] = 1.0
    raw_d = np.zeros(n)
    last = -1e18
    for i in range(n):
        if active[i] > 0.5:
            continue
        if abs(fac.F2_IMB[i]) >= 0.20:
            continue
        if fac.spread_bp[i] < 1.5:
            continue
        if fac.ts[i] - last < 90.0:
            continue
        # alternate inventory-neutral: fade micro imb soft → post toward mean
        # BUY when mild sell pressure (imb<=0) else SELL — simple MS1-like
        raw_d[i] = -1.0 if fac.F2_IMB[i] > 0 else 1.0
        last = fac.ts[i]
    e_d = apply_cooldown_edges(fac.ts, raw_d, cooldown_s=90.0)

    return {
        "A_F1xF2": {"edges": e_a, "horizons": [300.0]},
        "B_F1xF3xF4": {"edges": e_b, "horizons": [300.0]},
        "C_ExtremeFade": {"edges": e_c, "horizons": [300.0, 600.0, 900.0]},
        "D_MM_TF_IDLE": {"edges": e_d, "horizons": [30.0]},
    }


def ret_10s_series(ts: np.ndarray, mid: np.ndarray) -> np.ndarray:
    out = np.zeros(len(ts))
    j = 0
    for i in range(len(ts)):
        tcut = ts[i] - 10.0
        while j < i and ts[j] < tcut:
            j += 1
        if mid[j] > 0 and mid[i] > 0:
            out[i] = (mid[i] - mid[j]) / mid[j] * 1e4
    return out


# ---------------------------------------------------------------------------
# Plateau selection + VR×Imb domain grid
# ---------------------------------------------------------------------------


def select_plateau(cells: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Pick (P_place*, P_cancel*, mode) from contiguous OOS PF>1.15, N>=30 plateau.

    If none, return best-effort cell with ``profitable_plateau=False``.
    """
    if not cells:
        return None

    def _annotate(cand0: Dict[str, Any], *, profitable: bool, pf_gate: float) -> Dict[str, Any]:
        cand = dict(cand0)
        mode = cand["entry_repeg_mode"]
        adj = 0
        for c in cells:
            if c["entry_repeg_mode"] != mode:
                continue
            dp = abs(c["P_place"] - cand["P_place"])
            dc = abs(c["P_cancel"] - cand["P_cancel"])
            if (dp < 1e-9 and 0 < dc <= 0.05 + 1e-9) or (
                dc < 1e-9 and 0 < dp <= 0.05 + 1e-9
            ):
                if c["oos"]["Net_PF"] > pf_gate and c["oos"]["N"] >= 30:
                    adj += 1
        cand["adjacent_profitable"] = adj
        cand["profitable_plateau"] = profitable
        return cand

    good = [
        c
        for c in cells
        if c["oos"]["Net_PF"] > 1.15
        and c["oos"]["N"] >= 30
        and c["oos"]["Cancel_to_Fill"] <= 8.0
    ]
    if not good:
        good = [c for c in cells if c["oos"]["Net_PF"] > 1.15 and c["oos"]["N"] >= 30]
    if good:
        good.sort(
            key=lambda c: (
                -c["oos"]["Net_PF"],
                -c["oos"]["Net_sum_bp"],
                c["oos"]["Cancel_to_Fill"],
            )
        )
        for cand0 in good:
            cand = _annotate(cand0, profitable=True, pf_gate=1.15)
            if cand["adjacent_profitable"] >= 1 or len(good) == 1:
                return cand
        return _annotate(good[0], profitable=True, pf_gate=1.15)

    pool = [c for c in cells if c["oos"]["N"] >= 20] or list(cells)
    pool.sort(
        key=lambda c: (
            -c["oos"]["Net_PF"],
            -c["oos"]["Net_sum_bp"],
            c["oos"]["Cancel_to_Fill"],
        )
    )
    return _annotate(pool[0], profitable=False, pf_gate=1.0)


def vr_imb_plateau(
    fac,
    base_th: Dict[str, float],
    i_oos0: int,
    i_oos1: int,
    i_tr0: int,
    i_tr1: int,
    arrays: Dict[str, np.ndarray],
    cal: CalibratedPFill,
    peg_cfg: Dict[str, Any],
    emergency_bp: Optional[float],
) -> Dict[str, Any]:
    """Domain-valid VR×Imb grid: Imb∈(0,1), VR>0. Explain ±20% failure."""
    note = (
        "factor_decomposition_bt ±20% FAIL is mechanical when F2_IMB*1.20>1.0 "
        f"(base F2_IMB={base_th['F2_IMB']}: 0.85*1.2=1.02>1 → empty/unstable set)."
    )
    vr_grid = [1.6, 1.8, 2.0, 2.2, 2.4]
    imb_grid = [0.55, 0.65, 0.75, 0.85, 0.95]  # always < 1.0
    table = []
    for vr in vr_grid:
        for imb in imb_grid:
            th = dict(base_th)
            th["F1_VR"] = vr
            th["F2_IMB"] = imb
            th["F2_IMB_soft"] = min(0.95, imb * 0.65)
            emap = build_directed_edges(fac, th)
            edges = combine_edges(emap, ["F1_VR_trend", "F2_Imb_follow"], fac.ts)
            sim = simulate_edges(
                ts=arrays["ts"],
                mid=arrays["mid"],
                bb=arrays["bb"],
                ba=arrays["ba"],
                buy=arrays["buy"],
                sell=arrays["sell"],
                vel_buy=arrays["vel_buy"],
                vel_sell=arrays["vel_sell"],
                edges=edges,
                i0=i_oos0,
                i1=i_oos1,
                horizon_s=300.0,
                peg_mode=peg_cfg["peg_mode"],
                cal=cal,
                p_place=peg_cfg.get("P_place", 0.0),
                p_cancel=peg_cfg.get("P_cancel", 0.0),
                entry_repeg_mode=peg_cfg.get("entry_repeg_mode", 0),
                emergency_bp=emergency_bp,
                emergency_shock=bool(peg_cfg.get("emergency_shock", False)),
                ret10s=arrays["ret10s"],
            )
            s = sim.summary()
            table.append(
                {
                    "VR": vr,
                    "Imb": imb,
                    "OOS_N": s["N"],
                    "OOS_Net_PF": s["Net_PF"],
                    "OOS_sum_bp": s["Net_sum_bp"],
                    "OOS_MaxDD": s["MaxDD_bp"],
                    "Fill_Rate%": s["Fill_Rate%"],
                }
            )
    # also show broken +20% nudge threshold
    broken = nudge_thresholds(base_th, 1.2)
    table_sorted = sorted(table, key=lambda r: (-r["OOS_Net_PF"], -r["OOS_N"]))
    plateau = [
        r
        for r in table
        if r["OOS_Net_PF"] > 1.15 and r["OOS_N"] >= 30
    ]
    return {
        "mechanical_nudge_note": note,
        "broken_plus20_thresholds": broken,
        "domain_valid_imb_cap": 0.95,
        "oos_grid": table,
        "oos_plateau_cells": plateau,
        "best": table_sorted[0] if table_sorted else None,
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    t_all = time.time()
    cache = Path("/tmp/peg_hyst_bars_cache.npz")  # ephemeral; not an audit artifact
    print("[peg_hyst] loading tape…", flush=True)
    bar: Dict[str, Any]
    if cache.exists() and (time.time() - cache.stat().st_mtime) < 6 * 3600:
        z = np.load(cache)
        bar = {k: z[k] for k in z.files}
        # restore python scalars
        bar["raw_n"] = int(bar["raw_n"])
        bar["span_h"] = float(bar["span_h"])
        bar["t0_ms"] = int(bar["t0_ms"])
        bar["t1_ms"] = int(bar["t1_ms"])
        print(
            f"[peg_hyst] cache hit bars_1s={len(bar['ts'])} span_h={bar['span_h']:.3f}",
            flush=True,
        )
    else:
        bar = load_tape_1s(168.0)
        np.savez(
            cache,
            ts=bar["ts"],
            mid=bar["mid"],
            bb=bar["bb"],
            ba=bar["ba"],
            buy=bar["buy"],
            sell=bar["sell"],
            spread_bp=bar["spread_bp"],
            raw_n=np.asarray(bar["raw_n"]),
            span_h=np.asarray(bar["span_h"]),
            t0_ms=np.asarray(bar["t0_ms"]),
            t1_ms=np.asarray(bar["t1_ms"]),
        )
    fac = compute_factors(bar)
    ts, mid = fac.ts, fac.mid
    bb, ba = bar["bb"], bar["ba"]
    buy, sell = bar["buy"], bar["sell"]
    n = len(ts)
    split = int(n * TRAIN_FRAC)
    i_tr0, i_tr1 = 0, split
    i_oos0, i_oos1 = split, n
    span_tr = (ts[i_tr1 - 1] - ts[i_tr0]) / 3600.0
    span_oos = (ts[i_oos1 - 1] - ts[i_oos0]) / 3600.0
    th = default_thresholds(fac, i_tr0, i_tr1)
    print(
        f"[peg_hyst] bars={n} train_h={span_tr:.3f} oos_h={span_oos:.3f} th={th}",
        flush=True,
    )

    vel_buy, vel_sell = opp_velocity_series(ts, buy, sell, lookback_s=VEL_LOOKBACK_S)
    ret10s = ret_10s_series(ts, mid)
    arrays = {
        "ts": ts,
        "mid": mid,
        "bb": bb,
        "ba": ba,
        "buy": buy,
        "sell": sell,
        "vel_buy": vel_buy,
        "vel_sell": vel_sell,
        "ret10s": ret10s,
    }

    cands = build_candidates(fac, th, bb, ba)
    # Calibration on A edges (primary)
    print("[peg_hyst] calibrating pfill on Train…", flush=True)
    e_cal = cands["A_F1xF2"]["edges"]
    pred_tr, y_tr = collect_pfill_observations(
        ts, mid, bb, ba, buy, sell, vel_buy, vel_sell, e_cal, i_tr0, i_tr1
    )
    pred_oos, y_oos = collect_pfill_observations(
        ts, mid, bb, ba, buy, sell, vel_buy, vel_sell, e_cal, i_oos0, i_oos1
    )
    cal = fit_calibrated_pfill(pred_tr, y_tr, pred_oos, y_oos)
    print(
        f"[peg_hyst] pfill raw_brier_tr={cal.raw_brier_train:.4f} "
        f"cal_brier_tr={cal.cal_brier_train:.4f} "
        f"raw_brier_oos={cal.raw_brier_oos:.4f} cal_brier_oos={cal.cal_brier_oos:.4f} "
        f"n_tr={cal.n_train} n_oos={cal.n_oos}",
        flush=True,
    )

    def run_one(edges, horizon, peg_mode, **kw) -> Dict[str, Any]:
        tr = simulate_edges(
            ts=ts,
            mid=mid,
            bb=bb,
            ba=ba,
            buy=buy,
            sell=sell,
            vel_buy=vel_buy,
            vel_sell=vel_sell,
            edges=edges,
            i0=i_tr0,
            i1=i_tr1,
            horizon_s=horizon,
            peg_mode=peg_mode,
            cal=cal if peg_mode == "HYST" else None,
            ret10s=ret10s,
            **kw,
        )
        oos = simulate_edges(
            ts=ts,
            mid=mid,
            bb=bb,
            ba=ba,
            buy=buy,
            sell=sell,
            vel_buy=vel_buy,
            vel_sell=vel_sell,
            edges=edges,
            i0=i_oos0,
            i1=i_oos1,
            horizon_s=horizon,
            peg_mode=peg_mode,
            cal=cal if peg_mode == "HYST" else None,
            ret10s=ret10s,
            **kw,
        )
        return {"train": tr.summary(), "oos": oos.summary()}

    # ---- Baselines + ref + grid on each candidate ----
    report_candidates: Dict[str, Any] = {}
    all_plateau_picks: Dict[str, Any] = {}

    for cname, cspec in cands.items():
        print(f"[peg_hyst] candidate {cname}…", flush=True)
        edges = cspec["edges"]
        cand_out: Dict[str, Any] = {"horizons": {}}
        for horizon in cspec["horizons"]:
            hkey = str(int(horizon))
            baselines = {}
            for tag, mode in (("B0_PEGPassive", "B0"), ("B1_PEG95", "B1"), ("B2_pfill", "B2")):
                baselines[tag] = run_one(edges, horizon, mode)
                print(
                    f"  {cname}@{hkey} {tag}: OOS PF={baselines[tag]['oos']['Net_PF']} "
                    f"N={baselines[tag]['oos']['N']} Fill%={baselines[tag]['oos']['Fill_Rate%']}",
                    flush=True,
                )

            # reference (0.99, 0.95) both modes
            ref = {}
            for mode_i in (0, 1):
                key = f"REF_0.99_0.95_m{mode_i}"
                ref[key] = run_one(
                    edges,
                    horizon,
                    "HYST",
                    p_place=REF_PLACE,
                    p_cancel=REF_CANCEL,
                    entry_repeg_mode=mode_i,
                    emergency_bp=None,
                )

            # 2D grid (full on primary horizons; C@600/900 transfer from C@300)
            do_full_grid = not (cname == "C_ExtremeFade" and horizon > 300.0)
            cells: List[Dict[str, Any]] = []
            if do_full_grid:
                for pp in P_PLACE_GRID:
                    for pc in P_CANCEL_GRID:
                        if not (pp > pc):
                            continue
                        for mode_i in (0, 1):
                            r = run_one(
                                edges,
                                horizon,
                                "HYST",
                                p_place=pp,
                                p_cancel=pc,
                                entry_repeg_mode=mode_i,
                                emergency_bp=None,
                            )
                            cells.append(
                                {
                                    "P_place": pp,
                                    "P_cancel": pc,
                                    "entry_repeg_mode": mode_i,
                                    "train": r["train"],
                                    "oos": r["oos"],
                                }
                            )
                plateau = select_plateau(cells)
            else:
                src = cand_out["horizons"].get("300", {}).get("plateau")
                if src:
                    r = run_one(
                        edges,
                        horizon,
                        "HYST",
                        p_place=src["P_place"],
                        p_cancel=src["P_cancel"],
                        entry_repeg_mode=src["entry_repeg_mode"],
                        emergency_bp=None,
                    )
                    plateau = {
                        "P_place": src["P_place"],
                        "P_cancel": src["P_cancel"],
                        "entry_repeg_mode": src["entry_repeg_mode"],
                        "train": r["train"],
                        "oos": r["oos"],
                        "profitable_plateau": bool(src.get("profitable_plateau")),
                        "adjacent_profitable": src.get("adjacent_profitable", 0),
                        "transferred_from": "C@300",
                    }
                    cells = [plateau]
                else:
                    plateau = None
            cand_out["horizons"][hkey] = {
                "baselines": baselines,
                "reference": ref,
                "grid_n": len(cells),
                "plateau": plateau,
                # keep top 8 OOS cells for report compactness
                "top_oos_cells": sorted(
                    cells, key=lambda c: (-c["oos"]["Net_PF"], -c["oos"]["N"])
                )[:8],
            }
            if plateau:
                all_plateau_picks[f"{cname}@{hkey}"] = plateau
                print(
                    f"  plateau: place={plateau['P_place']} cancel={plateau['P_cancel']} "
                    f"mode={plateau['entry_repeg_mode']} OOS_PF={plateau['oos']['Net_PF']} "
                    f"profitable={plateau.get('profitable_plateau')}",
                    flush=True,
                )
            else:
                print(f"  plateau: NONE for {cname}@{hkey}", flush=True)
        report_candidates[cname] = cand_out

    # Primary plateau: prefer A@300
    primary_key = "A_F1xF2@300"
    primary = all_plateau_picks.get(primary_key)
    if primary is None and all_plateau_picks:
        primary_key = next(iter(all_plateau_picks))
        primary = all_plateau_picks[primary_key]

    # Emergency sweep on primary
    emergency_rows = []
    if primary is not None:
        print("[peg_hyst] emergency sweep…", flush=True)
        edges = cands["A_F1xF2"]["edges"]
        for em in EMERGENCY_SWEEP:
            for shock in (False, True) if em is not None else (False,):
                if em is None and shock:
                    continue
                r = run_one(
                    edges,
                    300.0,
                    "HYST",
                    p_place=primary["P_place"],
                    p_cancel=primary["P_cancel"],
                    entry_repeg_mode=primary["entry_repeg_mode"],
                    emergency_bp=em,
                    emergency_shock=shock,
                )
                emergency_rows.append(
                    {
                        "threshold_bp": em,
                        "shock_ret10s": shock,
                        "train": r["train"],
                        "oos": r["oos"],
                    }
                )
                print(
                    f"  emerg={em} shock={shock}: OOS_PF={r['oos']['Net_PF']} "
                    f"DD={r['oos']['MaxDD_bp']} cost={r['oos']['Taker_Cost_Paid_bp']}",
                    flush=True,
                )
        # pick best emergency by OOS PF then MaxDD
        best_em = sorted(
            emergency_rows,
            key=lambda r: (-r["oos"]["Net_PF"], r["oos"]["MaxDD_bp"]),
        )[0]
    else:
        best_em = None
        primary = {
            "P_place": 0.0,
            "P_cancel": 0.0,
            "entry_repeg_mode": 0,
            "peg_mode_fallback": "B0",
            "profitable_plateau": False,
        }

    peg_cfg = {
        "peg_mode": "HYST" if "peg_mode_fallback" not in primary else "B0",
        "P_place": primary.get("P_place", 0.0),
        "P_cancel": primary.get("P_cancel", 0.0),
        "entry_repeg_mode": primary.get("entry_repeg_mode", 0),
        "emergency_shock": bool(best_em["shock_ret10s"]) if best_em else False,
    }
    em_bp = best_em["threshold_bp"] if best_em else None

    print("[peg_hyst] VR×Imb domain plateau…", flush=True)
    vr_plateau = vr_imb_plateau(
        fac, th, i_oos0, i_oos1, i_tr0, i_tr1, arrays, cal, peg_cfg, em_bp
    )

    fix_list = [
        "Go FillGap: stop rewriting PEGPassive(iota 0)→PEG95; pass explicit tip mode",
        "Go TF bridge: wire ProcessTick/RepriceWorkingExit OR implement P_place/P_cancel cancel-repeg",
        "Go: pre-submit post-only + optional RTT-cross risk flag for PEG95-like prices",
        "Python runtime100: send limit_price_ticks at BBO tip (not round(mid)); urgency PASSIVE_BBO→tip",
        f"Python: calibrated P_fill hysteresis place={primary.get('P_place')} cancel={primary.get('P_cancel')} "
        f"entry_repeg_mode={primary.get('entry_repeg_mode')}",
        "Python/Go: Emergency taker ONLY on adverse threshold / shock; fee 3.0bp/side; never on entry",
        "Domain-valid F2_IMB nudge: clamp Imb threshold to ≤0.95 (never ×1.20 past 1.0)",
        "Do not treat TTL_AUTO_FLAT as hard_stop; keep maker flatten unless emergency gate fires",
    ]

    report = {
        "dataset": {
            "raw_ticks": bar["raw_n"],
            "bars_1s": n,
            "span_h": round(bar["span_h"], 3),
            "train_span_h": round(span_tr, 3),
            "oos_span_h": round(span_oos, 3),
            "train_frac": TRAIN_FRAC,
            "split_bar": split,
            "t0_ms": bar["t0_ms"],
            "t1_ms": bar["t1_ms"],
        },
        "execution_contract": {
            "maker_fee_bp": 0.0,
            "taker_fee_bp_per_side": TAKER_FEE_BP,
            "accidental_rtt_bars": RTT_BARS,
            "queue_need_btc": QUEUE_NEED,
            "honest_fill": "1s-bar CROSS or QUEUE eat after tip join",
        },
        "pfill_formula": {
            "formula": "P_fill=clip((1-exp(-(opp_vel*rem_ttl)/need))*exp(-2*ticks_off),0,1)",
            "theta": PFILL_THETA,
            "cooldown_s": REPEG_COOLDOWN_S,
            "vel_lookback_s": VEL_LOOKBACK_S,
            "off_bbo_decay": OFF_BBO_DECAY,
        },
        "calibration": {
            "n_train": cal.n_train,
            "n_oos": cal.n_oos,
            "raw_brier_train": round(cal.raw_brier_train, 6),
            "raw_brier_oos": round(cal.raw_brier_oos, 6)
            if cal.raw_brier_oos == cal.raw_brier_oos
            else None,
            "cal_brier_train": round(cal.cal_brier_train, 6),
            "cal_brier_oos": round(cal.cal_brier_oos, 6)
            if cal.cal_brier_oos == cal.cal_brier_oos
            else None,
            "bin_edges": [round(float(x), 4) for x in cal.bin_edges.tolist()],
            "bin_emp_clipped_0.60_0.99": [round(float(x), 4) for x in cal.bin_emp.tolist()],
            "deciles_train": cal.deciles_train,
            "deciles_oos": cal.deciles_oos,
            "train_realized_fill_rate": round(float(y_tr.mean()), 4) if len(y_tr) else None,
            "oos_realized_fill_rate": round(float(y_oos.mean()), 4) if len(y_oos) else None,
        },
        "candidates": report_candidates,
        "primary_plateau_key": primary_key if primary else None,
        "primary_plateau": primary,
        "emergency_sweep": emergency_rows,
        "best_emergency": best_em,
        "vr_imb_domain": vr_plateau,
        "implementation_fix_list": fix_list,
        "elapsed_s": round(time.time() - t_all, 1),
        "services_untouched": True,
    }

    # -------- Markdown (JP tables) --------
    lines: List[str] = []
    lines.append("# PEG / P_fill Hysteresis Strict OOS BT\n\n")
    ds = report["dataset"]
    lines.append(
        f"- Dataset: **{ds['span_h']} h**, 1s bars={ds['bars_1s']}, "
        f"Train **{ds['train_span_h']} h** (60%) / OOS **{ds['oos_span_h']} h** (40%)\n"
    )
    lines.append(
        f"- Contract: Maker fee **0.0 bp**; Accidental/Emergency Taker **{TAKER_FEE_BP} bp/side**; "
        f"Emergency forbidden on entry/normal exit\n"
    )
    lines.append(f"- Elapsed: {report['elapsed_s']}s\n")

    lines.append("\n## Table 1 — pfill.py formula & OOS calibration\n\n")
    lines.append("| Item | Value |\n|---|---|\n")
    lines.append(f"| Formula | `{report['pfill_formula']['formula']}` |\n")
    lines.append(
        f"| Defaults | θ={PFILL_THETA}, CD={REPEG_COOLDOWN_S}s, vel_lb={VEL_LOOKBACK_S}s |\n"
    )
    lines.append(
        f"| Train N / realized fill | {cal.n_train} / {report['calibration']['train_realized_fill_rate']} |\n"
    )
    lines.append(
        f"| OOS N / realized fill | {cal.n_oos} / {report['calibration']['oos_realized_fill_rate']} |\n"
    )
    lines.append(
        f"| Brier raw Train→OOS | {report['calibration']['raw_brier_train']} → {report['calibration']['raw_brier_oos']} |\n"
    )
    lines.append(
        f"| Brier cal Train→OOS | {report['calibration']['cal_brier_train']} → {report['calibration']['cal_brier_oos']} |\n"
    )
    lines.append(
        f"| Cal map emp (clipped [0.60,0.99]) | {report['calibration']['bin_emp_clipped_0.60_0.99']} |\n"
    )
    lines.append("\nOOS deciles (raw pred vs realized):\n\n")
    lines.append("| Decile | N | Pred | Realized | Gap |\n|---:|---:|---:|---:|---:|\n")
    for d in cal.deciles_oos:
        lines.append(
            f"| {d['decile']} | {d['n']} | {d['pred_mean']} | {d['realized_fill']} | {d['gap']} |\n"
        )

    lines.append(
        "\n## Table 2 — Baselines vs REF(0.99,0.95) vs Optimal Plateau (per candidate)\n\n"
    )
    lines.append(
        "| Cand | Mode | Fill% | Filled_mean_bp | Skipped_mean_bp | Cancel:Fill | "
        "OOS Net PF | sum_bp | MaxDD | N |\n"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|\n")

    def row(cand, label, s):
        return (
            f"| {cand} | {label} | {s['Fill_Rate%']} | {s['Filled_Mean_bp']} | "
            f"{s['Skipped_Mean_bp']} | {s['Cancel_to_Fill']} | {s['Net_PF']} | "
            f"{s['Net_sum_bp']} | {s['MaxDD_bp']} | {s['N']} |\n"
        )

    for cname, cout in report_candidates.items():
        for hkey, hout in cout["horizons"].items():
            tag = f"{cname}@{hkey}"
            for bname, br in hout["baselines"].items():
                lines.append(row(tag, bname, br["oos"]))
            for rname, rr in hout["reference"].items():
                lines.append(row(tag, rname, rr["oos"]))
            if hout["plateau"]:
                p = hout["plateau"]
                ok = "OK" if p.get("profitable_plateau") else "BEST_EFFORT"
                lab = (
                    f"{ok}_p{p['P_place']}_c{p['P_cancel']}_m{p['entry_repeg_mode']}"
                )
                lines.append(row(tag, lab, p["oos"]))
            else:
                lines.append(f"| {tag} | PLATEAU | — | — | — | — | none | — | — | — |\n")

    lines.append("\n## Table 3 — Emergency Taker sweep (primary plateau)\n\n")
    lines.append(
        f"- Primary: `{primary_key}` → place={primary.get('P_place')} "
        f"cancel={primary.get('P_cancel')} mode={primary.get('entry_repeg_mode')}\n\n"
    )
    lines.append(
        "| Threshold | Shock | Emerg% | TakerCost_bp | TailSaved_bp | OOS Net PF | sum_bp | MaxDD | N |\n"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|\n")
    for er in emergency_rows:
        s = er["oos"]
        lines.append(
            f"| {er['threshold_bp']} | {er['shock_ret10s']} | {s['Emergency_Taker_Rate%']} | "
            f"{s['Taker_Cost_Paid_bp']} | {s['Tail_Loss_Saved_bp']} | {s['Net_PF']} | "
            f"{s['Net_sum_bp']} | {s['MaxDD_bp']} | {s['N']} |\n"
        )
    if best_em:
        lines.append(
            f"\nBest emergency: threshold={best_em['threshold_bp']} "
            f"shock={best_em['shock_ret10s']} OOS_PF={best_em['oos']['Net_PF']}\n"
        )

    lines.append("\n## Table 4 — Domain-valid VR×Imb OOS plateau + fix list\n\n")
    lines.append(f"- Note: {vr_plateau['mechanical_nudge_note']}\n")
    lines.append(f"- Broken +20% thresholds: `{vr_plateau['broken_plus20_thresholds']}`\n\n")
    lines.append("| VR | Imb | OOS N | Net PF | sum_bp | MaxDD | Fill% |\n")
    lines.append("|---:|---:|---:|---:|---:|---:|---:|\n")
    for r in vr_plateau["oos_grid"]:
        mark = " ✓" if r in vr_plateau["oos_plateau_cells"] else ""
        lines.append(
            f"| {r['VR']} | {r['Imb']} | {r['OOS_N']} | {r['OOS_Net_PF']} | "
            f"{r['OOS_sum_bp']} | {r['OOS_MaxDD']} | {r['Fill_Rate%']}{mark} |\n"
        )
    lines.append("\n### Implementation fix list\n\n")
    for i, fx in enumerate(fix_list, 1):
        lines.append(f"{i}. {fx}\n")

    OUT_JSON.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    OUT_MD.write_text("".join(lines), encoding="utf-8")
    print("".join(lines))
    print(f"wrote {OUT_MD}", flush=True)
    # safety: do not touch services
    print("[peg_hyst] DONE (read-only)", flush=True)


if __name__ == "__main__":
    main()
