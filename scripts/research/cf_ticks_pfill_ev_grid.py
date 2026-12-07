#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline CF grid: ticks_off × calibrated P_fill × EV/ADVERSE (bp metrics).

Governance (hard):
  WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False AUTO_APPLY=OFF
  Does NOT append experiment_ledger.jsonl
  Does NOT modify distilled_entry_ev_lut.json / PEG_v3 directive
  Does NOT touch feeder / RT100 / Alpha SHADOW / LIVE units

Data: feature_lake (primary). executions.jsonl / liveparity_tape noted for coverage gaps.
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

from scripts.research.tape_feature_lab.pfill import (  # noqa: E402
    estimate_p_fill,
)

JST = timezone(timedelta(hours=9))
FEATURE_LAKE = ROOT / "data" / "feature_lake"
OUT_DIR = ROOT / "data" / "research" / "signal_interaction"
EXEC_PATH = ROOT / "data" / "market_feeder" / "executions.jsonl"
LIVEPARITY = ROOT / "data" / "mm_research" / "liveparity_tape"
LUT_PATH = ROOT / "data" / "config" / "distilled_entry_ev_lut.json"

QUEUE_NEED = 0.011
SIZE_BTC = 0.001
TICK_JPY = 1.0
QUOTE_HOLD_S = 60.0
HORIZON_S = 60.0
MIN_REST_S = 2.5
PFILL_THETA = 0.50
REPEG_CD_S = 2.5
COOLDOWN_S = 30.0
EDGE_STRIDE_S = 5.0
ADVERSE_SPIKE = 0.55
EV_EPS = 0.0
N_WF = 5
LEAK_PREFIXES = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")

# Causal feature columns used as X (no leak prefixes)
X_COLS = [
    "micro_dev",
    "spread_bp",
    "l1_ratio",
    "cancel_spike_no_taker",
    "book_replenish_ratio",
    "liquidity_evaporate_tail",
    "queue_depletion_rate_bid",
    "queue_depletion_rate_ask",
    "cancel_velocity_qty_3s",
    "micro_dev_delta_rate",
]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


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
    peak = np.maximum.accumulate(eq)
    return float((eq - peak).min())


def _pnl_bp(side: float, entry_mid: float, exit_mid: float) -> float:
    if entry_mid <= 0 or exit_mid <= 0:
        return 0.0
    ret = (exit_mid - entry_mid) / entry_mid * 1e4
    return float(side * ret)


@dataclass
class CalMap:
    bin_edges: np.ndarray
    bin_emp: np.ndarray
    emp_min: float
    emp_max: float
    raw_brier_train: float
    raw_brier_oos: float
    cal_brier_train: float
    cal_brier_oos: float
    n_train: int
    n_oos: int
    train_fill_rate: float
    oos_fill_rate: float

    def predict(self, raw: float) -> float:
        r = float(np.clip(raw, 0.0, 1.0))
        idx = int(np.searchsorted(self.bin_edges, r, side="right") - 1)
        idx = int(np.clip(idx, 0, len(self.bin_emp) - 1))
        emp = float(self.bin_emp[idx])
        span = max(1e-9, self.emp_max - self.emp_min)
        z = (emp - self.emp_min) / span
        # Cap band so raw ~1.0 saturation cannot score as certainty
        return float(0.60 + 0.39 * float(np.clip(z, 0.0, 1.0)))


def _brier(pred: np.ndarray, y: np.ndarray) -> float:
    if len(pred) == 0:
        return float("nan")
    return float(np.mean((pred - y) ** 2))


def fit_cal(pred_tr: np.ndarray, y_tr: np.ndarray, pred_oos: np.ndarray, y_oos: np.ndarray, n_bins: int = 10) -> CalMap:
    if len(pred_tr) < 20:
        edges = np.linspace(0, 1, n_bins + 1)
        emp = np.full(n_bins, 0.55)
        return CalMap(edges, emp, 0.55, 0.55, 1.0, 1.0, 1.0, 1.0, len(pred_tr), len(pred_oos), float(y_tr.mean()) if len(y_tr) else 0.0, float(y_oos.mean()) if len(y_oos) else 0.0)
    qs = np.quantile(pred_tr, np.linspace(0, 1, n_bins + 1))
    qs[0], qs[-1] = 0.0, 1.0
    for k in range(1, len(qs)):
        if qs[k] <= qs[k - 1]:
            qs[k] = qs[k - 1] + 1e-6
    emp = np.zeros(n_bins)
    for k in range(n_bins):
        m = (pred_tr >= qs[k]) & (pred_tr < qs[k + 1] if k < n_bins - 1 else pred_tr <= qs[k + 1])
        emp[k] = float(y_tr[m].mean()) if np.any(m) else float(y_tr.mean())
    for k in range(1, n_bins):
        if emp[k] < emp[k - 1]:
            emp[k] = emp[k - 1]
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
    return CalMap(
        bin_edges=qs,
        bin_emp=emp,
        emp_min=float(emp.min()),
        emp_max=float(emp.max()),
        raw_brier_train=_brier(pred_tr, y_tr),
        raw_brier_oos=_brier(pred_oos, y_oos) if len(pred_oos) else float("nan"),
        cal_brier_train=_brier(cal_tr, y_tr),
        cal_brier_oos=_brier(cal_oos, y_oos) if len(pred_oos) else float("nan"),
        n_train=int(len(pred_tr)),
        n_oos=int(len(pred_oos)),
        train_fill_rate=float(y_tr.mean()) if len(y_tr) else 0.0,
        oos_fill_rate=float(y_oos.mean()) if len(y_oos) else 0.0,
    )


