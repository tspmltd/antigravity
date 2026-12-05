#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""PEG_ALPHA v2 stepwise orderbook-feature ablation (READ-ONLY / offline).

Baseline: M1 P1+P2 BBO + blind 1s re-peg (research clock).
Step1: PEG99% pfill hysteresis + max_repeg<=2 / TTL=5s (no ANCHOR_HOLD freeze)
Step2: + wobi_l1 / spread_tension / micro_dev entry skew|veto
Step3: + cushion_vol / tip_thin wall shield & collapse pull
Step4: + Refill-resilient hold & InventoryHazard exit (replace fixed L0 -2.5bp)

153.5h tape · Train 92.1h / OOS 61.4h.
Does NOT touch ledger / LIVE / feeder / shadow.
Writes: data/research/signal_interaction/peg_alpha_v2_ablation.{md,json}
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
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scripts.research.csr_winners_v2_reaudit as csr  # noqa: E402
from scripts.research.factor_decomposition_bt import TRAIN_FRAC, compute_factors  # noqa: E402
from scripts.research.hybrid_taker_maker_bt import load_bars, maker_exit_px  # noqa: E402
from scripts.research.mm_agent_pass_honest_bt import _window_sum  # noqa: E402
from scripts.research.tape_feature_lab.pfill import estimate_p_fill  # noqa: E402

OUT_DIR = ROOT / "data" / "research" / "signal_interaction"
OUT_MD = OUT_DIR / "peg_alpha_v2_ablation.md"
OUT_JSON = OUT_DIR / "peg_alpha_v2_ablation.json"

P1_T_UNWIND = 15.0
P1_HS = 10.0
P1_U_TH = 2.0
P1_TP = csr.TP_BP_MS1
P2_STRETCH = 28.0
P2_HS = 10.0
P2_TP = 2.0
C_TAKER = 1.25
LATENCY_BARS = 1
TICK = 1.0
ENTRY_TTL_S = 5.0
MAX_REPEG = 2
P_CANCEL = 0.30  # PEG99%-style cancel when calibrated-ish pfill below
FORBIDDEN = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")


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


def _calmar(s: float, dd: float) -> float:
    if dd >= -1e-12:
        return float("inf") if s > 0 else 0.0
    return float(s) / abs(float(dd))


def _summarize(nets: List[float], *, quotes: int, fills: int, repegs: int) -> Dict[str, Any]:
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
            "quotes": quotes,
            "fills": fills,
            "repegs": repegs,
        }
    wins = sum(1 for x in nets if x > 0)
    pf = _pf(nets)
    s = float(sum(nets))
    dd = float(_maxdd(nets))
    return {
        "N": n,
        "WR%": round(100.0 * wins / n, 2),
        "PF": round(pf, 4) if math.isfinite(pf) else "inf",
        "Net_sum_bp": round(s, 4),
        "MaxDD_bp": round(dd, 4),
        "Calmar": round(_calmar(s, dd), 4) if math.isfinite(_calmar(s, dd)) else "inf",
        "Fill%": round(100.0 * fills / max(1, quotes), 2),
        "repeg_per_fill": round(float(repegs) / max(1, fills), 4),
        "quotes": int(quotes),
        "fills": int(fills),
        "repegs": int(repegs),
    }


def _wf_pass(ts: np.ndarray, pairs: List[Tuple[int, float]], i0: int, i1: int, folds: int = 5) -> int:
    if i1 <= i0:
        return 0
    t0, t1 = float(ts[i0]), float(ts[i1 - 1])
    span = max(1e-9, t1 - t0)
    by = [[] for _ in range(folds)]
    for ii, net in pairs:
        if ii < i0 or ii >= i1:
            continue
        f = min(folds - 1, int((float(ts[ii]) - t0) / span * folds))
        by[f].append(float(net))
    return sum(1 for xs in by if len(xs) >= 5 and _pf(xs) >= 1.0)


# ---------------------------------------------------------------------------
# Feature factory (causal proxies — raw 1s bars lack LOB cancel/depth)
# ---------------------------------------------------------------------------


