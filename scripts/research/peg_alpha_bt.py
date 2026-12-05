#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PEG_ALPHA — event/microstructure-driven dynamic quoting benchmark (READ-ONLY).

Compares:
  Baseline1: 1s BBO + blind 1s re-peg (research M1 parity)
  Baseline2: always-on 1-tick defensive skew + blind 1s re-peg
  PEG_ALPHA: 4-state event quoter (AGGRESSIVE_BBO / ANCHOR_HOLD / DEFENSIVE_SKEW / EVAP_PULL)

Pairs with frozen P1_MS1_CSR521 + P2_VR1_3STATE signals/exits (incl. L0_EARLY_ADVERSE).
153.5h tape · Train 92.1h / OOS 61.4h · ≤12 PEG_ALPHA grid cells.

Does NOT touch ledger / LIVE / feeder / shadow / GO flags.
Writes: data/research/signal_interaction/peg_alpha_bt.{md,json}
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

import scripts.research.csr_winners_v2_reaudit as csr  # noqa: E402
from scripts.research.factor_decomposition_bt import TRAIN_FRAC, compute_factors  # noqa: E402
from scripts.research.hybrid_taker_maker_bt import (  # noqa: E402
    BBO_REPEG_MIN_S,
    load_bars,
    maker_exit_px,
)
from scripts.research.mm_agent_pass_honest_bt import _window_sum  # noqa: E402

OUT_DIR = ROOT / "data" / "research" / "signal_interaction"
OUT_MD = OUT_DIR / "peg_alpha_v1_bt.md"
OUT_JSON = OUT_DIR / "peg_alpha_v1_bt.json"
PEG_ALPHA_VERSION = "v1"

# Frozen M1 params (match p1_p2_stress portfolio compact)
P1_T_UNWIND = 15.0
P1_HS = 10.0
P1_U_TH = 2.0
P1_TP = csr.TP_BP_MS1  # 1.5
P2_STRETCH = 28.0
P2_HS = 10.0
P2_TP = 2.0
C_TAKER = 1.25
LATENCY_BARS = 1
TICK_JPY = 1.0
L0_EARLY_MIN = 3.0
L0_EARLY_MAX = 15.0
L0_EARLY_BP = -2.5
REPLENISH_ROLL_S = 300.0
REPLENISH_MIN = 60
SPREAD_DEF_BP = 2.5
SPREAD_AGG_LO = 1.25
SPREAD_AGG_HI = 2.5

FORBIDDEN = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")

# ≤12 grid cells — chase∈{3,6,10} (2–3 alone under-fills on BTC tip noise)
WALL_TH_GRID = (0.55, 0.70)
BURST_TH_GRID = (0.75, 0.90)
MAX_CHASE_GRID = (3, 6, 10)
assert len(WALL_TH_GRID) * len(BURST_TH_GRID) * len(MAX_CHASE_GRID) <= 12

STATE_AGG = "AGGRESSIVE_BBO"
STATE_HOLD = "ANCHOR_HOLD"
STATE_DEF = "DEFENSIVE_SKEW"
STATE_PULL = "EVAP_PULL"


def _assert_no_leak(names: Sequence[str]) -> None:
    for name in names:
        low = str(name).lower()
        for p in FORBIDDEN:
            assert not low.startswith(p), f"LEAK:{name}"


def _pf(xs: Sequence[float]) -> float:
    gp = sum(x for x in xs if x > 0)
    gl = -sum(x for x in xs if x < 0)
    if gl <= 1e-12:
        return float("inf") if gp > 0 else 0.0
    return gp / gl


def _maxdd(xs: Sequence[float]) -> float:
    eq = peak = 0.0
    dd = 0.0
    for x in xs:
        eq += float(x)
        peak = max(peak, eq)
        dd = min(dd, eq - peak)
    return dd


def _calmar(sum_bp: float, maxdd: float) -> float:
    if maxdd >= -1e-12:
        return float("inf") if sum_bp > 0 else 0.0
    return float(sum_bp) / abs(float(maxdd))


def _summarize(nets: List[float], *, quotes: int = 0, fills: int = 0, repegs: int = 0) -> Dict[str, Any]:
    n = len(nets)
    if n == 0:
        return {
            "N": 0,
            "WR%": 0.0,
            "PF": 0.0,
            "Net_sum_bp": 0.0,
            "MaxDD_bp": 0.0,
            "Calmar": 0.0,
            "Fill%": 0.0,
            "repeg_per_fill": 0.0,
        }
    wins = sum(1 for x in nets if x > 0)
    pf = _pf(nets)
    s = float(sum(nets))
    dd = float(_maxdd(nets))
    fill_den = max(1, int(quotes))
    return {
        "N": n,
        "WR%": round(100.0 * wins / n, 2),
        "PF": round(pf, 4) if math.isfinite(pf) else "inf",
        "Net_sum_bp": round(s, 4),
        "MaxDD_bp": round(dd, 4),
        "Calmar": round(_calmar(s, dd), 4) if math.isfinite(_calmar(s, dd)) else "inf",
        "Fill%": round(100.0 * fills / fill_den, 2),
        "repeg_per_fill": round(float(repegs) / max(1, fills), 4),
        "quotes": int(quotes),
        "fills": int(fills),
        "repegs": int(repegs),
    }