def load_feature_lake() -> Dict[str, np.ndarray]:
    files = sorted(FEATURE_LAKE.rglob("*.parquet"))
    if not files:
        raise FileNotFoundError(f"no parquet under {FEATURE_LAKE}")
    # Union schema — older hours may omit label/fwd columns; we never use those as X.
    need = {
        "t_sec",
        "wall_ms",
        "mid",
        "bb",
        "ba",
        "spread_bp",
        "micro_dev",
        "l1_ratio",
        "cancel_spike_no_taker",
        "book_replenish_ratio",
        "liquidity_evaporate_tail",
        "queue_depletion_rate_bid",
        "queue_depletion_rate_ask",
        "cancel_velocity_qty_3s",
        "micro_dev_delta_rate",
    }
    data: Dict[str, List[Any]] = {c: [] for c in sorted(need)}
    for f in files:
        t = pq.read_table(f)
        d = t.to_pydict()
        n_rows = len(next(iter(d.values())))
        for c in need:
            if c in d:
                data[c].extend(d[c])
            else:
                data[c].extend([float("nan")] * n_rows)
    out: Dict[str, np.ndarray] = {}
    for c, v in data.items():
        if c in ("timestamp",) or c.endswith("_ms"):
            out[c] = np.asarray(v, dtype=np.float64)
        else:
            out[c] = np.asarray(v, dtype=np.float64)
    # sort by time
    order = np.argsort(out["t_sec"])
    for k in list(out.keys()):
        out[k] = np.nan_to_num(out[k][order], nan=0.0, posinf=0.0, neginf=0.0)
    return out


def coverage_notes(fl: Dict[str, np.ndarray]) -> Dict[str, Any]:
    t0 = float(fl["t_sec"][0])
    t1 = float(fl["t_sec"][-1])
    # Windows FILETIME-ish? In lake samples t_sec looked like 1796526001 — treat as epoch-like wall.
    # Convert via wall_ms if present: wall_ms appears to be Windows ticks or custom; use JST from mid span only via relative hours.
    span_h = (t1 - t0) / 3600.0
    exec_note = {"path": str(EXEC_PATH), "exists": EXEC_PATH.exists()}
    if EXEC_PATH.exists():
        # lightweight: first/last wall_ms only
        first = last = None
        n_lines = 0
        with EXEC_PATH.open() as fh:
            for line in fh:
                n_lines += 1
                ev = json.loads(line)
                if first is None:
                    first = ev.get("wall_ms")
                last = ev.get("wall_ms")
        exec_note.update({"n_batches": n_lines, "wall_ms_first": first, "wall_ms_last": last, "overlap_with_feature_lake": "PARTIAL — executions window ~2026-12-06 21:11Z–2026-12-07 01:21Z vs lake 2026-12-04..07; not used as primary fill engine"})
    lp_dates = sorted([p.name for p in LIVEPARITY.glob("date=*")]) if LIVEPARITY.exists() else []
    return {
        "feature_lake_rows": int(len(fl["t_sec"])),
        "feature_lake_span_h": round(span_h, 3),
        "feature_lake_files_note": "date=2026-12-04 .. 2026-12-07 (primary)",
        "executions_jsonl": exec_note,
        "liveparity_tape_dates": lp_dates,
        "liveparity_gap": "INSUFFICIENT_DATA for lake window — liveparity ends ~2026-12-02; lake starts 2026-12-04",
        "depth_levels": "PROXY ticks_off only — no multi-level LOB depth in feature_lake",
        "opp_vel_source": "PROXY=queue_depletion_rate_bid/ask (BTC/s-like)",
    }


