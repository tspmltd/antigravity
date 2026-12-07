#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline CF: ModelD dwell/opp-flow selection + hold/adverse/exit control (bp).

Governance:
  WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY=OFF AUTO_APPLY_LIVE=False
  ledger_append=False (user LOCK: do not modify experiment_ledger.jsonl)
  Does NOT modify distilled_* LUT / PEG_v3|v4
  Does NOT touch feeder / RT100 / Alpha SHADOW PIDs

Methodology:
  - costed taker exit (never raw mid fill)
  - single-position occupancy
  - Train/OOS time split + WF end_exclusive (no fold peek)
  - edges = feature proxies, NOT live Decide()
  - 10:00+ lake gaps → INSUFFICIENT_DATA (no fabrication)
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
AHEAD = QUEUE_NEED - SIZE_BTC
TICK = 1.0
COOLDOWN_S = 30.0
EDGE_STRIDE_S = 5.0
N_WF = 5
TAKER_FEE_BP = 3.0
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

STRAT_PROXY = {
    "ModelD": "modeld",
    "TF_OH": "tfoh",
    "P2_VR1": "vr1",
    "TF_BO": "breakout",
    "TF_TT": "trend",
}

EDGE_NOTE = (
    "edges are abs(micro_dev)/flow PROXY thresholds — NOT live Alpha/RT100 Decide(); "
    "relative policy compare only"
)


def assert_no_leak(cols: Sequence[str]) -> None:
    for c in cols:
        for p in LEAK_PREFIXES:
            assert not str(c).lower().startswith(p), f"LEAK:{c}"


def _pf(a: np.ndarray) -> float:
    if len(a) == 0:
        return float("nan")
    pos = float(a[a > 0].sum())
    neg = float(-a[a < 0].sum())
    if neg < 1e-12:
        return 99.0 if pos > 0 else 0.0
    return pos / neg


def _maxdd(a: np.ndarray) -> float:
    if len(a) == 0:
        return 0.0
    eq = np.cumsum(a)
    return float((eq - np.maximum.accumulate(eq)).min())


def _pnl_bp(side: float, entry: float, exit_px: float) -> float:
    if entry <= 0 or exit_px <= 0:
        return 0.0
    return float(side * (exit_px - entry) / entry * 1e4)


def quote_px(side: float, bb: float, ba: float, ticks_off: int) -> float:
    return float(bb) - float(ticks_off) * TICK if side > 0 else float(ba) + float(ticks_off) * TICK


def taker_exit_px(side: float, bb: float, ba: float) -> float:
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
    censored: int = 0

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
            "WR_pct": round(100.0 * float((f > 0).mean()), 2) if len(f) else None,
            "mean_hold_s": round(float(np.mean(self.holds)), 2) if self.holds else None,
            "censored_n": self.censored,
        }


def load_feature_lake() -> Tuple[Dict[str, np.ndarray], Dict[str, Any]]:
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
    hours = set()
    for f in files:
        for part in f.parts:
            if part.startswith("hour="):
                hours.add(part)
        names = set(pq.ParquetFile(f).schema_arrow.names)
        cols = [c for c in need if c in names]
        d = pq.read_table(f, columns=cols).to_pydict()
        n = len(next(iter(d.values())))
        for c in need:
            data[c].extend(d[c] if c in d else [float("nan")] * n)
    out = {c: np.asarray(v, dtype=np.float64) for c, v in data.items()}
    order = np.argsort(out["t_sec"])
    for c in out:
        out[c] = out[c][order]
    t0, t1 = float(out["t_sec"][0]), float(out["t_sec"][-1])
    # Map unix → JST hour coverage without fabricating
    try:
        j0 = datetime.fromtimestamp(t0, tz=timezone.utc).astimezone(JST)
        j1 = datetime.fromtimestamp(t1, tz=timezone.utc).astimezone(JST)
        span = {"start_jst": j0.isoformat(), "end_jst": j1.isoformat()}
    except Exception:
        span = {"start_jst": "INSUFFICIENT_DATA", "end_jst": "INSUFFICIENT_DATA"}
    cov = {
        "rows": int(len(out["t_sec"])),
        "span_h": round((t1 - t0) / 3600.0, 3),
        "hour_partitions": sorted(hours),
        "time_span_jst": span,
        "post_10_note": (
            "hour=10* partition present; usability depends on t_sec mapping (no fabricated fields)"
            if any(str(h).startswith("hour=10") for h in hours)
            else "INSUFFICIENT_DATA: no hour=10 partition"
        ),
        "edge_proxy_note": EDGE_NOTE,
    }
    return out, cov