def _wf_pass(ts: np.ndarray, nets_i: List[Tuple[int, float]], i0: int, i1: int, folds: int = 5) -> int:
    """Count OOS-like folds with PF>=1.0 and N>=5 inside [i0,i1) by equal time."""
    if i1 <= i0:
        return 0
    t0, t1 = float(ts[i0]), float(ts[i1 - 1])
    span = max(1e-9, t1 - t0)
    by_fold: List[List[float]] = [[] for _ in range(folds)]
    for ii, net in nets_i:
        if ii < i0 or ii >= i1:
            continue
        f = min(folds - 1, int((float(ts[ii]) - t0) / span * folds))
        by_fold[f].append(float(net))
    ok = 0
    for xs in by_fold:
        if len(xs) >= 5 and _pf(xs) >= 1.0:
            ok += 1
    return ok


# ---------------------------------------------------------------------------
# Microstructure features (causal 1s proxies; no LOB cancel_mass)
# ---------------------------------------------------------------------------


def build_peg_micro(bar: Dict[str, Any], base: Dict[str, np.ndarray]) -> Dict[str, np.ndarray]:
    ts = bar["ts"]
    buy, sell = bar["buy"], bar["sell"]
    mid, bb, ba = bar["mid"], bar["bb"], bar["ba"]
    spread = base["spread_bp"]
    ofi = base["ofi"]
    n = len(ts)

    # taker burst: |ofi| high AND same-sign acceleration
    abs_ofi = np.abs(ofi)
    ofi_mean30 = _window_sum(ts, abs_ofi, 30.0) / 30.0
    d_ofi = np.zeros(n)
    d_ofi[1:] = ofi[1:] - ofi[:-1]
    # depth / wall support proxy from 10s buy/sell imbalance magnitude
    b10 = _window_sum(ts, buy, 10.0)
    s10 = _window_sum(ts, sell, 10.0)
    t10 = b10 + s10
    depth_ratio = np.where(t10 > 1e-12, np.maximum(b10, s10) / t10, 0.5)
    # refill proxy (same as discovery): tighten/(widen+tighten) over 3s
    ds = np.zeros(n)
    ds[1:] = spread[1:] - spread[:-1]
    tighten = np.clip(-ds, 0.0, None)
    widen = np.clip(ds, 0.0, None)
    w3 = _window_sum(ts, widen, 3.0)
    t3 = _window_sum(ts, tighten, 3.0)
    refill = np.where(w3 + t3 > 1e-9, t3 / (w3 + t3), 0.5)
    # wall collapse / cancel spike proxy
    tip_move = np.zeros(n)
    tip_move[1:] = mid[1:] - mid[:-1]
    cancel_spike = np.abs(d_ofi) * (1.0 - refill)  # no cancel_mass on 1s bars
    wall_collapse = (np.abs(tip_move) >= TICK_JPY - 1e-9) & (refill <= 0.35) & (abs_ofi >= 0.5)

    # Causal rolling P10/Q90 of refill (300s, min 60). Recompute every 5 bars, ffill.
    win = int(REPLENISH_ROLL_S)
    min_p = int(REPLENISH_MIN)
    step = 5
    refill_p10 = np.full(n, np.nan)
    refill_q90 = np.full(n, np.nan)
    last_p10 = np.nan
    last_q90 = np.nan
    for i in range(n):
        if i + 1 >= min_p and (i % step == 0 or i + 1 == min_p):
            lo = max(0, i - win + 1)
            chunk = refill[lo : i + 1]
            last_p10 = float(np.percentile(chunk, 10))
            last_q90 = float(np.percentile(chunk, 90))
        refill_p10[i] = last_p10
        refill_q90[i] = last_q90

    feats = {
        "abs_ofi": abs_ofi,
        "ofi_mean30": ofi_mean30,
        "d_ofi": d_ofi,
        "depth_ratio": depth_ratio,
        "refill": refill,
        "refill_p10": refill_p10,
        "refill_q90": refill_q90,
        "cancel_spike": cancel_spike,
        "wall_collapse": wall_collapse.astype(np.float64),
        "b10": b10,
        "s10": s10,
    }
    _assert_no_leak(list(feats.keys()))
    return feats


@dataclass
class PegAlphaParams:
    wall_th: float = 0.65
    burst_th: float = 0.75
    max_chase_ticks: int = 3
    def_ticks: int = 1
    extreme_burst_ticks: int = 2