def build_v2_features(bar: Dict[str, Any], base: Dict[str, np.ndarray]) -> Dict[str, np.ndarray]:
    ts, mid, bb, ba = bar["ts"], bar["mid"], bar["bb"], bar["ba"]
    buy, sell = bar["buy"], bar["sell"]
    spread = base["spread_bp"]
    ofi = base["ofi"]
    wobi = base["wobi"]  # 10s flow proxy
    n = len(ts)

    # #1 wobi_l1: 1s L1 imbalance = ofi (research 1s bar has no true L1 book wobi)
    wobi_l1 = ofi.copy()
    # #2 spread_tension
    spread_tension = spread * np.abs(wobi)
    # #3 micro_dev (bp): mid vs BBO mid
    micro_dev = np.zeros(n)
    ok = (bb > 0) & (ba > bb) & (mid > 0)
    micro_dev[ok] = ((mid[ok] - (bb[ok] + ba[ok]) / 2.0) / mid[ok]) * 1e4
    # #4 cushion / tip_thin proxies from 3s opposing volume
    b3 = _window_sum(ts, buy, 3.0)
    s3 = _window_sum(ts, sell, 3.0)
    cushion_bid_vol = b3  # resting bid support proxy
    cushion_ask_vol = s3
    v3 = b3 + s3
    # tip_thin: causal rolling P20 of 3s volume (recompute every 5s, ffill)
    tip_thin = np.zeros(n)
    win = 300
    thr = 0.0
    for i in range(n):
        if i + 1 >= 60 and i % 5 == 0:
            lo = max(0, i - win + 1)
            thr = float(np.percentile(v3[lo : i + 1], 20))
        tip_thin[i] = 1.0 if (i + 1 >= 60 and v3[i] <= thr) else 0.0
    # #5 cancel_velocity proxy
    d_ofi = np.zeros(n)
    d_ofi[1:] = np.abs(ofi[1:] - ofi[:-1])
    cancel_velocity = d_ofi
    # #6 queue depletion proxy: opposing print rate / (own+opp) 3s
    queue_dep_bid = np.where(v3 > 1e-12, s3 / v3, 0.0)  # sells eat bids
    queue_dep_ask = np.where(v3 > 1e-12, b3 / v3, 0.0)
    # #7 refill + inventory hazard proxy
    ds = np.zeros(n)
    ds[1:] = spread[1:] - spread[:-1]
    tighten = np.clip(-ds, 0.0, None)
    widen = np.clip(ds, 0.0, None)
    w3 = _window_sum(ts, widen, 3.0)
    t3 = _window_sum(ts, tighten, 3.0)
    refill = np.where(w3 + t3 > 1e-9, t3 / (w3 + t3), 0.5)
    # inventory hazard: adverse ofi * |micro_dev|
    inv_hazard = np.abs(micro_dev) * np.clip(-ofi * np.sign(micro_dev + 1e-12), 0.0, None)

    # opp velocity 20s for pfill
    opp_sell_vel = _window_sum(ts, sell, 20.0) / 20.0
    opp_buy_vel = _window_sum(ts, buy, 20.0) / 20.0

    feats = {
        "wobi_l1": wobi_l1,
        "spread_tension": spread_tension,
        "micro_dev": micro_dev,
        "cushion_bid_vol": cushion_bid_vol,
        "cushion_ask_vol": cushion_ask_vol,
        "tip_thin": tip_thin,
        "cancel_velocity": cancel_velocity,
        "queue_dep_bid": queue_dep_bid,
        "queue_dep_ask": queue_dep_ask,
        "refill": refill,
        "inv_hazard": inv_hazard,
        "opp_sell_vel": opp_sell_vel,
        "opp_buy_vel": opp_buy_vel,
        "ofi": ofi,
        "wobi": wobi,
        "spread_bp": spread,
    }
    _assert_no_leak(list(feats.keys()))
    return feats


@dataclass
class AblationFlags:
    step: int = 0  # 0=baseline
    # step>=1
    pfill_hyst: bool = False
    max_repeg: int = 10**9
    ttl_s: float = 600.0
    # step>=2
    entry_micro_skew: bool = False
    # step>=3
    wall_shield: bool = False
    # step>=4
    refill_exit: bool = False


def flags_for_step(step: int) -> AblationFlags:
    f = AblationFlags(step=step)
    if step >= 1:
        f.pfill_hyst = True
        f.max_repeg = MAX_REPEG
        f.ttl_s = ENTRY_TTL_S
    if step >= 2:
        f.entry_micro_skew = True
    if step >= 3:
        f.wall_shield = True
    if step >= 4:
        f.refill_exit = True
    return f