def assert_no_leak(x_cols: Sequence[str]) -> None:
    for c in x_cols:
        low = c.lower()
        for p in LEAK_PREFIXES:
            assert not low.startswith(p), f"LEAK_FEATURE_FORBIDDEN:{c}"


def quote_px(side: float, bb: float, ba: float, ticks_off: int) -> float:
    if side > 0:
        return float(bb) - float(ticks_off) * TICK_JPY
    return float(ba) + float(ticks_off) * TICK_JPY


def ev_adverse_proxy(i: int, side: float, fl: Dict[str, np.ndarray]) -> Tuple[float, float]:
    """Directional EV (bp proxy) and adverse risk in [0,1]. Causal lake features only."""
    micro = float(fl["micro_dev"][i])
    replen = float(fl["book_replenish_ratio"][i])
    evap = float(fl["liquidity_evaporate_tail"][i])
    spike = float(fl["cancel_spike_no_taker"][i])
    # Maker fade: buy when micro_dev>0 (ask-heavy micro → fade down?); use -side*micro as fade EV
    # Positive EV means quoting this side is favored under fade proxy.
    ev_bp = float(-side * micro) + 0.25 * (replen - 0.5) * 10.0 - 0.5 * max(0.0, evap) * 10.0
    opp_q = float(fl["queue_depletion_rate_ask"][i] if side > 0 else fl["queue_depletion_rate_bid"][i])
    own_q = float(fl["queue_depletion_rate_bid"][i] if side > 0 else fl["queue_depletion_rate_ask"][i])
    toxic_flow = max(0.0, opp_q - own_q)
    adverse = float(
        np.clip(
            0.35 * float(spike > 0.5)
            + 0.25 * min(1.0, max(0.0, evap))
            + 0.20 * min(1.0, toxic_flow * 5.0)
            + 0.20 * min(1.0, abs(micro) / 5.0),
            0.0,
            1.0,
        )
    )
    return ev_bp, adverse


def raw_pfill_at(i: int, side: float, px: float, fl: Dict[str, np.ndarray], rem: float) -> float:
    bb, ba = float(fl["bb"][i]), float(fl["ba"][i])
    opp = float(fl["queue_depletion_rate_bid"][i] if side > 0 else fl["queue_depletion_rate_ask"][i])
    opp = max(0.0, opp)
    return estimate_p_fill(
        side="BUY" if side > 0 else "SELL",
        quote_px=px,
        bb=bb,
        ba=ba,
        queue_left=QUEUE_NEED - SIZE_BTC,
        own_left=SIZE_BTC,
        opp_vel=opp,
        rem_ttl_s=max(0.0, rem),
    )