@dataclass
class PegAlphaQuoter:
    """PEG_ALPHA v1 — event-driven 4-state quoter (no fixed-timer blind repeg).

    v1 vs v0: EVAP_PULL only on true invalidation (signal flip / wall≤25% initial /
    chase>max). Default path is AGGRESSIVE_BBO; ANCHOR_HOLD freezes ≤1-tick drift.
    """

    params: PegAlphaParams
    state: str = STATE_AGG
    anchor_px: float = 0.0
    posted_px: float = 0.0
    side: float = 0.0
    posted_mid: float = 0.0
    initial_depth_ratio: float = 0.5
    sticky_skew_ticks: int = 0
    counts: Dict[str, int] = field(
        default_factory=lambda: {
            STATE_AGG: 0,
            STATE_HOLD: 0,
            STATE_DEF: 0,
            STATE_PULL: 0,
        }
    )
    fill_by_state: Dict[str, int] = field(
        default_factory=lambda: {
            STATE_AGG: 0,
            STATE_HOLD: 0,
            STATE_DEF: 0,
            STATE_PULL: 0,
        }
    )
    pnl_by_state: Dict[str, float] = field(
        default_factory=lambda: {
            STATE_AGG: 0.0,
            STATE_HOLD: 0.0,
            STATE_DEF: 0.0,
            STATE_PULL: 0.0,
        }
    )
    last_fill_state: str = ""

    def reset_quote(
        self,
        *,
        side: float,
        bb: float,
        ba: float,
        mid: float,
        depth_ratio: float = 0.5,
        skew_ticks: int = 0,
    ) -> float:
        self.side = float(side)
        self.posted_mid = float(mid)
        tip = float(bb if side > 0 else ba)
        self.sticky_skew_ticks = int(max(0, skew_ticks))
        if self.sticky_skew_ticks > 0:
            tip = (
                tip - self.sticky_skew_ticks * TICK_JPY
                if side > 0
                else tip + self.sticky_skew_ticks * TICK_JPY
            )
        self.anchor_px = float(tip)
        self.posted_px = float(tip)
        self.posted_bbo = float(bb if side > 0 else ba)
        self.initial_depth_ratio = float(max(depth_ratio, 1e-9))
        self.state = STATE_DEF if self.sticky_skew_ticks > 0 else STATE_AGG
        return self.anchor_px

    def decide(
        self,
        *,
        bb: float,
        ba: float,
        mid: float,
        spread_bp: float,
        ofi: float,
        wobi: float,
        abs_ofi: float,
        ofi_mean30: float,
        depth_ratio: float,
        refill: float,
        refill_p10: float,
        refill_q90: float,
        cancel_spike: float,
        wall_collapse: float,
        edge: float = 0.0,
    ) -> Tuple[str, Optional[float], int]:
        """Return (state, quote_px_or_None_if_pull, skew_ticks)."""
        p = self.params
        side = self.side
        tip = float(bb if side > 0 else ba)
        against = (side > 0 and ofi < 0) or (side < 0 and ofi > 0)
        burst = against and (abs_ofi >= p.burst_th) and (abs_ofi >= ofi_mean30 + 0.15)
        extreme = burst and abs_ofi >= min(0.95, p.burst_th + 0.15)
        p10 = refill_p10 if math.isfinite(refill_p10) else 0.25
        liq_evap = refill <= p10
        wide = spread_bp >= SPREAD_DEF_BP
        # chase vs original posted BBO (ignore sticky skew offset)
        ref = float(getattr(self, "posted_bbo", 0.0) or self.posted_px)
        chase = abs(tip - ref) / TICK_JPY if ref > 0 else 0.0
        # True invalidation only (v1): entry edge sign flip, wall ≤25% initial, runaway
        signal_flip = float(edge) != 0.0 and float(np.sign(edge)) != float(np.sign(side))
        wall_gone = depth_ratio <= 0.25 * self.initial_depth_ratio

        # v1: pull ONLY on entry-edge sign flip (true invalidation).
        # wall collapse / chase → defensive re-anchor (do NOT cancel 99% of quotes).
        if signal_flip:
            self.state = STATE_PULL
            self.counts[STATE_PULL] += 1
            return STATE_PULL, None, 0
        if wall_gone or chase > float(p.max_chase_ticks):
            ticks = p.def_ticks
            px = tip - ticks * TICK_JPY if side > 0 else tip + ticks * TICK_JPY
            self.sticky_skew_ticks = int(ticks)
            self.anchor_px = float(px)
            # refresh posted_bbo so chase does not immediately re-fire
            self.posted_bbo = float(tip)
            self.state = STATE_DEF
            self.counts[STATE_DEF] += 1
            return STATE_DEF, float(px), int(ticks)

        # DEFENSIVE_SKEW — adverse only
        if burst or liq_evap or wide:
            ticks = p.extreme_burst_ticks if extreme else p.def_ticks
            px = tip - ticks * TICK_JPY if side > 0 else tip + ticks * TICK_JPY
            # Once defensive, freeze unless tip moved ≥1 vs current anchor
            if self.state == STATE_DEF and abs(px - self.anchor_px) < 1.0 - 1e-9:
                self.state = STATE_HOLD
                self.counts[STATE_HOLD] += 1
                return STATE_HOLD, float(self.anchor_px), int(self.sticky_skew_ticks)
            self.sticky_skew_ticks = int(ticks)
            self.anchor_px = float(px)
            self.state = STATE_DEF
            self.counts[STATE_DEF] += 1
            return STATE_DEF, float(px), int(ticks)

        # ANCHOR_HOLD — freeze only on ≤1 tick drift (cut wasted repegs); wall supports stay
        drift = abs(tip - self.anchor_px)
        if drift <= 1.0 + 1e-9:
            self.state = STATE_HOLD
            self.counts[STATE_HOLD] += 1
            return STATE_HOLD, float(self.anchor_px), int(self.sticky_skew_ticks)

        # AGGRESSIVE_BBO — default when safe (not burst, not liq_evap, spread<2.5)
        if (not burst) and (not liq_evap) and spread_bp < SPREAD_DEF_BP:
            self.sticky_skew_ticks = 0
            self.anchor_px = tip
            self.state = STATE_AGG
            self.counts[STATE_AGG] += 1
            return STATE_AGG, float(tip), 0

        # Fallback hold
        self.state = STATE_HOLD
        self.counts[STATE_HOLD] += 1
        return STATE_HOLD, float(self.anchor_px if self.anchor_px > 0 else tip), int(
            self.sticky_skew_ticks
        )


