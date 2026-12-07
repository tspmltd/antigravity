#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline improvement validation: (A) re-peg/queue, (B) ModelD reach, (C) TF_OH hold.

Governance:
  WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY=OFF AUTO_APPLY_LIVE=False
  ledger_append=False; does NOT modify distilled_entry_ev_lut / PEG_v3/v4
  Does NOT touch feeder / RT100 / Alpha SHADOW PIDs

Critical methodology (post defect review 2026-12-07):
  1. Exits NEVER mark at raw mid. Soft → maker tip + queue wait; urgency → taker+fee.
  2. Single-position occupancy (no overlapping books); cooldown starts at exit/cancel.
  3. Candidates selected on Train only; OOS evaluates baseline + selected (no OOS cherry-pick).
  4. WF folds pass end_exclusive; path/exit search cannot peek past fold end.
  5. Edge generator is an abs(micro_dev) PROXY — not live Decide(); NaNs are preserved/skipped.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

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
EXIT_MAKER_WAIT_S = 5.0
MAKER_FEE_BP = 0.0
TAKER_FEE_BP = 3.0  # per-side, align peg_hysteresis_bt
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

# Explicit: edge builder is NOT Alpha/RT100 Decide()
EDGE_PROXY_NOTE = (
    "edges = abs(micro_dev) threshold proxy (+ replenish gate for modeld); "
    "NOT live ModelD/TF_OH Decide(); results are relative policy A/B only"
)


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


def maker_exit_px(side: float, bb: float, ba: float) -> float:
    """Close long SELL@ask; close short BUY@bid."""
    return float(ba) if side > 0 else float(bb)


def taker_exit_px(side: float, bb: float, ba: float) -> float:
    """Close long SELL@bid; close short BUY@ask."""
    return float(bb) if side > 0 else float(ba)


def _finite_book(fl: Dict[str, np.ndarray], j: int) -> bool:
    return bool(
        np.isfinite(fl["bb"][j])
        and np.isfinite(fl["ba"][j])
        and np.isfinite(fl["mid"][j])
        and fl["bb"][j] > 0
        and fl["ba"][j] > fl["bb"][j]
        and fl["mid"][j] > 0
    )


@dataclass
class Agg:
    placed: int = 0
    fills: int = 0
    nets: List[float] = field(default_factory=list)
    filled: List[float] = field(default_factory=list)
    holds: List[float] = field(default_factory=list)
    repegs: int = 0
    pulls: int = 0
    exit_maker_n: int = 0
    exit_taker_n: int = 0
    censored_n: int = 0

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
            "exit_maker_n": self.exit_maker_n,
            "exit_taker_n": self.exit_taker_n,
            "censored_n": self.censored_n,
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
    # Preserve NaN — do NOT nan_to_num(..., nan=0.0)
    out = {c: np.asarray(v, dtype=np.float64) for c, v in data.items()}
    order = np.argsort(out["t_sec"])
    for c in out:
        out[c] = out[c][order]
    return out


def build_edges(fl: Dict[str, np.ndarray], mode: str = "fade") -> np.ndarray:
    """PROXY edges only (abs micro_dev thresholds). Not live Decide()."""
    n = len(fl["t_sec"])
    edges = np.zeros(n, dtype=np.float64)
    last = -1e18
    for i in range(n):
        t = float(fl["t_sec"][i])
        if t - last < EDGE_STRIDE_S:
            continue
        if not _finite_book(fl, i):
            continue
        micro = float(fl["micro_dev"][i])
        if not np.isfinite(micro):
            continue
        if mode == "fade":
            if abs(micro) < 0.35:
                continue
            side = -1.0 if micro > 0 else 1.0
        elif mode == "modeld":
            if abs(micro) < 0.5:
                continue
            repl = float(fl["book_replenish_ratio"][i])
            if not np.isfinite(repl) or repl < 0.15:
                continue
            side = -1.0 if micro > 0 else 1.0
        elif mode == "tfoh":
            if abs(micro) < 0.8:
                continue
            side = -1.0 if micro > 0 else 1.0
        else:
            continue
        edges[i] = side
        last = t
    return edges