def simulate_slot_v2(
    *,
    bar: Dict[str, Any],
    edge: np.ndarray,
    flow: np.ndarray,
    feats: Dict[str, np.ndarray],
    i0: int,
    i1: int,
    hs_bp: float,
    t_unwind: Optional[float],
    u_th: float,
    tp_bp: float,
    flags: AblationFlags,
    c_taker: float = C_TAKER,
) -> Tuple[List[float], List[int], int, int, int, int]:
    """Returns nets, exit_i, quotes, fills, repegs, pulls."""
    assert WIRE == "NO" and LIVE == "OFF" and AUTO_APPLY is False
    ts, mid, bb, ba = bar["ts"], bar["mid"], bar["bb"], bar["ba"]
    buy, sell = bar["buy"], bar["sell"]
    nets: List[float] = []
    exit_i: List[int] = []
    quotes = fills = repegs = pulls = 0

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
    path_min = path_max = 0.0
    entry_cost = 0.0
    skew_ticks = 0
    trade_repegs = 0
    quote_t0 = -1e18
    mfe_seen = 0.0
    lat = LATENCY_BARS

    def hard_close(j: int) -> None:
        nonlocal pos, exit_quoting, quoting
        xpx = float(bb[j] if pos > 0 else ba[j])
        net = csr._pnl(pos, entry_px, xpx) - entry_cost - c_taker
        nets.append(float(net))
        exit_i.append(int(j))
        pos = 0.0
        exit_quoting = False
        quoting = False

    def maker_close(j: int, fill: float) -> None:
        nonlocal pos, exit_quoting, quoting
        net = csr._pnl(pos, entry_px, fill) - entry_cost
        nets.append(float(net))
        exit_i.append(int(j))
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
            mfe_seen = max(mfe_seen, unreal)
            if unreal <= -hs_bp:
                hard_close(i)
                cool = now + csr.ENTRY_COOLDOWN_S
                continue
            want_soft = False
            if unreal >= tp_bp:
                want_soft = True
            # Step4: refill-aware L0 instead of fixed -2.5
            if flags.refill_exit and 3.0 <= hold < 15.0 and unreal <= -2.5:
                refill = float(feats["refill"][i])
                haz = float(feats["inv_hazard"][i])
                wall_ok = (
                    float(feats["cushion_bid_vol"][i]) if pos > 0 else float(feats["cushion_ask_vol"][i])
                ) > 0.0 and float(feats["tip_thin"][i]) < 0.5
                # hold if refill healthy & hazard low & wall ok; else early soft
                if not (refill >= 0.45 and haz < 1.0 and wall_ok and mfe_seen >= 0.5):
                    want_soft = True
            elif (not flags.refill_exit) and 3.0 <= hold < 15.0 and unreal <= -2.5 and float(flow[i]) * pos < 0:
                want_soft = True
            if hold >= 15.0 and float(flow[i]) * pos < 0.05:
                want_soft = True
            if t_unwind is not None and hold >= max(15.0, float(t_unwind)) and unreal <= -u_th:
                want_soft = True
            if hold >= 600.0:
                want_soft = True
            if want_soft and not exit_quoting:
                exit_quoting = True
                exit_t0 = now
                last_repeg = now
                exit_px = maker_exit_px(pos, bb[i], ba[i])
                q_left = csr.QUEUE_NEED - csr.SIZE_BTC
            if exit_quoting:
                tip = maker_exit_px(pos, bb[i], ba[i])
                if abs(tip - exit_px) >= 1.0 - 1e-9 and (now - last_repeg) >= 1.0:
                    exit_px = tip
                    last_repeg = now
                    q_left = csr.QUEUE_NEED - csr.SIZE_BTC
                    repegs += 1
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
                    maker_close(i, exit_px)
                    cool = now + csr.ENTRY_COOLDOWN_S
                    continue
                if (now - exit_t0) >= csr.EXIT_WAIT_S:
                    hard_close(i)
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
            # Step2/3 entry veto / skew
            skew_ticks = 0
            if flags.entry_micro_skew:
                wl = float(feats["wobi_l1"][i])
                stn = float(feats["spread_tension"][i])
                md = float(feats["micro_dev"][i])
                against = (side > 0 and wl < -0.55) or (side < 0 and wl > 0.55)
                tension_hi = stn >= 1.00
                micro_adv = (side > 0 and md < -1.25) or (side < 0 and md > 1.25)
                # veto only when all three fire; else skew 1–2 ticks
                if against and tension_hi and micro_adv:
                    pulls += 1
                    cool = now + 1.0
                    continue
                if against or tension_hi or micro_adv:
                    skew_ticks = 2 if (against and (tension_hi or micro_adv)) else 1
            if flags.wall_shield:
                cush = float(feats["cushion_bid_vol"][i] if side > 0 else feats["cushion_ask_vol"][i])
                thin = float(feats["tip_thin"][i])
                cv = float(feats["cancel_velocity"][i])
                # true collapse: thin + zero cushion + cancel-velocity spike
                if thin >= 0.5 and cush <= 1e-9 and cv >= 0.85:
                    pulls += 1
                    cool = now + 1.0
                    continue
                if thin >= 0.5 and cush <= 1e-9:
                    skew_ticks = max(skew_ticks, 1)

            tip = float(bb[i] if side > 0 else ba[i])
            if skew_ticks > 0:
                tip = tip - skew_ticks * TICK if side > 0 else tip + skew_ticks * TICK
            quoting = True
            quote_side = side
            quote_px = tip
            q_left = csr.QUEUE_NEED - csr.SIZE_BTC
            entry_i = i
            quote_t0 = now
            trade_repegs = 0
            quotes += 1
            continue

        # TTL / max_repeg / pfill cancel (Step1+) — NO blind ANCHOR_HOLD freeze
        if flags.pfill_hyst:
            if (now - quote_t0) >= flags.ttl_s:
                quoting = False
                pulls += 1
                continue
            if trade_repegs > flags.max_repeg:
                quoting = False
                pulls += 1
                continue
            side_s = "BUY" if quote_side > 0 else "SELL"
            opp_vel = float(
                feats["opp_sell_vel"][i] if quote_side > 0 else feats["opp_buy_vel"][i]
            )
            rem = max(0.1, flags.ttl_s - (now - quote_t0))
            pfill = estimate_p_fill(
                side=side_s,
                quote_px=quote_px,
                bb=float(bb[i]),
                ba=float(ba[i]),
                queue_left=float(q_left),
                own_left=csr.SIZE_BTC,
                opp_vel=opp_vel,
                rem_ttl_s=rem,
            )
            if pfill < P_CANCEL:
                quoting = False
                pulls += 1
                continue

        if flags.wall_shield and quoting:
            cush = float(
                feats["cushion_bid_vol"][i] if quote_side > 0 else feats["cushion_ask_vol"][i]
            )
            if (
                float(feats["tip_thin"][i]) >= 0.5
                and cush <= 1e-9
                and float(feats["cancel_velocity"][i]) >= 0.85
            ):
                quoting = False
                pulls += 1
                continue

        if i < entry_i + lat:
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

        # re-peg policy: baseline blind BBO; step1+ BBO with max_repeg cap (no ANCHOR freeze)
        raw = float(bb[i] if side > 0 else ba[i])
        target = raw - skew_ticks * TICK if side > 0 else raw + skew_ticks * TICK
        if abs(target - quote_px) >= 1.0 - 1e-9:
            if flags.pfill_hyst and trade_repegs >= flags.max_repeg:
                quoting = False
                pulls += 1
                continue
            # left behind >2 ticks → cancel (step1+)
            if flags.pfill_hyst and abs(raw - quote_px) / TICK > 2.0 + 1e-9:
                quoting = False
                pulls += 1
                continue
            quote_px = target
            q_left = csr.QUEUE_NEED - csr.SIZE_BTC
            trade_repegs += 1
            repegs += 1

        if edge[i] != 0 and np.sign(edge[i]) != side:
            quoting = False
            continue
        if filled:
            pos = side
            entry_px = quote_px
            entry_t = now
            entry_cost = 0.0
            path_min = path_max = float(mid[i])
            mfe_seen = 0.0
            quoting = False
            fills += 1
            continue

    return nets, exit_i, quotes, fills, repegs, pulls