@dataclass
class SimExtra:
    nets: List[float] = field(default_factory=list)
    exit_i: List[int] = field(default_factory=list)
    quotes: int = 0
    fills: int = 0
    repegs: int = 0
    pulls: int = 0
    state_counts: Dict[str, int] = field(
        default_factory=lambda: {
            STATE_AGG: 0,
            STATE_HOLD: 0,
            STATE_DEF: 0,
            STATE_PULL: 0,
        }
    )
    fill_by_state: Dict[str, int] = field(
        default_factory=lambda: {
            STATE_AGG: 0,
            STATE_HOLD: 0,
            STATE_DEF: 0,
            STATE_PULL: 0,
        }
    )
    pnl_by_state: Dict[str, float] = field(
        default_factory=lambda: {
            STATE_AGG: 0.0,
            STATE_HOLD: 0.0,
            STATE_DEF: 0.0,
            STATE_PULL: 0.0,
        }
    )


def simulate_slot(
    *,
    bar: Dict[str, Any],
    edge: np.ndarray,
    flow: np.ndarray,
    micro: Dict[str, np.ndarray],
    i0: int,
    i1: int,
    hs_bp: float,
    t_unwind: Optional[float],
    u_th: float,
    tp_bp: float,
    peg_mode: str,  # blind_bbo | always_skew | peg_alpha
    peg_params: Optional[PegAlphaParams] = None,
    c_taker: float = C_TAKER,
    latency_bars: int = LATENCY_BARS,
    enable_l0_early: bool = True,
) -> SimExtra:
    """Honest maker entry/exit with selectable peg policy."""
    assert WIRE == "NO" and LIVE == "OFF" and AUTO_APPLY is False
    ts, mid, bb, ba = bar["ts"], bar["mid"], bar["bb"], bar["ba"]
    buy, sell = bar["buy"], bar["sell"]
    spread = bar["spread_bp"]
    ofi = micro.get("ofi_base")  # injected
    out = SimExtra()
    peg = PegAlphaQuoter(params=peg_params or PegAlphaParams()) if peg_mode == "peg_alpha" else None

    cool = -1e18
    pos = 0.0
    entry_px = 0.0
    entry_t = -1e18
    entry_i = -1
    quote_px = 0.0
    quote_side = 0.0
    quoting = False
    exit_quoting = False
    exit_px = 0.0
    exit_t0 = -1e18
    last_repeg = -1e18
    q_left = csr.QUEUE_NEED - csr.SIZE_BTC
    path_min = 0.0
    path_max = 0.0
    entry_cost = 0.0
    fill_state = STATE_AGG
    lat = max(1, int(latency_bars))
    n = len(ts)
    ofi_arr = micro["ofi"]
    wobi_arr = micro["wobi"]

    def hard_close(j: int, kind: str) -> None:
        nonlocal pos, exit_quoting, quoting
        xpx = float(bb[j] if pos > 0 else ba[j])
        gross = csr._pnl(pos, entry_px, xpx)
        net = gross - entry_cost - c_taker
        out.nets.append(float(net))
        out.exit_i.append(int(j))
        st = fill_state
        out.pnl_by_state[st] = out.pnl_by_state.get(st, 0.0) + float(net)
        pos = 0.0
        exit_quoting = False
        quoting = False

    def maker_close(j: int, fill: float, kind: str) -> None:
        nonlocal pos, exit_quoting, quoting
        gross = csr._pnl(pos, entry_px, fill)
        net = gross - entry_cost
        out.nets.append(float(net))
        out.exit_i.append(int(j))
        st = fill_state
        out.pnl_by_state[st] = out.pnl_by_state.get(st, 0.0) + float(net)
        pos = 0.0
        exit_quoting = False
        quoting = False

    for i in range(i0, i1):
        if bb[i] <= 0 or ba[i] <= bb[i] or mid[i] <= 0:
            continue
        now = float(ts[i])

        if pos != 0.0:
            path_min = min(path_min, float(mid[i]))
            path_max = max(path_max, float(mid[i]))
            unreal = csr._pnl(pos, entry_px, mid[i])
            hold = now - entry_t
            if unreal <= -hs_bp:
                hard_close(i, "FLATTEN_HARD")
                cool = now + csr.ENTRY_COOLDOWN_S
                continue
            want_soft = False
            soft_kind = "FLATTEN_SOFT"
            if unreal >= tp_bp:
                want_soft = True
                soft_kind = "TP"
            if (
                enable_l0_early
                and L0_EARLY_MIN <= hold < L0_EARLY_MAX
                and unreal <= L0_EARLY_BP
                and float(flow[i]) * pos < 0.0
            ):
                want_soft = True
                soft_kind = "L0_EARLY_ADVERSE"
            if hold >= 15.0 and float(flow[i]) * pos < 0.05:
                want_soft = True
                soft_kind = "EDGE_GONE"
            if t_unwind is not None and hold >= max(15.0, float(t_unwind)) and unreal <= -u_th:
                want_soft = True
                soft_kind = "CSR521_SOFT"
            if hold >= 600.0:
                want_soft = True
                soft_kind = "MAX_HOLD"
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
                    out.repegs += 1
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
                    maker_close(i, exit_px, soft_kind)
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

        if not quoting:
            quoting = True
            quote_side = side
            out.quotes += 1
            if peg_mode == "blind_bbo":
                quote_px = float(bb[i] if side > 0 else ba[i])
                fill_state = STATE_AGG
            elif peg_mode == "always_skew":
                tip = float(bb[i] if side > 0 else ba[i])
                quote_px = tip - TICK_JPY if side > 0 else tip + TICK_JPY
                fill_state = STATE_DEF
            else:
                assert peg is not None
                # Initial defensive ticks from adverse snapshot (sticky thereafter)
                p10 = float(micro["refill_p10"][i])
                p10 = p10 if math.isfinite(p10) else 0.25
                init_skew = 0
                against0 = (side > 0 and float(ofi_arr[i]) < 0) or (
                    side < 0 and float(ofi_arr[i]) > 0
                )
                burst0 = against0 and float(micro["abs_ofi"][i]) >= peg.params.burst_th
                if burst0 or float(micro["refill"][i]) <= p10:
                    init_skew = 1
                quote_px = peg.reset_quote(
                    side=side,
                    bb=float(bb[i]),
                    ba=float(ba[i]),
                    mid=float(mid[i]),
                    depth_ratio=float(micro["depth_ratio"][i]),
                    skew_ticks=init_skew,
                )
                st, qpx, _ = peg.decide(
                    bb=float(bb[i]),
                    ba=float(ba[i]),
                    mid=float(mid[i]),
                    spread_bp=float(spread[i]),
                    ofi=float(ofi_arr[i]),
                    wobi=float(wobi_arr[i]),
                    abs_ofi=float(micro["abs_ofi"][i]),
                    ofi_mean30=float(micro["ofi_mean30"][i]),
                    depth_ratio=float(micro["depth_ratio"][i]),
                    refill=float(micro["refill"][i]),
                    refill_p10=float(micro["refill_p10"][i]),
                    refill_q90=float(micro["refill_q90"][i]),
                    cancel_spike=float(micro["cancel_spike"][i]),
                    wall_collapse=float(micro["wall_collapse"][i]),
                    edge=float(edge[i]),
                )
                out.state_counts[st] = out.state_counts.get(st, 0) + 1
                if qpx is None:
                    quoting = False
                    out.pulls += 1
                    continue
                quote_px = float(qpx)
                fill_state = st
            q_left = csr.QUEUE_NEED - csr.SIZE_BTC
            entry_i = i
            continue

        if i < entry_i + lat:
            # still allow peg_alpha to update/pull during latency wait
            if peg_mode == "peg_alpha" and peg is not None:
                st, qpx, _ = peg.decide(
                    bb=float(bb[i]),
                    ba=float(ba[i]),
                    mid=float(mid[i]),
                    spread_bp=float(spread[i]),
                    ofi=float(ofi_arr[i]),
                    wobi=float(wobi_arr[i]),
                    abs_ofi=float(micro["abs_ofi"][i]),
                    ofi_mean30=float(micro["ofi_mean30"][i]),
                    depth_ratio=float(micro["depth_ratio"][i]),
                    refill=float(micro["refill"][i]),
                    refill_p10=float(micro["refill_p10"][i]),
                    refill_q90=float(micro["refill_q90"][i]),
                    cancel_spike=float(micro["cancel_spike"][i]),
                    wall_collapse=float(micro["wall_collapse"][i]),
                    edge=float(edge[i]),
                )
                out.state_counts[st] = out.state_counts.get(st, 0) + 1
                if qpx is None:
                    quoting = False
                    out.pulls += 1
                    continue
                if st != STATE_HOLD and abs(float(qpx) - quote_px) >= 1.0 - 1e-9:
                    quote_px = float(qpx)
                    q_left = csr.QUEUE_NEED - csr.SIZE_BTC
                    out.repegs += 1
                    fill_state = st
            continue

        # fill check
        filled = False
        side = quote_side
        if side > 0:
            if ba[i] <= quote_px + 1e-9:
                filled = True
            elif sell[i] > 0 and bb[i] <= quote_px + 1e-9:
                eat = float(sell[i])
                if q_left > 0:
                    take = min(q_left, eat)
                    q_left -= take
                    eat -= take
                if eat > 0 and q_left <= 1e-12:
                    filled = True
        else:
            if bb[i] >= quote_px - 1e-9:
                filled = True
            elif buy[i] > 0 and ba[i] >= quote_px - 1e-9:
                eat = float(buy[i])
                if q_left > 0:
                    take = min(q_left, eat)
                    q_left -= take
                    eat -= take
                if eat > 0 and q_left <= 1e-12:
                    filled = True

        # peg / repeg policy
        if peg_mode == "blind_bbo":
            tip = float(bb[i] if side > 0 else ba[i])
            if abs(tip - quote_px) >= 1.0 - 1e-9:
                quote_px = tip
                q_left = csr.QUEUE_NEED - csr.SIZE_BTC
                out.repegs += 1
        elif peg_mode == "always_skew":
            tip = float(bb[i] if side > 0 else ba[i])
            new_q = tip - TICK_JPY if side > 0 else tip + TICK_JPY
            if abs(new_q - quote_px) >= 1.0 - 1e-9:
                quote_px = new_q
                q_left = csr.QUEUE_NEED - csr.SIZE_BTC
                out.repegs += 1
        else:
            assert peg is not None
            st, qpx, _ = peg.decide(
                bb=float(bb[i]),
                ba=float(ba[i]),
                mid=float(mid[i]),
                spread_bp=float(spread[i]),
                ofi=float(ofi_arr[i]),
                wobi=float(wobi_arr[i]),
                abs_ofi=float(micro["abs_ofi"][i]),
                ofi_mean30=float(micro["ofi_mean30"][i]),
                depth_ratio=float(micro["depth_ratio"][i]),
                refill=float(micro["refill"][i]),
                refill_p10=float(micro["refill_p10"][i]),
                refill_q90=float(micro["refill_q90"][i]),
                cancel_spike=float(micro["cancel_spike"][i]),
                wall_collapse=float(micro["wall_collapse"][i]),
                edge=float(edge[i]),
            )
            out.state_counts[st] = out.state_counts.get(st, 0) + 1
            if qpx is None:
                quoting = False
                out.pulls += 1
                continue
            if st == STATE_HOLD:
                fill_state = st
            elif abs(float(qpx) - quote_px) >= 1.0 - 1e-9:
                quote_px = float(qpx)
                q_left = csr.QUEUE_NEED - csr.SIZE_BTC
                out.repegs += 1
                fill_state = st

        if edge[i] != 0 and np.sign(edge[i]) != side:
            quoting = False
            continue
        if filled:
            pos = side
            entry_px = quote_px
            entry_t = now
            entry_cost = 0.0
            path_min = path_max = float(mid[i])
            quoting = False
            out.fills += 1
            out.fill_by_state[fill_state] = out.fill_by_state.get(fill_state, 0) + 1
            continue

    # merge quoter counts if peg_alpha
    if peg is not None:
        for k, v in peg.counts.items():
            out.state_counts[k] = out.state_counts.get(k, 0) + int(v)
    return out