def simulate_fill(
    i0: int,
    side: float,
    px0: float,
    fl: Dict[str, np.ndarray],
    *,
    policy: str,
    ticks_pref: int,
    cal: CalMap,
    p_place: float,
    allow_repeg: bool,
    use_ev_gate: bool,
    join_only_if_good: bool,
) -> Dict[str, Any]:
    """Path-dependent CF for one decision. Returns fill/skip metrics in bp."""
    ts = fl["t_sec"]
    mid = fl["mid"]
    bb = fl["bb"]
    ba = fl["ba"]
    n = len(ts)
    t_end = float(ts[i0]) + QUOTE_HOLD_S
    j_end = int(np.searchsorted(ts, t_end, side="right"))
    j_h = int(np.searchsorted(ts, float(ts[i0]) + HORIZON_S, side="left"))
    mx_h = float(mid[j_h]) if j_h < n else float("nan")

    ev0, adv0 = ev_adverse_proxy(i0, side, fl)

    # Policy (c)/(d) entry gates
    if use_ev_gate and (ev0 < EV_EPS or adv0 >= ADVERSE_SPIKE):
        skip_bp = _pnl_bp(side, float(mid[i0]), mx_h) if math.isfinite(mx_h) else 0.0
        return {
            "placed": 0,
            "filled": 0,
            "skipped": 1,
            "net_bp": 0.0,  # skip → 0 bp realization
            "filled_bp": None,
            "skipped_bp": skip_bp,
            "ticks": None,
            "ev_bp": ev0,
            "adverse": adv0,
        }

    ticks = int(ticks_pref)
    if join_only_if_good:
        # only join tip/1-tick when EV>0, cal pfill>=theta, adverse low; else skip
        best = None
        for t_off in (0, 1):
            px_try = quote_px(side, float(bb[i0]), float(ba[i0]), t_off)
            raw = raw_pfill_at(i0, side, px_try, fl, QUOTE_HOLD_S)
            cal_p = cal.predict(raw)
            if ev0 > EV_EPS and cal_p >= p_place and adv0 < ADVERSE_SPIKE:
                best = t_off
                break
        if best is None:
            skip_bp = _pnl_bp(side, float(mid[i0]), mx_h) if math.isfinite(mx_h) else 0.0
            return {
                "placed": 0,
                "filled": 0,
                "skipped": 1,
                "net_bp": 0.0,
                "filled_bp": None,
                "skipped_bp": skip_bp,
                "ticks": None,
                "ev_bp": ev0,
                "adverse": adv0,
            }
        ticks = int(best)

    px = quote_px(side, float(bb[i0]), float(ba[i0]), ticks)
    raw0 = raw_pfill_at(i0, side, px, fl, QUOTE_HOLD_S)
    if policy in ("b_pfill", "d_join_gated") and cal.predict(raw0) < p_place and join_only_if_good is False and policy == "b_pfill":
        # still place; cancel later if pfill drops — baseline place always for b
        pass

    # MinRest tip-hold: cannot repeg/cancel before MIN_REST_S (policy a & shared)
    posted_t = float(ts[i0])
    last_repeg_t = posted_t
    q_left = QUEUE_NEED - SIZE_BTC
    filled = False
    fill_i = None
    cancel_repeg = 0

    for j in range(i0 + 1, min(j_end, n)):
        now = float(ts[j])
        rem = max(0.0, t_end - now)
        age = now - posted_t

        # tip-follow / pfill cancel after MinRest
        tip = float(bb[j] if side > 0 else ba[j])
        desired = quote_px(side, float(bb[j]), float(ba[j]), 0 if policy != "grid_fixed" else ticks)
        # For fixed ticks_off grid policies, keep relative offset vs current tip
        if policy in ("a_tip_hold", "b_pfill", "c_ev_pull", "d_join_gated"):
            desired = quote_px(side, float(bb[j]), float(ba[j]), ticks)

        raw = raw_pfill_at(j, side, px, fl, rem)
        cal_p = cal.predict(raw)
        ev_j, adv_j = ev_adverse_proxy(j, side, fl)

        if age >= MIN_REST_S:
            if policy == "b_pfill" and (now - last_repeg_t) >= REPEG_CD_S and cal_p < PFILL_THETA:
                # cancel → rejoin tip at same ticks preference
                px = quote_px(side, float(bb[j]), float(ba[j]), ticks)
                q_left = QUEUE_NEED - SIZE_BTC
                last_repeg_t = now
                posted_t = now  # reset post clock for post-after-ish
                cancel_repeg += 1
                continue
            if policy == "c_ev_pull" and (ev_j < EV_EPS or adv_j >= ADVERSE_SPIKE):
                skip_bp = _pnl_bp(side, float(mid[i0]), mx_h) if math.isfinite(mx_h) else 0.0
                return {
                    "placed": 1,
                    "filled": 0,
                    "skipped": 1,
                    "net_bp": 0.0,
                    "filled_bp": None,
                    "skipped_bp": skip_bp,
                    "ticks": ticks,
                    "ev_bp": ev0,
                    "adverse": adv0,
                    "cancel_repeg": cancel_repeg,
                }
            if policy == "a_tip_hold" and abs(desired - px) >= TICK_JPY - 1e-9 and allow_repeg:
                # after MinRest, chase tip by 1+ ticks
                px = desired
                q_left = QUEUE_NEED - SIZE_BTC
                last_repeg_t = now
                posted_t = now
                cancel_repeg += 1

        # Fill model: book cross through limit OR opposing queue depletion eats ahead
        if side > 0:
            if float(ba[j]) <= px + 1e-9:
                filled = True
                fill_i = j
                break
            hit = max(0.0, float(fl["queue_depletion_rate_bid"][j])) * max(1e-6, float(ts[j] - ts[j - 1]))
            if float(bb[j]) <= px + 1e-9:
                if q_left > 0:
                    take = min(q_left, hit)
                    q_left -= take
                    hit -= take
                if hit > 0 and q_left <= 1e-12:
                    filled = True
                    fill_i = j
                    break
        else:
            if float(bb[j]) >= px - 1e-9:
                filled = True
                fill_i = j
                break
            hit = max(0.0, float(fl["queue_depletion_rate_ask"][j])) * max(1e-6, float(ts[j] - ts[j - 1]))
            if float(ba[j]) >= px - 1e-9:
                if q_left > 0:
                    take = min(q_left, hit)
                    q_left -= take
                    hit -= take
                if hit > 0 and q_left <= 1e-12:
                    filled = True
                    fill_i = j
                    break

    if filled and fill_i is not None:
        # hold to horizon from fill
        j_exit = int(np.searchsorted(ts, float(ts[fill_i]) + HORIZON_S, side="left"))
        exit_mid = float(mid[j_exit]) if j_exit < n else float(mid[min(n - 1, fill_i)])
        # entry at limit; markout vs mid path (maker adverse selection embedded in mid move)
        bp = _pnl_bp(side, float(px), exit_mid)
        # small adverse fill bias if adverse high at fill
        _, adv_f = ev_adverse_proxy(fill_i, side, fl)
        bp -= 0.5 * adv_f  # ≤0.5 bp toxicity haircut proxy
        return {
            "placed": 1,
            "filled": 1,
            "skipped": 0,
            "net_bp": bp,
            "filled_bp": bp,
            "skipped_bp": None,
            "ticks": ticks,
            "ev_bp": ev0,
            "adverse": adv0,
            "cancel_repeg": cancel_repeg,
        }

    skip_bp = _pnl_bp(side, float(mid[i0]), mx_h) if math.isfinite(mx_h) else 0.0
    return {
        "placed": 1,
        "filled": 0,
        "skipped": 1,
        "net_bp": 0.0,
        "filled_bp": None,
        "skipped_bp": skip_bp,
        "ticks": ticks,
        "ev_bp": ev0,
        "adverse": adv0,
        "cancel_repeg": cancel_repeg,
    }