def build_edges(feats: Dict[str, np.ndarray]) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    e1 = feats["ms1_edge"].astype(np.float64)
    ofi, wobi, spread, stretch, dry = (
        feats["ofi"],
        feats["wobi"],
        feats["spread_bp"],
        feats["stretch_bp"],
        feats["dry10"].astype(bool),
    )
    e2 = np.zeros(len(ofi))
    sp = spread >= 2.0
    buy_join = sp & (ofi > 0) & (wobi >= 0.15) & (stretch <= -P2_STRETCH)
    sell_join = sp & (ofi < 0) & (wobi <= -0.15) & (stretch >= P2_STRETCH)
    buy_snap = sp & dry & (stretch <= -P2_STRETCH) & (ofi > 0)
    sell_snap = sp & dry & (stretch >= P2_STRETCH) & (ofi < 0)
    e2[buy_join | buy_snap] = 1.0
    e2[sell_join | sell_snap] = -1.0
    return e1, e2, feats["F3_FLOW"].astype(np.float64)


def run_m1(bar, e1, e2, flow, feats, i0, i1, flags: AblationFlags) -> Dict[str, Any]:
    n1, x1, q1, f1, r1, p1 = simulate_slot_v2(
        bar=bar,
        edge=e1,
        flow=flow,
        feats=feats,
        i0=i0,
        i1=i1,
        hs_bp=P1_HS,
        t_unwind=P1_T_UNWIND,
        u_th=P1_U_TH,
        tp_bp=P1_TP,
        flags=flags,
    )
    n2, x2, q2, f2, r2, p2 = simulate_slot_v2(
        bar=bar,
        edge=e2,
        flow=flow,
        feats=feats,
        i0=i0,
        i1=i1,
        hs_bp=P2_HS,
        t_unwind=None,
        u_th=P1_U_TH,
        tp_bp=P2_TP,
        flags=flags,
    )
    merged = sorted(list(zip(x1, n1)) + list(zip(x2, n2)), key=lambda z: z[0])
    nets = [n for _, n in merged]
    s = _summarize(nets, quotes=q1 + q2, fills=f1 + f2, repegs=r1 + r2)
    s["wf_pass"] = _wf_pass(bar["ts"], merged, i0, i1)
    s["pulls"] = int(p1 + p2)
    s["P1_N"] = len(n1)
    s["P2_N"] = len(n2)
    return s