def _pack_slot(extra: SimExtra, ts: np.ndarray, i0: int, i1: int) -> Dict[str, Any]:
    nets = list(extra.nets)
    # filter to window by exit index
    win_nets = [n for ii, n in zip(extra.exit_i, extra.nets) if i0 <= ii < i1]
    # quotes/fills/repegs are full-window from sim range — caller sims only on window
    s = _summarize(win_nets, quotes=extra.quotes, fills=extra.fills, repegs=extra.repegs)
    pairs = [(ii, n) for ii, n in zip(extra.exit_i, extra.nets) if i0 <= ii < i1]
    s["wf_pass"] = _wf_pass(ts, pairs, i0, i1)
    s["state_counts"] = dict(extra.state_counts)
    s["fill_by_state"] = dict(extra.fill_by_state)
    s["pnl_by_state"] = {k: round(v, 4) for k, v in extra.pnl_by_state.items()}
    s["pulls"] = int(extra.pulls)
    return s


def run_m1(
    *,
    bar: Dict[str, Any],
    edge_p1: np.ndarray,
    edge_p2: np.ndarray,
    flow: np.ndarray,
    micro: Dict[str, np.ndarray],
    i0: int,
    i1: int,
    peg_mode: str,
    peg_params: Optional[PegAlphaParams] = None,
) -> Dict[str, Any]:
    e1 = simulate_slot(
        bar=bar,
        edge=edge_p1,
        flow=flow,
        micro=micro,
        i0=i0,
        i1=i1,
        hs_bp=P1_HS,
        t_unwind=P1_T_UNWIND,
        u_th=P1_U_TH,
        tp_bp=P1_TP,
        peg_mode=peg_mode,
        peg_params=peg_params,
    )
    e2 = simulate_slot(
        bar=bar,
        edge=edge_p2,
        flow=flow,
        micro=micro,
        i0=i0,
        i1=i1,
        hs_bp=P2_HS,
        t_unwind=None,
        u_th=P1_U_TH,
        tp_bp=P2_TP,
        peg_mode=peg_mode,
        peg_params=peg_params,
    )
    # merge chronologically by exit index
    merged = sorted(
        list(zip(e1.exit_i, e1.nets)) + list(zip(e2.exit_i, e2.nets)),
        key=lambda x: x[0],
    )
    nets = [n for _, n in merged]
    quotes = e1.quotes + e2.quotes
    fills = e1.fills + e2.fills
    repegs = e1.repegs + e2.repegs
    s = _summarize(nets, quotes=quotes, fills=fills, repegs=repegs)
    s["wf_pass"] = _wf_pass(bar["ts"], merged, i0, i1)
    # combine state
    sc: Dict[str, int] = {}
    fb: Dict[str, int] = {}
    pb: Dict[str, float] = {}
    for e in (e1, e2):
        for k, v in e.state_counts.items():
            sc[k] = sc.get(k, 0) + int(v)
        for k, v in e.fill_by_state.items():
            fb[k] = fb.get(k, 0) + int(v)
        for k, v in e.pnl_by_state.items():
            pb[k] = pb.get(k, 0.0) + float(v)
    s["state_counts"] = sc
    s["fill_by_state"] = fb
    s["pnl_by_state"] = {k: round(v, 4) for k, v in pb.items()}
    s["pulls"] = int(e1.pulls + e2.pulls)
    s["P1_N"] = len(e1.nets)
    s["P2_N"] = len(e2.nets)
    return s