def build_edges(fl: Dict[str, np.ndarray], mode: str) -> np.ndarray:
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
        repl = float(fl["book_replenish_ratio"][i])
        spike = float(fl["cancel_spike_no_taker"][i]) if np.isfinite(fl["cancel_spike_no_taker"][i]) else 0.0
        if mode == "modeld":
            if abs(micro) < 0.5:
                continue
            if not np.isfinite(repl) or repl < 0.15:
                continue
            side = -1.0 if micro > 0 else 1.0
        elif mode == "tfoh":
            if abs(micro) < 0.8:
                continue
            side = -1.0 if micro > 0 else 1.0
        elif mode == "vr1":
            if abs(micro) < 0.45:
                continue
            if spike < 0.2 and abs(micro) < 0.7:
                continue
            side = -1.0 if micro > 0 else 1.0
        elif mode == "breakout":
            if abs(micro) < 0.9:
                continue
            side = 1.0 if micro > 0 else -1.0  # with-flow proxy
        elif mode == "trend":
            if abs(micro) < 0.6:
                continue
            side = 1.0 if micro > 0 else -1.0
        else:
            continue
        edges[i] = side
        last = t
    return edges


def _scan_fill(
    fl: Dict[str, np.ndarray],
    side: float,
    px: float,
    j0: int,
    j_end: int,
) -> Optional[int]:
    ahead, own = AHEAD, SIZE_BTC
    ts = fl["t_sec"]
    for j in range(j0, j_end):
        if not _finite_book(fl, j):
            continue
        hit_raw = float(fl["queue_depletion_rate_bid"][j] if side > 0 else fl["queue_depletion_rate_ask"][j])
        hit = max(0.0, hit_raw) if np.isfinite(hit_raw) else 0.0
        dt = max(1e-6, float(ts[j] - ts[j - 1])) if j > 0 else 1.0
        eat = hit * dt
        crossed = (side > 0 and float(fl["ba"][j]) <= px + 1e-9) or (
            side < 0 and float(fl["bb"][j]) >= px - 1e-9
        )
        at_touch = (side > 0 and float(fl["bb"][j]) <= px + 1e-9) or (
            side < 0 and float(fl["ba"][j]) >= px - 1e-9
        )
        if crossed:
            return j
        if at_touch:
            if ahead > 1e-12:
                take = min(ahead, eat)
                ahead -= take
                eat -= take
            if eat > 1e-12 and ahead <= 1e-12:
                take = min(own, eat)
                own -= take
                if own <= 1e-12:
                    return j
    return None


def simulate_entry_policy(
    fl: Dict[str, np.ndarray],
    edges: np.ndarray,
    i0: int,
    i1: int,
    *,
    ticks_off: int,
    min_opp_vel: float,
    quote_hold_s: float,
    mark_horizon_s: float,
    end_exclusive: Optional[int] = None,
) -> Agg:
    """ModelD-style place → fill → costed horizon exit. Single occupancy."""
    agg = Agg()
    ts = fl["t_sec"]
    n = len(ts)
    hard = n if end_exclusive is None else min(int(end_exclusive), n)
    busy = -1e18
    idx = np.where(edges[i0:i1] != 0)[0] + i0
    for i in idx:
        if i >= hard:
            break
        if float(ts[i]) < busy:
            continue
        if not _finite_book(fl, i):
            continue
        side = float(edges[i])
        opp = float(fl["queue_depletion_rate_bid"][i] if side > 0 else fl["queue_depletion_rate_ask"][i])
        opp = opp if np.isfinite(opp) else 0.0
        if opp < min_opp_vel:
            continue
        px = quote_px(side, float(fl["bb"][i]), float(fl["ba"][i]), ticks_off)
        j_q = min(hard, int(np.searchsorted(ts, float(ts[i]) + quote_hold_s, side="right")))
        agg.placed += 1
        fill_j = _scan_fill(fl, side, px, i + 1, j_q)
        if fill_j is None:
            agg.nets.append(0.0)
            busy = float(ts[min(j_q - 1, hard - 1)]) + COOLDOWN_S if j_q > i else float(ts[i]) + COOLDOWN_S
            continue
        j_ex = int(np.searchsorted(ts, float(ts[fill_j]) + mark_horizon_s, side="left"))
        censored = False
        if j_ex >= hard:
            j_ex = hard - 1
            censored = True
            agg.censored += 1
        if not _finite_book(fl, j_ex):
            busy = float(ts[fill_j]) + COOLDOWN_S
            continue
        exit_px = taker_exit_px(side, float(fl["bb"][j_ex]), float(fl["ba"][j_ex]))
        bp = _pnl_bp(side, float(px), exit_px) - TAKER_FEE_BP
        agg.fills += 1
        agg.filled.append(bp)
        agg.nets.append(bp)
        agg.holds.append(float(ts[j_ex]) - float(ts[i]))
        busy = float(ts[j_ex]) + COOLDOWN_S
        _ = censored
    return agg