def feature_availability() -> List[Dict[str, Any]]:
    return [
        {
            "id": 1,
            "name": "wobi_l1",
            "research_bars": "PROXY(ofi_1s) — no L1 book depth on 1s aggregate",
            "live_stream": "PARTIAL — tip/events expose wobi_1s (10s flow) / features_incremental skew-blend; true L1 book wobi not in lane_b_events",
        },
        {
            "id": 2,
            "name": "spread_tension=spread_bp*|wobi|",
            "research_bars": "DERIVED OK from spread_bp + wobi",
            "live_stream": "DERIVED OK from tip spread_bp + wobi",
        },
        {
            "id": 3,
            "name": "micro_dev",
            "research_bars": "DERIVED OK (mid vs BBO mid bp)",
            "live_stream": "AVAILABLE in mm_brain/features as micro_dev_bp/skew; not logged on lane_b_events",
        },
        {
            "id": 4,
            "name": "cushion_bid/ask_vol + tip_thin",
            "research_bars": "PROXY(buy/sell 3s vol) — no true depth cushion on 1s bars",
            "live_stream": "PARTIAL — tip may carry depth; tip_thin used in IRS/DEV historically; not in lane_b_events jsonl",
        },
        {
            "id": 5,
            "name": "cancel_velocity_no_taker",
            "research_bars": "INSUFFICIENT_DATA — PROXY(|Δofi|); no cancel_mass on 1s bars",
            "live_stream": "PARTIAL — cancel_spike_no_taker on tip; cancel_spike logged on lane_b_events",
        },
        {
            "id": 6,
            "name": "queue_depletion_rate + pfill hysteresis",
            "research_bars": "PROXY(opp_share_3s) + estimate_p_fill(causal formula)",
            "live_stream": "AVAILABLE — tip queue_depletion_rate_bid/ask in features_incremental/runtime100",
        },
        {
            "id": 7,
            "name": "Refill Resilient Hold + InventoryHazard",
            "research_bars": "PROXY(refill=tighten/(widen+tighten); inv_hazard=|micro_dev|*adverse)",
            "live_stream": "PARTIAL — book_replenish_ratio on tip/events; InventoryHazard in research locks not wired to Lane B exit",
        },
    ]