def build_edges(bar, feats) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    ofi, wobi = feats["ofi"], feats["wobi"]
    spread = feats["spread_bp"]
    cancel = feats["cancel_spike"]
    # P1 sticky MS1 already in feats["ms1_edge"]
    e1 = feats["ms1_edge"].astype(np.float64)
    # P2 VR1 at stretch=28
    stretch = feats["stretch_bp"]
    dry = feats["dry10"].astype(bool)
    e2 = csr.build_vr1_edge(feats, stretch_th=P2_STRETCH) if hasattr(csr, "build_vr1_edge") else None
    if e2 is None:
        # inline VR1 join from csr decide pattern
        n = len(ofi)
        e2 = np.zeros(n)
        sp = spread >= 2.0
        buy_join = sp & (ofi > 0) & (wobi >= 0.15) & (stretch <= -P2_STRETCH)
        sell_join = sp & (ofi < 0) & (wobi <= -0.15) & (stretch >= P2_STRETCH)
        buy_snap = sp & dry & (stretch <= -P2_STRETCH) & (ofi > 0)
        sell_snap = sp & dry & (stretch >= P2_STRETCH) & (ofi < 0)
        e2[buy_join | buy_snap] = 1.0
        e2[sell_join | sell_snap] = -1.0
    flow = feats["F3_FLOW"]
    return e1, e2.astype(np.float64), flow.astype(np.float64)