def _scan_maker_fill(
    fl: Dict[str, np.ndarray],
    side: float,
    px: float,
    j0: int,
    j_end: int,
) -> Optional[int]:
    """Queue-aware maker fill scan on [j0, j_end). Returns fill index or None."""
    ts = fl["t_sec"]
    q_left = QUEUE_NEED - SIZE_BTC
    j_end = max(j0, j_end)
    for j in range(j0, j_end):
        if not _finite_book(fl, j):
            continue
        hit_raw = float(fl["queue_depletion_rate_bid"][j] if side > 0 else fl["queue_depletion_rate_ask"][j])
        hit = max(0.0, hit_raw) if np.isfinite(hit_raw) else 0.0
        dt = max(1e-6, float(ts[j] - ts[j - 1])) if j > 0 else 1.0
        eat = hit * dt
        if side > 0:
            if float(fl["ba"][j]) <= px + 1e-9:
                return j
            if float(fl["bb"][j]) <= px + 1e-9:
                if q_left > 0:
                    take = min(q_left, eat)
                    q_left -= take
                    eat -= take
                if eat > 0 and q_left <= 1e-12:
                    return j
        else:
            if float(fl["bb"][j]) >= px - 1e-9:
                return j
            if float(fl["ba"][j]) >= px - 1e-9:
                if q_left > 0:
                    take = min(q_left, eat)
                    q_left -= take
                    eat -= take
                if eat > 0 and q_left <= 1e-12:
                    return j
    return None