def simulate_hold_exit(
    fl: Dict[str, np.ndarray],
    edges: np.ndarray,
    i0: int,
    i1: int,
    *,
    ticks_off: int,
    quote_hold_s: float,
    baseline_horizon_s: float,
    hold_cap_s: float,
    adverse_micro: float,
    min_hold_before_adverse_s: float,
    soft_flow_arm_s: float,
    soft_wait_s: float,
    end_exclusive: Optional[int] = None,
) -> Agg:
    """Path exit with costed taker realization. Decision marks on mid; fills never mid."""
    agg = Agg()
    ts = fl["t_sec"]
    mid = fl["mid"]
    n = len(ts)
    hard = n if end_exclusive is None else min(int(end_exclusive), n)
    busy = -1e18
    idx = np.where(edges[i0:i1] != 0)[0] + i0
    for i in idx:
        if i >= hard:
            break
        if float(ts[i]) < busy:
            continue
        if not _finite_book(fl, i):
            continue
        side = float(edges[i])
        px = quote_px(side, float(fl["bb"][i]), float(fl["ba"][i]), ticks_off)
        j_q = min(hard, int(np.searchsorted(ts, float(ts[i]) + quote_hold_s, side="right")))
        agg.placed += 1
        fill_j = _scan_fill(fl, side, px, i + 1, j_q)
        if fill_j is None:
            agg.nets.append(0.0)
            busy = float(ts[min(j_q - 1, hard - 1)]) + COOLDOWN_S if j_q > i else float(ts[i]) + COOLDOWN_S
            continue
        t_fill = float(ts[fill_j])
        j_hard = min(hard - 1, int(np.searchsorted(ts, t_fill + baseline_horizon_s, side="left")))
        exit_j = j_hard
        reason = "MAX_HOLD"
        soft_deadline = None
        peak = 0.0
        for j in range(fill_j + 1, min(j_hard + 1, hard)):
            now = float(ts[j])
            hold = now - t_fill
            if not np.isfinite(mid[j]):
                continue
            u = _pnl_bp(side, float(px), float(mid[j]))
            peak = max(peak, u)
            if u <= -90:
                exit_j, reason = j, "FLATTEN_HARD"
                break
            if u >= 15:
                exit_j, reason = j, "TP"
                break
            md = float(fl["micro_dev"][j])
            if (
                adverse_micro < 99
                and hold >= min_hold_before_adverse_s
                and np.isfinite(md)
                and md * side > adverse_micro
            ):
                exit_j, reason = j, "ADVERSE_MICRO"
                break
            if soft_flow_arm_s < 1e8 and soft_deadline is None and hold >= soft_flow_arm_s and np.isfinite(md) and md * side > 0.05:
                soft_deadline = now + soft_wait_s
            if soft_deadline is not None and now >= soft_deadline:
                exit_j, reason = j, "SOFT_FLOW_WAIT"
                break
            if hold_cap_s < baseline_horizon_s and hold >= hold_cap_s:
                exit_j, reason = j, "HOLD_CAP"
                break
        else:
            if (t_fill + baseline_horizon_s) > float(ts[hard - 1]) + 1e-9:
                agg.censored += 1
                reason = "FOLD_CENSOR"
                exit_j = hard - 1

        if not _finite_book(fl, exit_j):
            busy = t_fill + COOLDOWN_S
            continue
        # urgency reasons → immediate taker; soft/hold also taker (honest, no mid)
        exit_px = taker_exit_px(side, float(fl["bb"][exit_j]), float(fl["ba"][exit_j]))
        bp = _pnl_bp(side, float(px), exit_px) - TAKER_FEE_BP
        agg.fills += 1
        agg.filled.append(bp)
        agg.nets.append(bp)
        agg.holds.append(float(ts[exit_j]) - t_fill)
        busy = float(ts[exit_j]) + COOLDOWN_S
        _ = reason
    return agg