def main() -> None:
    t0 = time.time()
    assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    print("[peg_v2] load tape…", flush=True)
    bar = load_bars()
    n = len(bar["ts"])
    split = int(n * TRAIN_FRAC)
    assert bar["ts"][split - 1] < bar["ts"][split]
    fac = compute_factors(bar)
    pkg = csr.build_package_features(bar, fac)
    pkg.pop("_cancel_spike_note", None)
    pkg.pop("_meta_cancel_spike", None)
    for name, arr in list(pkg.items()):
        if isinstance(arr, np.ndarray):
            _assert_no_leak([name])

    print("[peg_v2] build v2 features…", flush=True)
    v2 = build_v2_features(bar, pkg)
    # merge package edges into feats for build_edges
    feats = dict(v2)
    feats["ms1_edge"] = pkg["ms1_edge"]
    feats["stretch_bp"] = pkg["stretch_bp"]
    feats["dry10"] = pkg["dry10"]
    feats["F3_FLOW"] = pkg["F3_FLOW"]
    e1, e2, flow = build_edges(feats)

    span_h = float(bar["span_h"])
    train_h = float(bar["ts"][split - 1] - bar["ts"][0]) / 3600.0
    oos_h = float(bar["ts"][-1] - bar["ts"][split]) / 3600.0
    print(f"[peg_v2] bars={n} span_h={span_h:.3f} train_h={train_h:.3f} oos_h={oos_h:.3f}", flush=True)

    avail = feature_availability()
    steps: Dict[str, Any] = {}
    for step, name in (
        (0, "Baseline_BBO_blind_repeg"),
        (1, "Step1_pfill_hyst_maxrepeg2_ttl5"),
        (2, "Step2_plus_wobi_l1_tension_micro"),
        (3, "Step3_plus_cushion_tip_thin"),
        (4, "Step4_plus_refill_invhazard_exit"),
    ):
        print(f"[peg_v2] run {name}…", flush=True)
        fl = flags_for_step(step)
        tr = run_m1(bar, e1, e2, flow, feats, 0, split, fl)
        oo = run_m1(bar, e1, e2, flow, feats, split, n, fl)
        steps[name] = {"step": step, "train": tr, "oos": oo}
        print(
            f"  OOS N={oo['N']} PF={oo['PF']} sum={oo['Net_sum_bp']} DD={oo['MaxDD_bp']} "
            f"Fill%={oo['Fill%']} repeg/f={oo['repeg_per_fill']} WF={oo['wf_pass']}/5 pulls={oo['pulls']}",
            flush=True,
        )

    payload = {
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
        },
        "feature_availability": avail,
        "steps": steps,
        "elapsed_s": round(time.time() - t0, 2),
        "note": "No ANCHOR_HOLD blind freeze; 1s bars lack LOB cancel/depth — proxies marked",
    }
    OUT_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    lines = [
        "# PEG_ALPHA v2 Stepwise Ablation (READ-ONLY)\n\n",
        f"- bars={n} span_h={span_h:.3f} train_h={train_h:.3f} oos_h={oos_h:.3f}\n",
        f"- WIRE=NO LIVE=OFF AUTO_APPLY=False ledger_append=False elapsed_s={payload['elapsed_s']}\n\n",
        "## Feature availability\n\n",
        "| # | Feature | Research 1s bars | Live stream |\n|---:|---|---|---|\n",
    ]
    for a in avail:
        lines.append(
            f"| {a['id']} | `{a['name']}` | {a['research_bars']} | {a['live_stream']} |\n"
        )
    lines.append("\n## OOS ablation\n\n")
    lines.append(
        "| Step | Fill% | N | WR% | PF | OOS_sum_bp | MaxDD_bp | Calmar | WF | repeg_per_fill | pulls |\n"
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|\n"
    )
    for name, block in steps.items():
        o = block["oos"]
        lines.append(
            f"| {name} | {o['Fill%']} | {o['N']} | {o['WR%']} | {o['PF']} | "
            f"{o['Net_sum_bp']} | {o['MaxDD_bp']} | {o['Calmar']} | {o['wf_pass']}/5 | "
            f"{o['repeg_per_fill']} | {o['pulls']} |\n"
        )
    OUT_MD.write_text("".join(lines), encoding="utf-8")
    print(f"[peg_v2] wrote {OUT_MD}", flush=True)
    print(f"[peg_v2] wrote {OUT_JSON}", flush=True)


if __name__ == "__main__":
    main()