def realize_exit(
    fl: Dict[str, np.ndarray],
    side: float,
    j_signal: int,
    *,
    urgent: bool,
    end_exclusive: int,
    maker_wait_s: float = EXIT_MAKER_WAIT_S,
) -> Tuple[int, float, float, str]:
    """Return (exit_j, exit_px, fee_bp, exit_kind). Never uses raw mid as fill px."""
    ts = fl["t_sec"]
    n = len(ts)
    end_exclusive = min(end_exclusive, n)
    if j_signal >= end_exclusive or not _finite_book(fl, j_signal):
        # censored / invalid — force last available book inside window if any
        j = min(max(j_signal, 0), end_exclusive - 1) if end_exclusive > 0 else 0
        if not _finite_book(fl, j):
            return j, float("nan"), TAKER_FEE_BP, "INVALID"
        return j, taker_exit_px(side, float(fl["bb"][j]), float(fl["ba"][j])), TAKER_FEE_BP, "TAKER_FALLBACK"

    if urgent:
        bb, ba = float(fl["bb"][j_signal]), float(fl["ba"][j_signal])
        return j_signal, taker_exit_px(side, bb, ba), TAKER_FEE_BP, "TAKER"

    # Soft: post maker exit at tip, wait up to maker_wait_s within fold
    bb0, ba0 = float(fl["bb"][j_signal]), float(fl["ba"][j_signal])
    px = maker_exit_px(side, bb0, ba0)
    exit_side = -side  # resting exit order side
    t_dead = float(ts[j_signal]) + maker_wait_s
    j_end = min(end_exclusive, int(np.searchsorted(ts, t_dead, side="right")))
    fill_j = _scan_maker_fill(fl, exit_side, px, j_signal + 1, j_end)
    if fill_j is not None:
        # fill at resting px (may re-peg tip each bar — conservative: use signal tip px)
        return fill_j, px, MAKER_FEE_BP, "MAKER"
    # escalate taker at wait end (or signal bar if no room)
    j_t = min(max(j_end - 1, j_signal), end_exclusive - 1)
    if not _finite_book(fl, j_t):
        j_t = j_signal
    bb, ba = float(fl["bb"][j_t]), float(fl["ba"][j_t])
    return j_t, taker_exit_px(side, bb, ba), TAKER_FEE_BP, "TAKER_ESCALATE"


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
    end_exclusive: Optional[int] = None,
) -> Agg:
    """Maker tip quote with bounded tip-chase. Single occupancy. Costed exits."""
    agg = Agg()
    ts = fl["t_sec"]
    n = len(ts)
    hard_end = n if end_exclusive is None else min(int(end_exclusive), n)
    busy_until = -1e18
    idx = np.where(edges[i0:i1] != 0)[0] + i0
    for i in idx:
        if i >= hard_end:
            break
        if float(ts[i]) < busy_until:
            continue
        if not _finite_book(fl, i):
            continue
        side = float(edges[i])
        bb0, ba0 = float(fl["bb"][i]), float(fl["ba"][i])
        px = quote_px(side, bb0, ba0, ticks_off)
        posted = float(ts[i])
        q_left = QUEUE_NEED - SIZE_BTC
        repegs = 0
        t_end = posted + quote_hold_s
        j_end = min(hard_end, int(np.searchsorted(ts, t_end, side="right")))
        filled = False
        fill_j = None
        fill_px = px
        agg.placed += 1
        pulled = False
        for j in range(i + 1, j_end):
            if not _finite_book(fl, j):
                continue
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
                    pass
                else:
                    agg.pulls += 1
                    pulled = True
                    break
            hit_raw = float(fl["queue_depletion_rate_bid"][j] if side > 0 else fl["queue_depletion_rate_ask"][j])
            hit = max(0.0, hit_raw) if np.isfinite(hit_raw) else 0.0
            dt = max(1e-6, float(ts[j] - ts[j - 1]))
            eat = hit * dt
            if side > 0:
                if float(fl["ba"][j]) <= px + 1e-9:
                    filled, fill_j, fill_px = True, j, px
                    break
                if float(fl["bb"][j]) <= px + 1e-9:
                    if q_left > 0:
                        take = min(q_left, eat)
                        q_left -= take
                        eat -= take
                    if eat > 0 and q_left <= 1e-12:
                        filled, fill_j, fill_px = True, j, px
                        break
            else:
                if float(fl["bb"][j]) >= px - 1e-9:
                    filled, fill_j, fill_px = True, j, px
                    break
                if float(fl["ba"][j]) >= px - 1e-9:
                    if q_left > 0:
                        take = min(q_left, eat)
                        q_left -= take
                        eat -= take
                    if eat > 0 and q_left <= 1e-12:
                        filled, fill_j, fill_px = True, j, px
                        break
        if filled and fill_j is not None:
            t_mark = float(ts[fill_j]) + mark_horizon_s
            j_mark = int(np.searchsorted(ts, t_mark, side="left"))
            if j_mark >= hard_end:
                # fold censor: force flat at hard_end-1 with taker (no peek)
                agg.censored_n += 1
                j_mark = hard_end - 1
                urgent = True
            else:
                urgent = False
            exit_j, exit_px, fee, kind = realize_exit(
                fl, side, j_mark, urgent=urgent, end_exclusive=hard_end
            )
            if not np.isfinite(exit_px) or fill_px <= 0:
                busy_until = float(ts[fill_j]) + COOLDOWN_S
                continue
            bp = _pnl_bp(side, float(fill_px), float(exit_px)) - float(fee)
            agg.fills += 1
            agg.filled.append(bp)
            agg.nets.append(bp)
            agg.holds.append(float(ts[exit_j]) - float(ts[i]))
            if kind.startswith("MAKER"):
                agg.exit_maker_n += 1
            else:
                agg.exit_taker_n += 1
            busy_until = float(ts[exit_j]) + COOLDOWN_S
        else:
            agg.nets.append(0.0)
            # occupy until quote ends / pull
            end_t = float(ts[min(j_end - 1, hard_end - 1)]) if j_end > i else float(ts[i])
            busy_until = end_t + COOLDOWN_S
            if pulled:
                busy_until = float(ts[i]) + COOLDOWN_S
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
    end_exclusive: Optional[int] = None,
) -> Agg:
    """Eligibility gate on opp queue-depletion; single occupancy via nested quote engine."""
    agg = Agg()
    ts = fl["t_sec"]
    n = len(ts)
    hard_end = n if end_exclusive is None else min(int(end_exclusive), n)
    busy_until = -1e18
    idx = np.where(edges[i0:i1] != 0)[0] + i0
    for i in idx:
        if i >= hard_end:
            break
        if float(ts[i]) < busy_until:
            continue
        if not _finite_book(fl, i):
            continue
        side = float(edges[i])
        opp_raw = float(fl["queue_depletion_rate_bid"][i] if side > 0 else fl["queue_depletion_rate_ask"][i])
        opp = opp_raw if np.isfinite(opp_raw) else 0.0
        if opp < min_opp_vel:
            continue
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
            end_exclusive=hard_end,
        )
        agg.placed += sub.placed
        agg.fills += sub.fills
        agg.nets.extend(sub.nets)
        agg.filled.extend(sub.filled)
        agg.holds.extend(sub.holds)
        agg.repegs += sub.repegs
        agg.pulls += sub.pulls
        agg.exit_maker_n += sub.exit_maker_n
        agg.exit_taker_n += sub.exit_taker_n
        agg.censored_n += sub.censored_n
        if sub.holds:
            busy_until = float(ts[i]) + float(sub.holds[-1]) + COOLDOWN_S
        elif sub.placed:
            busy_until = float(ts[i]) + quote_hold_s + COOLDOWN_S
        else:
            busy_until = float(ts[i]) + COOLDOWN_S
    return agg