def wf_nets(split: int, n: int, runner: Callable[[int, int], Agg]) -> Tuple[str, List[float]]:
    folds = np.array_split(np.arange(split, n), N_WF)
    nets = []
    for fold in folds:
        if len(fold) == 0:
            continue
        f0, f1 = int(fold[0]), int(fold[-1]) + 1
        nets.append(float(runner(f0, f1).summary()["Net_bp"]))
    wins = sum(1 for x in nets if x > 0)
    return f"{wins}/{len(nets)}", nets


def gate_vs(cand: Dict[str, Any], base: Dict[str, Any]) -> Dict[str, Any]:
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
        "g_maxdd_not_worse": float(cand["MaxDD_bp"]) >= float(base["MaxDD_bp"]) - 1e-9,
        "g_WF_ge_3_of_5": False,
    }


def main() -> int:
    t0 = time.time()
    assert_no_leak(X_COLS)
    fl, cov = load_feature_lake()
    n = len(fl["t_sec"])
    split = int(n * 0.60)
    assert float(fl["t_sec"][:split].max()) < float(fl["t_sec"][split:].min())

    edges_md = build_edges(fl, "modeld")
    edges_by_strat = {name: build_edges(fl, mode) for name, mode in STRAT_PROXY.items()}

    report: Dict[str, Any] = {
        "ts_jst": datetime.now(JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY": AUTO_APPLY,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            "ledger_append": False,
            "ledger_note": "USER_LOCK_NO_LEDGER_APPEND",
            "lut_modified": False,
            "peg_v3_v4": "NOT_PROMOTED",
            "services_untouched": True,
        },
        "coverage": cov,
        "methodology": {
            "exec_model": "HONEST_TAKER_EXIT_FEE_3bp",
            "entry_fill": "queue_ahead_then_own_SIZE",
            "occupancy": "single_position",
            "wf_end_exclusive": True,
            "edge_proxy_note": EDGE_NOTE,
        },
        "part1_modeld_dwell_flow": [],
        "part2_hold_exit_by_strategy": {},
        "selection": {},
    }

    # ---- Part 1: ModelD dwell / opp-flow selection (beyond +/-1 tick alone) ----
    p1_cfgs = [
        ("MD0_skew1_hold60", dict(ticks_off=1, min_opp_vel=0.0, quote_hold_s=60.0)),
        ("MD1_tip0_hold60", dict(ticks_off=0, min_opp_vel=0.0, quote_hold_s=60.0)),
        ("MD2_tip0_oppvel", dict(ticks_off=0, min_opp_vel=0.002, quote_hold_s=60.0)),
        ("MD3_tip0_ttl20", dict(ticks_off=0, min_opp_vel=0.0, quote_hold_s=20.0)),
        ("MD4_tip0_oppvel_ttl20", dict(ticks_off=0, min_opp_vel=0.002, quote_hold_s=20.0)),
        ("MD5_skew1_oppvel_ttl30", dict(ticks_off=1, min_opp_vel=0.002, quote_hold_s=30.0)),
    ]

    def run_p1_block(i0: int, i1: int, hard: int, kw: Dict[str, Any]) -> Agg:
        return simulate_entry_policy(
            fl,
            edges_md,
            i0,
            i1,
            mark_horizon_s=60.0,
            end_exclusive=hard,
            **kw,
        )

    p1_train = []
    for name, kw in p1_cfgs:
        s = run_p1_block(0, split, split, kw).summary()
        s["policy"] = name
        p1_train.append(s)

    base_tr = next(r for r in p1_train if r["policy"].startswith("MD0"))
    selected = None
    best_net = -1e18
    for r in p1_train:
        if r["policy"].startswith("MD0"):
            r["train_pass"] = None
            continue
        g = gate_vs(r, base_tr)
        ok = g["g_N_ge_30"] and g["g_fill_rate_not_collapse"] and (g["g_net_ge_base"] or g["g_bp_fill_ge_base"])
        r["train_gates"] = g
        r["train_pass"] = ok
        if ok and float(r["Net_bp"]) > best_net:
            best_net = float(r["Net_bp"])
            selected = r["policy"]
    report["selection"]["part1"] = selected
    report["part1_train"] = p1_train

    p1_oos = []
    oos_names = ["MD0_skew1_hold60"] + ([selected] if selected else [])
    for name, kw in p1_cfgs:
        if name not in oos_names:
            continue

        def runner(f0: int, f1: int, kw=kw) -> Agg:
            return run_p1_block(f0, f1, f1, kw)

        oos = runner(split, n).summary()
        wf, folds = wf_nets(split, n, runner)
        oos["policy"] = name
        oos["WF"] = wf
        oos["WF_fold_net_bp"] = [round(x, 3) for x in folds]
        oos["selected_on_train"] = name == selected
        p1_oos.append(oos)

    base_oos = next(r for r in p1_oos if r["policy"].startswith("MD0"))
    for r in p1_oos:
        g = gate_vs(r, base_oos)
        g["g_WF_ge_3_of_5"] = int(r["WF"].split("/")[0]) >= 3 if "/" in r["WF"] else False
        r["gates"] = g
        if r["policy"].startswith("MD0"):
            r["verdict"] = "REF_BASELINE"
            r["gate_pass_all"] = None
        elif not r.get("selected_on_train"):
            r["verdict"] = "NOT_SELECTED_TRAIN"
            r["gate_pass_all"] = False
        else:
            ok = g["g_N_ge_30"] and g["g_fill_rate_not_collapse"] and (g["g_net_ge_base"] or g["g_bp_fill_ge_base"]) and g["g_WF_ge_3_of_5"]
            r["gate_pass_all"] = ok
            r["verdict"] = "PASS_RESEARCH" if ok else ("NEED_MORE_DATA" if not g["g_N_ge_30"] else "FAIL_RESEARCH")
    if selected is None:
        p1_oos.append({"policy": "_NO_TRAIN_PASS", "verdict": "FAIL_NO_TRAIN_CANDIDATE", "gate_pass_all": False, "N": 0, "Net_bp": 0.0, "WF": "0/0"})
    report["part1_modeld_dwell_flow"] = p1_oos

    # ---- Part 2: hold / adverse / exit per strategy ----
    h_cfgs = [
        ("H0_base_h900", dict(hold_cap_s=900.0, adverse_micro=99.0, min_hold_before_adverse_s=9999.0, soft_flow_arm_s=1e9, soft_wait_s=60.0)),
        ("H1_holdcap_90", dict(hold_cap_s=90.0, adverse_micro=99.0, min_hold_before_adverse_s=9999.0, soft_flow_arm_s=1e9, soft_wait_s=60.0)),
        ("H2_holdcap_180", dict(hold_cap_s=180.0, adverse_micro=99.0, min_hold_before_adverse_s=9999.0, soft_flow_arm_s=1e9, soft_wait_s=60.0)),
        ("H3_adverse_micro", dict(hold_cap_s=900.0, adverse_micro=0.35, min_hold_before_adverse_s=20.0, soft_flow_arm_s=1e9, soft_wait_s=60.0)),
        ("H4_soft_flow_60", dict(hold_cap_s=900.0, adverse_micro=99.0, min_hold_before_adverse_s=9999.0, soft_flow_arm_s=15.0, soft_wait_s=60.0)),
        ("H5_hold90_adv", dict(hold_cap_s=90.0, adverse_micro=0.35, min_hold_before_adverse_s=15.0, soft_flow_arm_s=1e9, soft_wait_s=60.0)),
    ]

    part2_sel: Dict[str, Optional[str]] = {}
    for strat, edges in edges_by_strat.items():
        train_rows = []
        for name, kw in h_cfgs:
            s = simulate_hold_exit(
                fl,
                edges,
                0,
                split,
                ticks_off=0,
                quote_hold_s=60.0,
                baseline_horizon_s=900.0,
                end_exclusive=split,
                **kw,
            ).summary()
            s["policy"] = name
            train_rows.append(s)
        base = next(r for r in train_rows if r["policy"].startswith("H0"))
        sel = None
        best = -1e18
        for r in train_rows:
            if r["policy"].startswith("H0"):
                continue
            g = gate_vs(r, base)
            ok = g["g_N_ge_30"] and g["g_net_ge_base"] and g["g_maxdd_not_worse"]
            r["train_pass"] = ok
            r["train_gates"] = g
            if ok and float(r["Net_bp"]) > best:
                best = float(r["Net_bp"])
                sel = r["policy"]
        part2_sel[strat] = sel

        oos_rows = []
        names = ["H0_base_h900"] + ([sel] if sel else [])
        for name, kw in h_cfgs:
            if name not in names:
                continue

            def runner(f0: int, f1: int, kw=kw, edges=edges) -> Agg:
                return simulate_hold_exit(
                    fl,
                    edges,
                    f0,
                    f1,
                    ticks_off=0,
                    quote_hold_s=60.0,
                    baseline_horizon_s=900.0,
                    end_exclusive=f1,
                    **kw,
                )

            oos = runner(split, n).summary()
            wf, folds = wf_nets(split, n, runner)
            oos["policy"] = name
            oos["WF"] = wf
            oos["WF_fold_net_bp"] = [round(x, 3) for x in folds]
            oos["selected_on_train"] = name == sel
            oos_rows.append(oos)

        base_o = next(r for r in oos_rows if r["policy"].startswith("H0"))
        for r in oos_rows:
            g = gate_vs(r, base_o)
            g["g_WF_ge_3_of_5"] = int(r["WF"].split("/")[0]) >= 3 if "/" in r["WF"] else False
            r["gates"] = g
            if r["policy"].startswith("H0"):
                r["verdict"] = "REF_BASELINE"
                r["gate_pass_all"] = None
            elif not r.get("selected_on_train"):
                r["verdict"] = "NOT_SELECTED_TRAIN"
                r["gate_pass_all"] = False
            else:
                ok = g["g_N_ge_30"] and g["g_net_ge_base"] and g["g_maxdd_not_worse"] and g["g_WF_ge_3_of_5"]
                r["gate_pass_all"] = ok
                r["verdict"] = "PASS_RESEARCH" if ok else ("NEED_MORE_DATA" if not g["g_N_ge_30"] else "FAIL_RESEARCH")
        if sel is None:
            oos_rows.append(
                {
                    "policy": "_NO_TRAIN_PASS",
                    "verdict": "FAIL_NO_TRAIN_CANDIDATE",
                    "gate_pass_all": False,
                    "N": 0,
                    "Net_bp": 0.0,
                    "WF": "0/0",
                    "mean_hold_s": None,
                }
            )
        report["part2_hold_exit_by_strategy"][strat] = {"train": train_rows, "oos": oos_rows, "n_edges_oos": int(np.sum(edges[split:] != 0))}

    report["selection"]["part2"] = part2_sel
    report["data"] = {
        "rows": n,
        "split": split,
        "n_edges_modeld_train": int(np.sum(edges_md[:split] != 0)),
        "n_edges_modeld_oos": int(np.sum(edges_md[split:] != 0)),
    }
    p1_pass = [r["policy"] for r in p1_oos if r.get("gate_pass_all")]
    p2_pass = {
        s: [r["policy"] for r in block["oos"] if r.get("gate_pass_all")]
        for s, block in report["part2_hold_exit_by_strategy"].items()
    }
    report["summary"] = {
        "part1_pass": p1_pass,
        "part2_pass": p2_pass,
        "overall": (
            "PASS_ANY"
            if p1_pass or any(v for v in p2_pass.values())
            else "FAIL_NO_CANDIDATE_PASS"
        ),
        "edge_proxy_note": EDGE_NOTE,
    }
    report["elapsed_s"] = round(time.time() - t0, 3)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stem = "modeld_dwell_flow_hold_exit_cf"
    jp = OUT_DIR / f"{stem}.json"
    mp = OUT_DIR / f"{stem}.md"
    jp.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")

    lines = [
        "# ModelD Dwell/Flow Selection + Hold/Adverse/Exit CF (bp)\n\n",
        f"- ts_jst: `{report['ts_jst']}`\n",
        "- governance: WIRE=NO LIVE=OFF AUTO_APPLY=OFF ledger_append=False (USER_LOCK)\n",
        f"- coverage: rows={cov['rows']} span_h={cov['span_h']} hours={cov['hour_partitions']}\n",
        f"- time_span_jst: {cov['time_span_jst']}\n",
        f"- post_10: {cov['post_10_note']}\n",
        f"- edge_proxy: {EDGE_NOTE}\n",
        f"- selection: `{json.dumps(report['selection'])}`\n",
        "\n## Part1 ModelD Dwell/Opp-Flow (OOS)\n\n",
        "| policy | fill_rate | N | bp/fill | Net_bp | PF | MaxDD_bp | WF | verdict |\n",
        "|---|---:|---:|---:|---:|---:|---:|---|---|\n",
    ]
    for r in p1_oos:
        lines.append(
            f"| {r['policy']} | {r.get('fill_rate')} | {r.get('N')} | {r.get('bp_per_fill')} | "
            f"{r.get('Net_bp')} | {r.get('PF')} | {r.get('MaxDD_bp')} | {r.get('WF')} | {r.get('verdict')} |\n"
        )
    lines.append("\n## Part2 Hold/Adverse/Exit by Strategy (OOS)\n\n")
    for strat, block in report["part2_hold_exit_by_strategy"].items():
        lines.append(f"### {strat}\n\n")
        lines.append("| policy | N | bp/RT | Net_bp | PF | MaxDD_bp | mean_hold_s | WR% | WF | verdict |\n")
        lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---|---|\n")
        for r in block["oos"]:
            lines.append(
                f"| {r['policy']} | {r.get('N')} | {r.get('bp_per_RT')} | {r.get('Net_bp')} | "
                f"{r.get('PF')} | {r.get('MaxDD_bp')} | {r.get('mean_hold_s')} | {r.get('WR_pct')} | "
                f"{r.get('WF')} | {r.get('verdict')} |\n"
            )
    lines.append(f"\n## Summary\n\n```\n{json.dumps(report['summary'], ensure_ascii=False, indent=2)}\n```\n")
    mp.write_text("".join(lines))
    sha = hashlib.sha256(jp.read_bytes()).hexdigest()
    with mp.open("a") as fh:
        fh.write(f"\nSHA256(json)={sha}\nSHA256[:8]={sha[:8]}\n")

    print("REPORT_JSON", jp)
    print("REPORT_MD", mp)
    print("SHA256_8", sha[:8])
    print("COVERAGE", json.dumps({k: cov[k] for k in ("rows", "span_h", "hour_partitions", "post_10_note")}, ensure_ascii=False))
    print("SUMMARY", json.dumps(report["summary"], ensure_ascii=False))
    for r in p1_oos:
        print("P1", r["policy"], "fr", r.get("fill_rate"), "N", r.get("N"), "bp", r.get("bp_per_fill"), "net", r.get("Net_bp"), "PF", r.get("PF"), "dd", r.get("MaxDD_bp"), "WF", r.get("WF"), r.get("verdict"))
    for strat, block in report["part2_hold_exit_by_strategy"].items():
        for r in block["oos"]:
            print(
                "P2",
                strat,
                r["policy"],
                "N",
                r.get("N"),
                "bp",
                r.get("bp_per_RT"),
                "net",
                r.get("Net_bp"),
                "hold",
                r.get("mean_hold_s"),
                "WF",
                r.get("WF"),
                r.get("verdict"),
            )
    print("ELAPSED_S", report["elapsed_s"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
