# -*- coding: utf-8 -*-
"""Proverb-based setups: squeeze breakout, ER filter, high-base reaccel, overheat stall.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
Causal past windows only. Idle = 0.0. Cooldown >= 60s.
"""
from __future__ import annotations

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

from typing import Dict

import numpy as np

from scripts.research.tape_feature_lab.features import register_feature
from scripts.research.tape_feature_lab.features._util import (
    apply_event_cooldown,
    prior_window_max,
    prior_window_min,
    rolling_max,
    rolling_mean,
    rolling_min,
    rolling_sum,
)
from scripts.research.tape_feature_lab.loaders import TapeChunk

# 200ms ticks
W_10S = 50
W_30S = 150
W_60S = 300
W_180S = 900
W_3M = 900
W_5M = 1500
W_10M = 3000
W_15M = 4500
W_30M = 9000
BASE_15M = 4500
COOLDOWN_S = 60.0

SQUEEZE_FRAC = 0.55
SQUEEZE_VR = 2.0
ER_TH = 0.35
ER_VR = 2.0
ER_IMB = 0.80
SPREAD_MAX = 2.0
BASE_RET_BP = 6.0
PULL_MAX_BP = 3.0
REACCEL_VR = 1.5
REACCEL_IMB = 0.75
OVERHEAT_BP = 20.0
STALL_FRAC = 0.25  # recent |Δmid| vs prior move
OPP_FLOW = 0.65


def _efficiency_ratio(mid: np.ndarray, win: int) -> np.ndarray:
    """ER = |mid[i]-mid[i-win]| / sum(|Δmid|) over win. NaN until filled."""
    n = len(mid)
    out = np.full(n, np.nan, dtype=np.float64)
    if win <= 1 or n <= win:
        return out
    dmid = np.zeros(n, dtype=np.float64)
    dmid[1:] = mid[1:] - mid[:-1]
    path = rolling_sum(np.abs(dmid), win)
    net = np.full(n, np.nan, dtype=np.float64)
    net[win:] = mid[win:] - mid[:-win]
    # align: at i, net uses mid[i]-mid[i-win]; path of win ticks ending at i
    # rolling_sum ready at i>=win-1; for mid[i]-mid[i-win] need i>=win
    valid = np.isfinite(path) & (path > 1e-12) & np.isfinite(net)
    np.divide(np.abs(net), path, out=out, where=valid)
    out[:win] = np.nan
    return out


def _squeeze_breakout(
    mid: np.ndarray,
    vr10: np.ndarray,
    signed10: np.ndarray,
    ready_vr: np.ndarray,
    wall_ms: np.ndarray,
    win: int,
) -> np.ndarray:
    """Squeeze (range <= 0.55x prior-30m mean range) then break prior range + vr."""
    n = len(mid)
    raw = np.zeros(n, dtype=np.float64)
    if n < win + W_30M + 2:
        return apply_event_cooldown(raw, wall_ms, COOLDOWN_S)

    rng = rolling_max(mid, win) - rolling_min(mid, win)
    # lag range by `win` so reference is ranges before the current squeeze window
    rng_lag = np.full(n, np.nan, dtype=np.float64)
    rng_lag[win:] = rng[:-win]
    ref = rolling_mean(np.nan_to_num(rng_lag, nan=0.0), W_30M)
    # only trust ref once lag window is filled with finite rng
    ref_ready = np.isfinite(rng_lag) & np.isfinite(ref) & (ref > 1e-12)
    ref_ready[: win + W_30M - 1] = False

    hi = prior_window_max(mid, win)
    lo = prior_window_min(mid, win)
    squeeze_rng = hi - lo
    squeeze = (
        ref_ready
        & np.isfinite(squeeze_rng)
        & (squeeze_rng <= SQUEEZE_FRAC * ref)
        & (squeeze_rng > 0)
    )
    vol_ok = ready_vr & (vr10 >= SQUEEZE_VR) & (signed10 != 0)
    brk_up = squeeze & vol_ok & np.isfinite(hi) & (mid > hi) & (signed10 > 0)
    brk_dn = squeeze & vol_ok & np.isfinite(lo) & (mid < lo) & (signed10 < 0)
    raw[brk_up] = 1.0
    raw[brk_dn] = -1.0
    raw[: win + W_30M] = 0.0
    return apply_event_cooldown(raw, wall_ms, COOLDOWN_S)