# ---------------------------------------------------------------------------
# (C) TF_OH hold / reversal exit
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
    end_exclusive: Optional[int] = None,
) -> Agg:
    """Fill at tip then path exit with costed maker/taker realization. Single occupancy."""
    agg = Agg()
    ts = fl["t_sec"]
    mid = fl["mid"]
    n = len(ts)
    hard_end = n if end_exclusive is None else min(int(end_exclusive), n)
    busy_until = -1e18
    idx = np.where(edges[i0:i1] != 0)[0] + i0
    for i in idx:
        if i >= hard_end:
            break
        if float(ts[i]) < busy_until:
            continue
        if not _finite_book(fl, i):
            continue
        side = float(edges[i])
        px = quote_px(side, float(fl["bb"][i]), float(fl["ba"][i]), entry_ticks_off)
        j_q_end = min(hard_end, int(np.searchsorted(ts, float(ts[i]) + quote_hold_s, side="right")))
        agg.placed += 1  # count attempt even if unfilled (fill_rate correctness)
        fill_j = _scan_maker_fill(fl, side, px, i + 1, j_q_end)
        if fill_j is None:
            agg.nets.append(0.0)
            busy_until = float(ts[min(j_q_end - 1, hard_end - 1)]) + COOLDOWN_S if j_q_end > i else float(ts[i]) + COOLDOWN_S
            continue

        entry_px = float(px)
        t_fill = float(ts[fill_j])
        j_hard = int(np.searchsorted(ts, t_fill + baseline_horizon_s, side="left"))
        j_hard = min(j_hard, hard_end - 1)
        exit_signal_j = j_hard
        reason = "MAX_HOLD_HORIZON"
        peak_fav = 0.0
        soft_deadline = None
        censored = False
        for j in range(fill_j + 1, min(j_hard + 1, hard_end)):
            now = float(ts[j])
            hold = now - t_fill
            if not np.isfinite(mid[j]) or entry_px <= 0:
                continue
            u = _pnl_bp(side, entry_px, float(mid[j]))  # decision mark only — not realized
            peak_fav = max(peak_fav, u)
            if u <= -90:
                exit_signal_j = j
                reason = "FLATTEN_HARD"
                break
            if u >= 15:
                exit_signal_j = j
                reason = "TP"
                break
            md = float(fl["micro_dev"][j])
            if soft_deadline is None and hold >= 15 and np.isfinite(md) and md * side > 0.05:
                soft_deadline = now + 60.0
            if soft_deadline is not None and now >= soft_deadline:
                exit_signal_j = j
                reason = "SOFT_60S_AFTER_EXIT_FLOW"
                break
            if hold_cap_s < baseline_horizon_s and hold >= hold_cap_s:
                exit_signal_j = j
                reason = "HOLD_CAP"
                break
            if hold >= min_hold_before_rev_s and peak_fav >= 3.0 and (peak_fav - u) >= reverse_bp:
                exit_signal_j = j
                reason = "REVERSAL_GIVEBACK"
                break
        else:
            # loop exhausted at hard_end without natural exit beyond — censor if horizon past fold
            if j_hard >= hard_end - 1 and (t_fill + baseline_horizon_s) > float(ts[hard_end - 1]) + 1e-9:
                censored = True
                reason = "FOLD_CENSOR"
                exit_signal_j = hard_end - 1

        urgent = reason in ("FLATTEN_HARD", "SOFT_60S_AFTER_EXIT_FLOW", "FOLD_CENSOR")
        exit_j, exit_px, fee, kind = realize_exit(
            fl, side, exit_signal_j, urgent=urgent, end_exclusive=hard_end
        )
        if not np.isfinite(exit_px):
            busy_until = t_fill + COOLDOWN_S
            continue
        bp = _pnl_bp(side, entry_px, float(exit_px)) - float(fee)
        hold_s = float(ts[exit_j]) - t_fill
        agg.fills += 1
        agg.filled.append(bp)
        agg.nets.append(bp)
        agg.holds.append(hold_s)
        if kind.startswith("MAKER"):
            agg.exit_maker_n += 1
        else:
            agg.exit_taker_n += 1
        if censored:
            agg.censored_n += 1
        busy_until = float(ts[exit_j]) + COOLDOWN_S
    return agg