@dataclass
class Agg:
    placed: int = 0
    fills: int = 0
    skips: int = 0
    filled_bps: List[float] = field(default_factory=list)
    skipped_bps: List[float] = field(default_factory=list)
    nets: List[float] = field(default_factory=list)

    def add(self, r: Dict[str, Any]) -> None:
        self.placed += int(r.get("placed") or 0)
        self.fills += int(r.get("filled") or 0)
        self.skips += int(r.get("skipped") or 0)
        if r.get("filled_bp") is not None:
            self.filled_bps.append(float(r["filled_bp"]))
        if r.get("skipped_bp") is not None:
            self.skipped_bps.append(float(r["skipped_bp"]))
        if r.get("placed") or r.get("skipped"):
            # net: filled contributes pnl; pure skip gate contributes 0
            self.nets.append(float(r.get("net_bp") or 0.0))

    def summary(self) -> Dict[str, Any]:
        filled = np.asarray(self.filled_bps, dtype=np.float64)
        skipped = np.asarray(self.skipped_bps, dtype=np.float64)
        nets = np.asarray(self.nets, dtype=np.float64)
        # Only count non-zero trade outcomes for N/PF when filled; include skips as 0 for net sum
        trade_nets = nets  # includes 0 for skips
        n = int(len(trade_nets))
        fill_rate = (self.fills / self.placed) if self.placed else 0.0
        return {
            "placed_n": self.placed,
            "fill_n": self.fills,
            "skip_n": self.skips,
            "fill_rate": round(fill_rate, 4),
            "filled_mean_bp": round(float(filled.mean()), 4) if len(filled) else None,
            "skipped_mean_bp": round(float(skipped.mean()), 4) if len(skipped) else None,
            "net_sum_bp": round(float(trade_nets.sum()), 4) if n else 0.0,
            "PF": round(_pf(filled), 4) if len(filled) else None,
            "MaxDD_bp": round(_maxdd(filled), 4) if len(filled) else 0.0,
            "N_fills": int(len(filled)),
            "N_decisions": n,
            "WR_fill_pct": round(100.0 * float((filled > 0).mean()), 2) if len(filled) else None,
        }


def build_edges(fl: Dict[str, np.ndarray]) -> np.ndarray:
    """Causal maker-fade edges from micro_dev + not too adverse."""
    n = len(fl["t_sec"])
    edges = np.zeros(n, dtype=np.float64)
    last_t = -1e18
    for i in range(n):
        t = float(fl["t_sec"][i])
        if t - last_t < EDGE_STRIDE_S:
            continue
        micro = float(fl["micro_dev"][i])
        if abs(micro) < 0.35:
            continue
        if float(fl["bb"][i]) <= 0 or float(fl["ba"][i]) <= float(fl["bb"][i]):
            continue
        # fade: buy when micro_dev > 0 (micro above mid → expect revert down? wait)
        # Convention: positive micro_dev → mid below micro → upward pressure → SELL fade
        side = -1.0 if micro > 0 else 1.0
        edges[i] = side
        last_t = t
    return edges