@register_feature("proverb_setups")
def compute_proverb_setups(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    n = chunk.n
    mid = chunk.mid
    buy_q = chunk.print_buy_qty
    sell_q = chunk.print_sell_qty
    tot = buy_q + sell_q
    wall = chunk.wall_ms
    spread = chunk.spread_bp

    b10 = rolling_sum(buy_q, W_10S)
    s10 = rolling_sum(sell_q, W_10S)
    v10 = b10 + s10
    imb10 = np.zeros(n, dtype=np.float64)
    np.divide(np.abs(b10 - s10), v10, out=imb10, where=v10 > 1e-12)
    signed10 = np.sign(b10 - s10)
    buy_ratio10 = np.zeros(n, dtype=np.float64)
    np.divide(b10, v10, out=buy_ratio10, where=v10 > 1e-12)
    sell_ratio10 = np.zeros(n, dtype=np.float64)
    np.divide(s10, v10, out=sell_ratio10, where=v10 > 1e-12)

    base15 = rolling_mean(tot, BASE_15M)
    expected10 = base15 * float(W_10S)
    vr10 = np.zeros(n, dtype=np.float64)
    ready_vr = np.isfinite(base15) & (base15 > 1e-12) & (expected10 > 1e-12)
    np.divide(v10, expected10, out=vr10, where=ready_vr)
    ready_vr[: BASE_15M - 1] = False
    ready_vr[: W_10S - 1] = False

    # ---- squeeze breakout 5m / 15m ----
    squeeze_breakout_5m = _squeeze_breakout(
        mid, vr10, signed10, ready_vr, wall, W_5M
    )
    squeeze_breakout_15m = _squeeze_breakout(
        mid, vr10, signed10, ready_vr, wall, W_15M
    )

    # ---- ER-filtered flow ----
    er60 = _efficiency_ratio(mid, W_60S)
    er180 = _efficiency_ratio(mid, W_180S)
    er_ok = (
        (np.isfinite(er60) & (er60 >= ER_TH))
        | (np.isfinite(er180) & (er180 >= ER_TH))
    )
    spread_ok = np.isfinite(spread) & (spread <= SPREAD_MAX)
    flow_hit = (
        ready_vr
        & er_ok
        & spread_ok
        & (vr10 >= ER_VR)
        & (imb10 >= ER_IMB)
        & (signed10 != 0)
        & (v10 > 0)
    )
    raw_er_sym = np.zeros(n, dtype=np.float64)
    raw_er_long = np.zeros(n, dtype=np.float64)
    raw_er_sym[flow_hit] = signed10[flow_hit]
    raw_er_long[flow_hit & (signed10 > 0)] = 1.0
    er_filtered_flow_sym = apply_event_cooldown(raw_er_sym, wall, COOLDOWN_S)
    er_filtered_flow_long = apply_event_cooldown(raw_er_long, wall, COOLDOWN_S)

    # ---- high_base_reaccel_long ----
    # rise over 3–5m, then 30–60s shallow pull from high (<=3bp), not sell-dominant, then buy reaccel
    ret5 = np.zeros(n, dtype=np.float64)
    ret5[W_5M:] = np.where(
        mid[:-W_5M] > 0,
        (mid[W_5M:] - mid[:-W_5M]) / mid[:-W_5M] * 1e4,
        0.0,
    )
    ret3 = np.zeros(n, dtype=np.float64)
    ret3[W_3M:] = np.where(
        mid[:-W_3M] > 0,
        (mid[W_3M:] - mid[:-W_3M]) / mid[:-W_3M] * 1e4,
        0.0,
    )
    rose = (ret5 >= BASE_RET_BP) | (ret3 >= BASE_RET_BP)

    hi60 = prior_window_max(mid, W_60S)
    hi30 = prior_window_max(mid, W_30S)
    pull60 = np.zeros(n, dtype=np.float64)
    pull30 = np.zeros(n, dtype=np.float64)
    np.divide(hi60 - mid, mid, out=pull60, where=np.isfinite(hi60) & (mid > 0))
    np.divide(hi30 - mid, mid, out=pull30, where=np.isfinite(hi30) & (mid > 0))
    pull60_bp = pull60 * 1e4
    pull30_bp = pull30 * 1e4
    shallow = (
        (np.isfinite(pull60_bp) & (pull60_bp >= 0) & (pull60_bp <= PULL_MAX_BP))
        | (np.isfinite(pull30_bp) & (pull30_bp >= 0) & (pull30_bp <= PULL_MAX_BP))
    )
    not_sell_dom = sell_ratio10 <= 0.55
    reaccel = (
        ready_vr
        & rose
        & shallow
        & not_sell_dom
        & (buy_ratio10 >= REACCEL_IMB)
        & (vr10 >= REACCEL_VR)
        & (signed10 > 0)
    )
    reaccel[: max(W_5M, W_60S) - 1] = False
    raw_hb = np.zeros(n, dtype=np.float64)
    raw_hb[reaccel] = 1.0
    high_base_reaccel_long = apply_event_cooldown(raw_hb, wall, COOLDOWN_S)

    # ---- overheat_stall_rev ----
    ret10 = np.zeros(n, dtype=np.float64)
    ret10[W_10M:] = np.where(
        mid[:-W_10M] > 0,
        (mid[W_10M:] - mid[:-W_10M]) / mid[:-W_10M] * 1e4,
        0.0,
    )
    overheat_up = ret5 >= OVERHEAT_BP
    overheat_dn = ret5 <= -OVERHEAT_BP
    overheat_up10 = ret10 >= OVERHEAT_BP
    overheat_dn10 = ret10 <= -OVERHEAT_BP
    hot_up = overheat_up | overheat_up10
    hot_dn = overheat_dn | overheat_dn10

    # stall: |ret last 30s| small vs |move over 5m|
    ret30 = np.zeros(n, dtype=np.float64)
    ret30[W_30S:] = np.where(
        mid[:-W_30S] > 0,
        (mid[W_30S:] - mid[:-W_30S]) / mid[:-W_30S] * 1e4,
        0.0,
    )
    move_mag = np.maximum(np.abs(ret5), np.abs(ret10))
    stalled = (
        np.isfinite(ret30)
        & (move_mag >= OVERHEAT_BP)
        & (np.abs(ret30) <= STALL_FRAC * move_mag)
    )

    # volume/flow deceleration: recent 10s vol << prior 5m rate * 10s
    v5m = rolling_sum(tot, W_5M)
    expected_from_5m = v5m * (float(W_10S) / float(W_5M))
    dry = np.zeros(n, dtype=bool)
    dry_ok = np.isfinite(expected_from_5m) & (expected_from_5m > 1e-12)
    dry[dry_ok] = v10[dry_ok] <= 0.5 * expected_from_5m[dry_ok]

    # opposite flow dominance
    opp_dn = buy_ratio10 >= OPP_FLOW  # after up-move, buyers reverse? wait: after up overheat, sell dominates for reverse short
    # after hot_up → reverse short when sell_ratio >= 0.65
    # after hot_dn → reverse long when buy_ratio >= 0.65
    rev_short = hot_up & stalled & dry & (sell_ratio10 >= OPP_FLOW) & (signed10 < 0)
    rev_long = hot_dn & stalled & dry & (buy_ratio10 >= OPP_FLOW) & (signed10 > 0)
    rev_short[: max(W_10M, W_5M) - 1] = False
    rev_long[: max(W_10M, W_5M) - 1] = False
    raw_oh = np.zeros(n, dtype=np.float64)
    raw_oh[rev_long] = 1.0
    raw_oh[rev_short] = -1.0
    overheat_stall_rev = apply_event_cooldown(raw_oh, wall, COOLDOWN_S)

    # short-only: never emit long (+); idle=0 or short=-1
    raw_oh_short = np.zeros(n, dtype=np.float64)
    raw_oh_short[rev_short] = -1.0
    overheat_stall_rev_short = apply_event_cooldown(raw_oh_short, wall, COOLDOWN_S)

    return {
        "squeeze_breakout_5m": squeeze_breakout_5m,
        "squeeze_breakout_15m": squeeze_breakout_15m,
        "er_filtered_flow_long": er_filtered_flow_long,
        "er_filtered_flow_sym": er_filtered_flow_sym,
        "high_base_reaccel_long": high_base_reaccel_long,
        "overheat_stall_rev": overheat_stall_rev,
        "overheat_stall_rev_short": overheat_stall_rev_short,
    }