def wf_nets(
    fl: Dict[str, np.ndarray],
    edges: np.ndarray,
    split: int,
    n: int,
    runner: Callable[[int, int], Agg],
) -> Tuple[str, List[float]]:
    """OOS walk-forward; each fold runner must honor end_exclusive=f1 (no peek)."""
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
    return {
        "g_N_ge_30": n >= 30,
        "g_net_ge_base": float(cand["Net_bp"]) >= float(base["Net_bp"]),
        "g_bp_fill_ge_base": (
            cand.get("bp_per_fill") is not None
            and base.get("bp_per_fill") is not None
            and cand["bp_per_fill"] >= base["bp_per_fill"]
        ),
        "g_fill_rate_not_collapse": (
            float(cand["fill_rate"]) >= 0.5 * float(base["fill_rate"]) if base["fill_rate"] > 0 else True
        ),
        "g_WF_ge_3_of_5": False,
    }


def _select_on_train(
    rows: List[Dict[str, Any]],
    base_prefix: str,
    *,
    require_maxdd: bool = False,
) -> Optional[str]:
    """Pick at most one candidate on Train metrics. Never uses OOS."""
    base = next(r for r in rows if r["policy"].startswith(base_prefix))
    best_name = None
    best_net = -1e18
    for r in rows:
        if r["policy"].startswith(base_prefix):
            continue
        g = gate_vs_base(r, base)
        if require_maxdd:
            g["g_maxdd_not_worse"] = float(r["MaxDD_bp"]) >= float(base["MaxDD_bp"]) - 1e-9
            ok = g["g_N_ge_30"] and g["g_net_ge_base"] and g["g_maxdd_not_worse"]
        else:
            ok = g["g_N_ge_30"] and g["g_fill_rate_not_collapse"] and (
                g["g_net_ge_base"] or g["g_bp_fill_ge_base"]
            )
        r["train_gates"] = g
        r["train_pass"] = ok
        if ok and float(r["Net_bp"]) > best_net:
            best_net = float(r["Net_bp"])
            best_name = r["policy"]
    return best_name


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
        "methodology_fixes": {
            "exit_not_mid": True,
            "maker_wait_s": EXIT_MAKER_WAIT_S,
            "taker_fee_bp": TAKER_FEE_BP,
            "single_position_occupancy": True,
            "train_select_oos_eval": True,
            "wf_end_exclusive": True,
            "nan_preserved": True,
            "edge_proxy_note": EDGE_PROXY_NOTE,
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
            "n_edges_fade_train": int(np.sum(edges_fade[:split] != 0)),
            "n_edges_fade_oos": int(np.sum(edges_fade[split:] != 0)),
            "n_edges_modeld_train": int(np.sum(edges_md[:split] != 0)),
            "n_edges_modeld_oos": int(np.sum(edges_md[split:] != 0)),
            "n_edges_tfoh_train": int(np.sum(edges_oh[:split] != 0)),
            "n_edges_tfoh_oos": int(np.sum(edges_oh[split:] != 0)),
        },
        "A_repeg": {"train": [], "oos": []},
        "B_modeld": {"train": [], "oos": []},
        "C_tfoh": {"train": [], "oos": []},
        "selection": {},
    }

    def _run_family(
        key: str,
        edges: np.ndarray,
        cfgs: List[Tuple[str, Dict[str, Any]]],
        make_runner: Callable[[Dict[str, Any]], Callable[[int, int], Agg]],
        base_prefix: str,
        *,
        require_maxdd: bool,
    ) -> None:
        train_rows: List[Dict[str, Any]] = []
        for name, kw in cfgs:
            runner = make_runner(kw)
            tr = runner(0, split).summary()
            tr["policy"] = name
            train_rows.append(tr)
        selected = _select_on_train(train_rows, base_prefix, require_maxdd=require_maxdd)
        report[key]["train"] = train_rows
        report["selection"][key] = selected

        # OOS: baseline + selected only (no multi-candidate OOS cherry-pick)
        oos_names = [c[0] for c in cfgs if c[0].startswith(base_prefix)]
        if selected and selected not in oos_names:
            oos_names.append(selected)
        oos_rows: List[Dict[str, Any]] = []
        for name, kw in cfgs:
            if name not in oos_names:
                continue

            def runner(f0: int, f1: int, kw=kw) -> Agg:
                return make_runner(kw)(f0, f1)

            oos = runner(split, n).summary()
            wf, fold_nets = wf_nets(fl, edges, split, n, runner)
            oos["policy"] = name
            oos["WF"] = wf
            oos["WF_fold_net_bp"] = [round(x, 3) for x in fold_nets]
            oos["selected_on_train"] = name == selected
            oos_rows.append(oos)

        base = next(r for r in oos_rows if r["policy"].startswith(base_prefix))
        for r in oos_rows:
            g = gate_vs_base(r, base)
            g["g_WF_ge_3_of_5"] = int(r["WF"].split("/")[0]) >= 3 if "/" in r["WF"] else False
            if require_maxdd:
                g["g_maxdd_not_worse"] = float(r["MaxDD_bp"]) >= float(base["MaxDD_bp"]) - 1e-9
            r["gates"] = g
            if r["policy"].startswith(base_prefix):
                r["verdict"] = "REF_BASELINE"
                r["gate_pass_all"] = None
            elif not r.get("selected_on_train"):
                r["verdict"] = "NOT_SELECTED_TRAIN"
                r["gate_pass_all"] = False
            else:
                if require_maxdd:
                    ok = (
                        g["g_N_ge_30"]
                        and g["g_net_ge_base"]
                        and g["g_WF_ge_3_of_5"]
                        and g["g_maxdd_not_worse"]
                    )
                else:
                    ok = (
                        g["g_N_ge_30"]
                        and g["g_fill_rate_not_collapse"]
                        and (g["g_net_ge_base"] or g["g_bp_fill_ge_base"])
                        and g["g_WF_ge_3_of_5"]
                    )
                r["gate_pass_all"] = ok
                r["verdict"] = (
                    "PASS_RESEARCH"
                    if ok
                    else ("NEED_MORE_DATA" if not g["g_N_ge_30"] else "FAIL_RESEARCH")
                )
        if selected is None:
            oos_rows.append(
                {
                    "policy": "_NO_TRAIN_PASS",
                    "verdict": "FAIL_NO_TRAIN_CANDIDATE",
                    "gate_pass_all": False,
                    "fill_rate": None,
                    "N": 0,
                    "bp_per_fill": None,
                    "bp_per_RT": None,
                    "Net_bp": 0.0,
                    "PF": None,
                    "MaxDD_bp": 0.0,
                    "mean_hold_s": None,
                    "WF": "0/0",
                }
            )
        report[key]["oos"] = oos_rows

    a_cfgs = [
        ("A0_baseline_chase_inf", dict(min_rest_s=2.5, max_repeg=99, freeze_after_max=True, ticks_off=0)),
        ("A1_max_repeg1_freeze", dict(min_rest_s=2.5, max_repeg=1, freeze_after_max=True, ticks_off=0)),
        ("A2_no_chase_freeze", dict(min_rest_s=2.5, max_repeg=0, freeze_after_max=True, ticks_off=0)),
        ("A3_minrest5_maxrepeg2", dict(min_rest_s=5.0, max_repeg=2, freeze_after_max=True, ticks_off=0)),
        ("A4_max_repeg1_then_pull", dict(min_rest_s=2.5, max_repeg=1, freeze_after_max=False, ticks_off=0)),
    ]

    def make_a(kw: Dict[str, Any]) -> Callable[[int, int], Agg]:
        def runner(f0: int, f1: int, kw=kw) -> Agg:
            return simulate_quote_policy(
                fl,
                edges_fade,
                f0,
                f1,
                quote_hold_s=60.0,
                mark_horizon_s=60.0,
                end_exclusive=f1,
                **kw,
            )

        return runner

    _run_family("A_repeg", edges_fade, a_cfgs, make_a, "A0", require_maxdd=False)

    b_cfgs = [
        ("B0_skew1_baseline", dict(ticks_off=1, min_opp_vel=0.0, max_repeg=1)),
        ("B1_tip0_no_skew", dict(ticks_off=0, min_opp_vel=0.0, max_repeg=1)),
        ("B2_tip0_oppvel_gate", dict(ticks_off=0, min_opp_vel=0.002, max_repeg=1)),
        ("B3_skew1_oppvel_gate", dict(ticks_off=1, min_opp_vel=0.002, max_repeg=1)),
        ("B4_tip0_no_chase_oppvel", dict(ticks_off=0, min_opp_vel=0.002, max_repeg=0)),
    ]

    def make_b(kw: Dict[str, Any]) -> Callable[[int, int], Agg]:
        def runner(f0: int, f1: int, kw=kw) -> Agg:
            return simulate_modeld_placement(
                fl,
                edges_md,
                f0,
                f1,
                quote_hold_s=60.0,
                min_rest_s=2.5,
                mark_horizon_s=60.0,
                end_exclusive=f1,
                **kw,
            )

        return runner

    _run_family("B_modeld", edges_md, b_cfgs, make_b, "B0", require_maxdd=False)

    c_cfgs = [
        ("C0_baseline_h900", dict(hold_cap_s=900.0, reverse_bp=99.0, min_hold_before_rev_s=9999.0)),
        ("C1_holdcap_90s", dict(hold_cap_s=90.0, reverse_bp=99.0, min_hold_before_rev_s=9999.0)),
        ("C2_holdcap_180s", dict(hold_cap_s=180.0, reverse_bp=99.0, min_hold_before_rev_s=9999.0)),
        ("C3_reversal_8bp", dict(hold_cap_s=900.0, reverse_bp=8.0, min_hold_before_rev_s=30.0)),
        ("C4_hold90_rev8", dict(hold_cap_s=90.0, reverse_bp=8.0, min_hold_before_rev_s=20.0)),
    ]

    def make_c(kw: Dict[str, Any]) -> Callable[[int, int], Agg]:
        def runner(f0: int, f1: int, kw=kw) -> Agg:
            return simulate_tfoh_exits(
                fl,
                edges_oh,
                f0,
                f1,
                entry_ticks_off=0,
                quote_hold_s=60.0,
                baseline_horizon_s=900.0,
                end_exclusive=f1,
                **kw,
            )

        return runner

    _run_family("C_tfoh", edges_oh, c_cfgs, make_c, "C0", require_maxdd=True)

    def _oos_pass(block: Dict[str, Any]) -> List[str]:
        return [r["policy"] for r in block["oos"] if r.get("gate_pass_all")]

    report["summary"] = {
        "A_pass": _oos_pass(report["A_repeg"]),
        "B_pass": _oos_pass(report["B_modeld"]),
        "C_pass": _oos_pass(report["C_tfoh"]),
        "selection": report["selection"],
        "overall": (
            "PASS_ANY"
            if any(
                r.get("gate_pass_all")
                for block in (report["A_repeg"], report["B_modeld"], report["C_tfoh"])
                for r in block["oos"]
            )
            else "FAIL_NO_CANDIDATE_PASS"
        ),
        "edge_proxy_note": EDGE_PROXY_NOTE,
    }
    report["elapsed_s"] = round(time.time() - t0, 3)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stem = "imp_val_repeg_modeld_tfoh"
    jp = OUT_DIR / f"{stem}.json"
    mp = OUT_DIR / f"{stem}.md"
    jp.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")

    lines = [
        "# Improvement Validation — Re-peg / ModelD / TF_OH (bp) [methodology fixed]\n",
        f"- ts_jst: `{report['ts_jst']}`\n",
        "- governance: WIRE=NO LIVE=OFF AUTO_APPLY=OFF ledger_append=False peg_v3/v4 not promoted\n",
        f"- rows={report['data']['rows']} span_h={report['data']['span_h']} elapsed_s={report['elapsed_s']}\n",
        f"- methodology: exit≠mid; single occupancy; train-select/oos-eval; wf end_exclusive; NaN preserved\n",
        f"- edge_proxy: {EDGE_PROXY_NOTE}\n",
        f"- selection: `{json.dumps(report['selection'])}`\n",
    ]
    for title, key in (
        ("A Re-peg / Queue (OOS)", "A_repeg"),
        ("B ModelD Reach (OOS)", "B_modeld"),
        ("C TF_OH Hold / Reversal (OOS)", "C_tfoh"),
    ):
        lines += [
            f"\n## {title}\n\n",
            "| policy | fill_rate | N | bp/fill | Net_bp | PF | MaxDD_bp | WF | verdict |\n",
            "|---|---:|---:|---:|---:|---:|---:|---|---|\n",
        ]
        for r in report[key]["oos"]:
            lines.append(
                f"| {r['policy']} | {r.get('fill_rate')} | {r.get('N')} | "
                f"{r.get('bp_per_fill') or r.get('bp_per_RT')} | {r.get('Net_bp')} | "
                f"{r.get('PF')} | {r.get('MaxDD_bp')} | {r.get('WF')} | {r.get('verdict')} |\n"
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
        for r in report[block]["oos"]:
            print(
                "ROW",
                block,
                r["policy"],
                "fr",
                r.get("fill_rate"),
                "N",
                r.get("N"),
                "bp",
                r.get("bp_per_fill") or r.get("bp_per_RT"),
                "net",
                r.get("Net_bp"),
                "PF",
                r.get("PF"),
                "dd",
                r.get("MaxDD_bp"),
                "WF",
                r.get("WF"),
                r.get("verdict"),
            )
    print("ELAPSED_S", report["elapsed_s"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