def collect_cal_obs(fl: Dict[str, np.ndarray], edges: np.ndarray, i0: int, i1: int) -> Tuple[np.ndarray, np.ndarray]:
    preds: List[float] = []
    ys: List[float] = []
    ts = fl["t_sec"]
    n = len(ts)
    idx = np.where(edges[i0:i1] != 0)[0] + i0
    for i in idx:
        side = float(edges[i])
        px = quote_px(side, float(fl["bb"][i]), float(fl["ba"][i]), 0)
        raw = raw_pfill_at(i, side, px, fl, QUOTE_HOLD_S)
        # realized tip fill within hold using same engine
        r = simulate_fill(
            i,
            side,
            px,
            fl,
            policy="a_tip_hold",
            ticks_pref=0,
            cal=CalMap(np.linspace(0, 1, 11), np.full(10, 0.55), 0.55, 0.55, 1, 1, 1, 1, 0, 0, 0, 0),
            p_place=0.0,
            allow_repeg=False,
            use_ev_gate=False,
            join_only_if_good=False,
        )
        preds.append(raw)
        ys.append(1.0 if r["filled"] else 0.0)
    return np.asarray(preds), np.asarray(ys)


def run_policy(
    fl: Dict[str, np.ndarray],
    edges: np.ndarray,
    i0: int,
    i1: int,
    *,
    policy: str,
    ticks_pref: int,
    cal: CalMap,
) -> Agg:
    agg = Agg()
    cool_until = -1e18
    idx = np.where(edges[i0:i1] != 0)[0] + i0
    for i in idx:
        if float(fl["t_sec"][i]) < cool_until:
            continue
        side = float(edges[i])
        use_ev = policy in ("c_ev_pull",)
        join_gated = policy == "d_join_gated"
        allow_repeg = policy == "a_tip_hold"
        r = simulate_fill(
            i,
            side,
            quote_px(side, float(fl["bb"][i]), float(fl["ba"][i]), ticks_pref),
            fl,
            policy=policy,
            ticks_pref=ticks_pref,
            cal=cal,
            p_place=PFILL_THETA,
            allow_repeg=allow_repeg,
            use_ev_gate=use_ev,
            join_only_if_good=join_gated,
        )
        agg.add(r)
        cool_until = float(fl["t_sec"][i]) + COOLDOWN_S
    return agg


def wf_scores(fold_sums: List[float]) -> str:
    """WF k/5: fold net_sum_bp > 0 counts as win."""
    if not fold_sums:
        return "0/0"
    wins = sum(1 for x in fold_sums if x > 0)
    return f"{wins}/{len(fold_sums)}"