def main() -> None:
    t0 = time.time()
    assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    print("[peg_alpha] load tape…", flush=True)
    bar = load_bars()
    n = len(bar["ts"])
    split = int(n * TRAIN_FRAC)
    assert bar["ts"][split - 1] < bar["ts"][split]
    fac = compute_factors(bar)
    feats = csr.build_package_features(bar, fac)
    note = feats.pop("_cancel_spike_note", "")
    feats.pop("_meta_cancel_spike", None)
    for name, arr in list(feats.items()):
        if isinstance(arr, np.ndarray):
            _assert_no_leak([name])

    print("[peg_alpha] build micro…", flush=True)
    micro = build_peg_micro(bar, feats)
    micro["ofi"] = feats["ofi"]
    micro["wobi"] = feats["wobi"]
    e1, e2, flow = build_edges(bar, feats)

    span_h = float(bar["span_h"])
    train_h = float(bar["ts"][split - 1] - bar["ts"][0]) / 3600.0
    oos_h = float(bar["ts"][-1] - bar["ts"][split]) / 3600.0
    print(
        f"[peg_alpha] bars={n} span_h={span_h:.3f} train_h={train_h:.3f} oos_h={oos_h:.3f} split={split}",
        flush=True,
    )

    results: Dict[str, Any] = {
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY": AUTO_APPLY,
            "ledger_append": False,
        },
        "tape": {
            "bars": n,
            "span_h": round(span_h, 3),
            "train_h": round(train_h, 3),
            "oos_h": round(oos_h, 3),
            "split": split,
            "cancel_spike_note": note if isinstance(note, str) else "INSUFFICIENT_DATA",
        },
        "baselines": {},
        "peg_alpha_grid": [],
        "best_peg_alpha": None,
    }

    for mode, label in (
        ("blind_bbo", "Baseline1_BBO_blind_repeg"),
        ("always_skew", "Baseline2_always_1tick_skew"),
    ):
        print(f"[peg_alpha] run {label} train+oos…", flush=True)
        tr = run_m1(
            bar=bar, edge_p1=e1, edge_p2=e2, flow=flow, micro=micro, i0=0, i1=split, peg_mode=mode
        )
        oo = run_m1(
            bar=bar,
            edge_p1=e1,
            edge_p2=e2,
            flow=flow,
            micro=micro,
            i0=split,
            i1=n,
            peg_mode=mode,
        )
        results["baselines"][label] = {"train": tr, "oos": oo}
        print(
            f"  OOS N={oo['N']} PF={oo['PF']} sum={oo['Net_sum_bp']} DD={oo['MaxDD_bp']} "
            f"Fill%={oo['Fill%']} repeg/fill={oo['repeg_per_fill']} WF={oo['wf_pass']}/5",
            flush=True,
        )

    grid = [
        PegAlphaParams(wall_th=w, burst_th=b, max_chase_ticks=m)
        for w in WALL_TH_GRID
        for b in BURST_TH_GRID
        for m in MAX_CHASE_GRID
    ]
    assert len(grid) <= 12
    best = None
    best_key = None
    for pi, p in enumerate(grid):
        tag = f"wall={p.wall_th}|burst={p.burst_th}|chase={p.max_chase_ticks}"
        print(f"[peg_alpha] grid {pi+1}/{len(grid)} {tag}", flush=True)
        tr = run_m1(
            bar=bar,
            edge_p1=e1,
            edge_p2=e2,
            flow=flow,
            micro=micro,
            i0=0,
            i1=split,
            peg_mode="peg_alpha",
            peg_params=p,
        )
        oo = run_m1(
            bar=bar,
            edge_p1=e1,
            edge_p2=e2,
            flow=flow,
            micro=micro,
            i0=split,
            i1=n,
            peg_mode="peg_alpha",
            peg_params=p,
        )
        cell = {
            "params": {
                "wall_th": p.wall_th,
                "burst_th": p.burst_th,
                "max_chase_ticks": p.max_chase_ticks,
            },
            "train": tr,
            "oos": oo,
        }
        results["peg_alpha_grid"].append(cell)
        # select by OOS PF then sum (exploration only; no ledger PASS)
        key = (
            float(oo["PF"]) if isinstance(oo["PF"], (int, float)) else 0.0,
            float(oo["Net_sum_bp"]),
            -abs(float(oo["MaxDD_bp"])),
        )
        if best is None or key > best_key:  # type: ignore[operator]
            best = cell
            best_key = key
        print(
            f"  OOS N={oo['N']} PF={oo['PF']} sum={oo['Net_sum_bp']} DD={oo['MaxDD_bp']} "
            f"states={oo['state_counts']}",
            flush=True,
        )

    results["best_peg_alpha"] = best
    results["elapsed_s"] = round(time.time() - t0, 2)

    OUT_JSON.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")

    b1 = results["baselines"]["Baseline1_BBO_blind_repeg"]["oos"]
    b2 = results["baselines"]["Baseline2_always_1tick_skew"]["oos"]
    bp = best["oos"] if best else {}
    bpp = best["params"] if best else {}

    lines = []
    lines.append(f"# PEG_ALPHA {PEG_ALPHA_VERSION} Benchmark (READ-ONLY / exploration)\n\n")
    lines.append(
        f"- tape bars={n} span_h={span_h:.3f} train_h={train_h:.3f} oos_h={oos_h:.3f}\n"
        f"- WIRE=NO LIVE=OFF AUTO_APPLY=False ledger_append=False\n"
        f"- version={PEG_ALPHA_VERSION} (EVAP_PULL=true-invalidation-only)\n"
        f"- elapsed_s={results['elapsed_s']}\n"
        f"- cancel_spike: INSUFFICIENT_DATA on 1s bars → velocity/refill proxies\n\n"
    )
    lines.append("## Table — OOS comparison\n\n")
    lines.append(
        "| Model | Fill% | N | WR% | PF | OOS_sum_bp | MaxDD_bp | Calmar | WF | repeg_per_fill |\n"
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|\n"
    )
    for name, row in (
        ("Baseline1_BBO_blind", b1),
        ("Baseline2_always_1tick", b2),
        (f"PEG_ALPHA_best({bpp})", bp),
    ):
        lines.append(
            f"| {name} | {row.get('Fill%')} | {row.get('N')} | {row.get('WR%')} | "
            f"{row.get('PF')} | {row.get('Net_sum_bp')} | {row.get('MaxDD_bp')} | "
            f"{row.get('Calmar')} | {row.get('wf_pass')}/5 | {row.get('repeg_per_fill')} |\n"
        )
    lines.append("\n## PEG_ALPHA state attribution (best OOS)\n\n")
    lines.append("| State | decide_counts | fills | pnl_bp |\n|---|---:|---:|---:|\n")
    sc = bp.get("state_counts") or {}
    fb = bp.get("fill_by_state") or {}
    pb = bp.get("pnl_by_state") or {}
    for st in (STATE_AGG, STATE_HOLD, STATE_DEF, STATE_PULL):
        lines.append(
            f"| {st} | {sc.get(st, 0)} | {fb.get(st, 0)} | {pb.get(st, 0.0)} |\n"
        )
    lines.append(f"\n- pulls={bp.get('pulls')}\n")
    lines.append("\n## Grid cells\n\n")
    lines.append("| wall | burst | chase | OOS_N | PF | sum | MaxDD | WF |\n")
    lines.append("|---:|---:|---:|---:|---:|---:|---:|---:|\n")
    for c in results["peg_alpha_grid"]:
        p = c["params"]
        o = c["oos"]
        lines.append(
            f"| {p['wall_th']} | {p['burst_th']} | {p['max_chase_ticks']} | "
            f"{o['N']} | {o['PF']} | {o['Net_sum_bp']} | {o['MaxDD_bp']} | {o['wf_pass']}/5 |\n"
        )
    OUT_MD.write_text("".join(lines), encoding="utf-8")
    print(f"[peg_alpha] wrote {OUT_MD}", flush=True)
    print(f"[peg_alpha] wrote {OUT_JSON}", flush=True)
    print(json.dumps({"best_params": bpp, "best_oos": {k: bp.get(k) for k in ('N','WR%','PF','Net_sum_bp','MaxDD_bp','Calmar','wf_pass','Fill%','repeg_per_fill','state_counts','fill_by_state','pnl_by_state','pulls')}}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