def main() -> int:
    t_wall0 = time.time()
    assert_no_leak(X_COLS)
    fl = load_feature_lake()
    cov = coverage_notes(fl)
    edges = build_edges(fl)
    n = len(fl["t_sec"])
    # time split 60/40
    split = int(n * 0.60)
    assert float(fl["t_sec"][:split].max()) < float(fl["t_sec"][split:].min()), "TIME_SPLIT_VIOLATION"

    pred_tr, y_tr = collect_cal_obs(fl, edges, 0, split)
    pred_oos, y_oos = collect_cal_obs(fl, edges, split, n)
    cal = fit_cal(pred_tr, y_tr, pred_oos, y_oos)

    policies = [
        ("a_tip_hold", "tip_hold_MinRest_2.5s"),
        ("b_pfill", "pfill_cancel_theta0.50_CD2.5s"),
        ("c_ev_pull", "pull_skip_EV_lt0_or_adverse"),
        ("d_join_gated", "join_0_1_only_if_EV_gt0_and_pfill_cal"),
    ]
    ticks_grid = [0, 1, 2, 3]

    # OOS primary table
    oos_rows: List[Dict[str, Any]] = []
    for pol_id, pol_name in policies:
        tick_iter = [0] if pol_id == "d_join_gated" else ticks_grid
        for ticks in tick_iter:
            agg = run_policy(fl, edges, split, n, policy=pol_id, ticks_pref=ticks, cal=cal)
            s = agg.summary()
            # walk-forward on OOS segment
            oos_idx = np.arange(split, n)
            folds = np.array_split(oos_idx, N_WF)
            fold_nets: List[float] = []
            fold_ns: List[int] = []
            for fold in folds:
                if len(fold) == 0:
                    continue
                f0, f1 = int(fold[0]), int(fold[-1]) + 1
                fag = run_policy(fl, edges, f0, f1, policy=pol_id, ticks_pref=ticks, cal=cal)
                fs = fag.summary()
                fold_nets.append(float(fs["net_sum_bp"]))
                fold_ns.append(int(fs["N_fills"]))
            row = {
                "policy": pol_id,
                "policy_name": pol_name,
                "ticks_off": ticks,
                **s,
                "WF": wf_scores(fold_nets),
                "WF_fold_net_bp": [round(x, 3) for x in fold_nets],
                "WF_fold_N_fills": fold_ns,
            }
            # Gate labels (research only — no promotion)
            verdict = "NEED_MORE_DATA"
            if s["N_fills"] is not None and s["N_fills"] >= 30 and s["filled_mean_bp"] is not None:
                # research gate: improve filled_mean vs tip-hold0 later; provisional
                verdict = "EVAL_ONLY"
            row["verdict"] = verdict
            oos_rows.append(row)

    # Reference: a@0 as baseline for gate compare
    base = next(r for r in oos_rows if r["policy"] == "a_tip_hold" and r["ticks_off"] == 0)
    for r in oos_rows:
        r["delta_filled_mean_bp_vs_a0"] = (
            None
            if r["filled_mean_bp"] is None or base["filled_mean_bp"] is None
            else round(r["filled_mean_bp"] - base["filled_mean_bp"], 4)
        )
        r["delta_net_sum_bp_vs_a0"] = round(r["net_sum_bp"] - base["net_sum_bp"], 4)
        # Research gates (no LIVE touch)
        gates = {
            "g1_filled_mean_improves": bool(
                r["filled_mean_bp"] is not None
                and base["filled_mean_bp"] is not None
                and r["filled_mean_bp"] > base["filled_mean_bp"]
            ),
            "g2_not_collapse_N30": bool(r["N_fills"] is not None and r["N_fills"] >= 30),
            "g3_WF_ge_4_of_5": bool(r["WF"].startswith("4/") or r["WF"].startswith("5/")),
            "g4_net_sum_ge_baseline": bool(r["net_sum_bp"] >= base["net_sum_bp"]),
        }
        r["gates"] = gates
        r["gate_pass_all"] = all(gates.values())
        if r["N_fills"] is not None and r["N_fills"] < 30:
            r["verdict"] = "NEED_MORE_DATA"
        elif r["gate_pass_all"]:
            r["verdict"] = "PASS_RESEARCH_GATES"
        else:
            r["verdict"] = "FAIL_RESEARCH_GATES"

    # LUT read-only snapshot (do not modify)
    lut_meta = {"path": str(LUT_PATH), "readable": LUT_PATH.exists(), "used_as": "NOT_APPLIED_RUNTIME — OOS_FAIL_SAFE; EV proxy is lake-derived"}
    if LUT_PATH.exists():
        lut = json.loads(LUT_PATH.read_text())
        lut_meta["oos_verdict"] = lut.get("oos_verdict")
        lut_meta["fail_safe"] = lut.get("fail_safe")

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY": AUTO_APPLY,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            "ledger_append": False,
            "lut_modified": False,
            "peg_v3_v4": "NOT_PROMOTED — directive REJECT / PEG_v4 PROHIBITED respected",
            "services_untouched": True,
        },
        "x_cols": list(X_COLS),
        "coverage": cov,
        "calibration": {
            "formula": "P_fill=clip((1-exp(-(opp_vel*rem_ttl)/need))*exp(-2*ticks_off),0,1)",
            "cal_band": "[0.60,0.99]",
            "n_train": cal.n_train,
            "n_oos": cal.n_oos,
            "train_realized_fill_rate": round(cal.train_fill_rate, 4),
            "oos_realized_fill_rate": round(cal.oos_fill_rate, 4),
            "raw_brier_train": round(cal.raw_brier_train, 6),
            "raw_brier_oos": round(cal.raw_brier_oos, 6) if cal.raw_brier_oos == cal.raw_brier_oos else None,
            "cal_brier_train": round(cal.cal_brier_train, 6),
            "cal_brier_oos": round(cal.cal_brier_oos, 6) if cal.cal_brier_oos == cal.cal_brier_oos else None,
            "bin_emp_clipped": [round(float(x), 4) for x in cal.bin_emp.tolist()],
            "opp_vel": "PROXY queue_depletion_rate",
        },
        "ev_adverse_proxy": {
            "ev_bp": "fade: -side*micro_dev + 0.25*(replen-0.5)*10 - 0.5*max(evap,0)*10",
            "adverse": "clip(0.35*spike + 0.25*evap + 0.20*toxic_flow + 0.20*|micro|/5)",
            "adverse_spike_threshold": ADVERSE_SPIKE,
            "status": "PROXY",
        },
        "params": {
            "ticks_off_grid": ticks_grid,
            "MinRest_s": MIN_REST_S,
            "pfill_theta": PFILL_THETA,
            "repeg_cd_s": REPEG_CD_S,
            "quote_hold_s": QUOTE_HOLD_S,
            "horizon_s": HORIZON_S,
            "queue_need_btc": QUEUE_NEED,
            "size_btc": SIZE_BTC,
        },
        "lut_readonly": lut_meta,
        "baseline_ref": "a_tip_hold@ticks_off=0",
        "oos_results": oos_rows,
        "elapsed_s": round(time.time() - t_wall0, 3),
        "n_edges_train": int(np.sum(edges[:split] != 0)),
        "n_edges_oos": int(np.sum(edges[split:] != 0)),
        "split_index": split,
        "rows_total": n,
    }

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stem = "cf_ticks_pfill_ev_grid"
    json_path = OUT_DIR / f"{stem}.json"
    md_path = OUT_DIR / f"{stem}.md"

    # markdown
    lines = []
    lines.append("# Offline CF Grid — ticks_off × calibrated P_fill × EV/ADVERSE\n")
    lines.append(f"- ts_jst: `{report['ts_jst']}`\n")
    lines.append("- governance: WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY=OFF ledger_append=False\n")
    lines.append(f"- feature_lake rows={cov['feature_lake_rows']} span_h={cov['feature_lake_span_h']}\n")
    lines.append(f"- executions: {cov['executions_jsonl'].get('overlap_with_feature_lake')}\n")
    lines.append(f"- liveparity: {cov['liveparity_gap']}\n")
    lines.append(f"- depth: {cov['depth_levels']}\n")
    lines.append("\n## Calibration\n\n")
    c = report["calibration"]
    lines.append(f"- formula: `{c['formula']}`\n")
    lines.append(f"- cal band {c['cal_band']}; Train N={c['n_train']} fill={c['train_realized_fill_rate']}; OOS N={c['n_oos']} fill={c['oos_realized_fill_rate']}\n")
    lines.append(f"- Brier raw Train→OOS {c['raw_brier_train']} → {c['raw_brier_oos']}; cal {c['cal_brier_train']} → {c['cal_brier_oos']}\n")
    lines.append("\n## OOS Results (bp)\n\n")
    lines.append("| policy | ticks | fill_rate | N_fills | filled_mean_bp | skipped_mean_bp | net_sum_bp | PF | MaxDD_bp | WF | verdict |\n")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---|\n")
    for r in oos_rows:
        lines.append(
            f"| {r['policy']} | {r['ticks_off']} | {r['fill_rate']} | {r['N_fills']} | {r['filled_mean_bp']} | {r['skipped_mean_bp']} | {r['net_sum_bp']} | {r['PF']} | {r['MaxDD_bp']} | {r['WF']} | {r['verdict']} |\n"
        )
    lines.append("\n## Gates vs a@0\n\n")
    lines.append("| policy | ticks | d_filled_mean_bp | d_net_sum_bp | g1 | g2 | g3 | g4 | all |\n")
    lines.append("|---|---:|---:|---:|---|---|---|---|---|\n")
    for r in oos_rows:
        g = r["gates"]
        lines.append(
            f"| {r['policy']} | {r['ticks_off']} | {r['delta_filled_mean_bp_vs_a0']} | {r['delta_net_sum_bp_vs_a0']} | {g['g1_filled_mean_improves']} | {g['g2_not_collapse_N30']} | {g['g3_WF_ge_4_of_5']} | {g['g4_net_sum_ge_baseline']} | {r['gate_pass_all']} |\n"
        )
    lines.append("\n## Notes\n\n")
    lines.append("- EV/ADVERSE are PROXY scores from feature_lake; distilled_entry_ev_lut is OOS_FAIL_SAFE and not applied.\n")
    lines.append("- No process changes; PEG_v3/v4 not promoted.\n")

    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    md_path.write_text("".join(lines))
    sha = _sha256_file(json_path)
    # stamp sha into md footer
    with md_path.open("a") as fh:
        fh.write(f"\nSHA256(json)={sha}\nSHA256[:8]={sha[:8]}\n")

    print("REPORT_JSON", json_path)
    print("REPORT_MD", md_path)
    print("SHA256", sha)
    print("SHA256_8", sha[:8])
    print("BASELINE", json.dumps({k: base[k] for k in ("policy", "ticks_off", "filled_mean_bp", "skipped_mean_bp", "net_sum_bp", "PF", "MaxDD_bp", "fill_rate", "N_fills", "WF", "verdict")}))
    # print compact table
    for r in oos_rows:
        print(
            "ROW",
            r["policy"],
            "t",
            r["ticks_off"],
            "fr",
            r["fill_rate"],
            "N",
            r["N_fills"],
            "fmean",
            r["filled_mean_bp"],
            "smean",
            r["skipped_mean_bp"],
            "net",
            r["net_sum_bp"],
            "PF",
            r["PF"],
            "dd",
            r["MaxDD_bp"],
            "WF",
            r["WF"],
            r["verdict"],
            "pass_all",
            r["gate_pass_all"],
        )
    print("ELAPSED_S", report["elapsed_s"])
    print("CAL", json.dumps(report["calibration"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
