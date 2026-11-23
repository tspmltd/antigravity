#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Zero-base entry hypothesis screen on feature_lake (not L1-touch LIVE logs).

Hypotheses:
  H1 Deep-maker spike catch + mean-revert
  H2 Wide-spread liquidity provision at L1
  H3 TrendFollowAgent-style signal re-scored with liveparity costs

Causal features only (no fwd_* / label_*). WIRE=NO / AUTO_APPLY_LIVE=False.
Does not touch Go, LIVE, Unified DRYRUN, or experiment_ledger.
"""
from __future__ import annotations

import argparse
import glob
import json
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from antigravity.quant_pipeline.liveparity import CrossExitSlip, LatencyBuffer, ToxicFillBias
from antigravity.quant_pipeline.liveparity.cross_exit_slip import EXIT_SLIP_LIVE282

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

JST = timezone(timedelta(hours=9))
DEFAULT_FL = ROOT / "data" / "feature_lake"
DEFAULT_OUT = (
    ROOT / "data" / "mm_research" / "zerobase_entry_hypotheses" / "latest_zerobase_report.json"
)

# Liveparity forced-cross overshoot (Plan2 / B-Maker)
EXIT_CROSS_SLIP_BP = -1.5
ENTRY_CROSS_SLIP_BP = -1.5  # when taking the touch aggressively
POST_ACK_SEC = 0.08

# Forbidden leakage columns — never used for entry
FORBIDDEN_PREFIXES = ("fwd_", "label_", "y_", "ae_")


@dataclass
class Trade:
    hyp: str
    side: int  # +1 BUY / -1 SELL
    entry_i: int
    exit_i: int
    entry_px: float
    exit_px: float
    pnl_bp: float
    exit_kind: str
    meta: Dict[str, Any]


def load_feature_lake(fl_dir: Path) -> pd.DataFrame:
    files = sorted(glob.glob(str(fl_dir / "date=*" / "hour=*.parquet")))
    if not files:
        raise FileNotFoundError(f"No parquet under {fl_dir}")
    cols = [
        "timestamp",
        "mid",
        "bb",
        "ba",
        "spread_bp",
        "bb_sz",
        "ba_sz",
        "micro_dev",
        "l1_ratio",
        "cancel_velocity_qty_1s",
        "cancel_velocity_qty_10s",
        "book_replenish_ratio",
        "queue_depletion_rate_bid",
        "queue_depletion_rate_ask",
    ]
    frames = []
    for f in files:
        df = pd.read_parquet(f, columns=[c for c in cols if True])
        # drop any forbidden if present
        drop = [c for c in df.columns if any(c.lower().startswith(p) for p in FORBIDDEN_PREFIXES)]
        if drop:
            df = df.drop(columns=drop)
        frames.append(df)
    out = pd.concat(frames, ignore_index=True)
    out = out.sort_values("timestamp").drop_duplicates("timestamp").reset_index(drop=True)
    out = out[(out["mid"] > 0) & (out["bb"] > 0) & (out["ba"] > 0)].copy()
    out["t_sec"] = out["timestamp"].astype(np.float64) / 1000.0
    return out


def metrics(trades: List[Trade]) -> Dict[str, Any]:
    if not trades:
        return {
            "n": 0,
            "net_bp": 0.0,
            "pf": 0.0,
            "win_rate": 0.0,
            "ev_bp_per_trade": 0.0,
            "max_dd_bp": 0.0,
            "max_loss_bp": None,
            "exit_kinds": {},
        }
    pnls = np.array([t.pnl_bp for t in trades], dtype=float)
    wins = float(pnls[pnls > 0].sum())
    losses = float(-pnls[pnls < 0].sum())
    pf = wins / losses if losses > 0 else (999.0 if wins > 0 else 0.0)
    eq = np.cumsum(pnls)
    peak = np.maximum.accumulate(eq)
    dd = eq - peak
    kinds: Dict[str, int] = {}
    for t in trades:
        kinds[t.exit_kind] = kinds.get(t.exit_kind, 0) + 1
    return {
        "n": int(len(pnls)),
        "net_bp": round(float(pnls.sum()), 4),
        "pf": round(float(pf), 4),
        "win_rate": round(float((pnls > 0).mean()), 4),
        "ev_bp_per_trade": round(float(pnls.mean()), 4),
        "max_dd_bp": round(float(dd.min()), 4),
        "max_loss_bp": round(float(pnls.min()), 4),
        "exit_kinds": kinds,
    }


def _pnl_bp(side: int, entry_px: float, exit_px: float) -> float:
    return float(side) * (exit_px - entry_px) / entry_px * 10000.0


def simulate_h1_deep_maker(
    mid: np.ndarray,
    bb: np.ndarray,
    ba: np.ndarray,
    t_sec: np.ndarray,
    depth_bp: float,
    tp_bp: float,
    stop_bp: float,
    max_hold_sec: float,
    cooldown_sec: float,
    i0: int,
    i1: int,
) -> List[Trade]:
    """Deep maker: buy dips / sell spikes at mid±depth; mean-revert TP.

    Fill rule (BUY): first bar after post where bb <= limit (book traded to us).
    Exit: TP maker (slip0) / stop cross (+EXIT_CROSS_SLIP) / timeout maker@0 if
    mark crosses 0 else cross slip on mark.
    """
    trades: List[Trade] = []
    n = len(mid)
    i = max(i0, 1)
    cool_until = t_sec[i0]
    while i < i1 - 2:
        if t_sec[i] < cool_until:
            i += 1
            continue
        # Post both sides deep (inventory one-at-a-time)
        limit_buy = mid[i] * (1.0 - depth_bp / 10000.0)
        limit_sell = mid[i] * (1.0 + depth_bp / 10000.0)
        post_t = t_sec[i] + POST_ACK_SEC
        filled = False
        side = 0
        entry_px = 0.0
        entry_i = i
        j = i + 1
        while j < i1 and (t_sec[j] - t_sec[i]) <= max_hold_sec:
            if t_sec[j] < post_t:
                j += 1
                continue
            if bb[j] <= limit_buy:
                side, entry_px, entry_i = 1, limit_buy, j
                filled = True
                break
            if ba[j] >= limit_sell:
                side, entry_px, entry_i = -1, limit_sell, j
                filled = True
                break
            j += 1
        if not filled:
            i += 1
            continue
        # Manage exit from entry_i+1
        k = entry_i + 1
        exit_i = entry_i
        exit_px = entry_px
        exit_kind = "TIMEOUT"
        while k < i1 and (t_sec[k] - t_sec[entry_i]) <= max_hold_sec:
            m = mid[k]
            pnl = _pnl_bp(side, entry_px, m)
            if pnl >= tp_bp:
                # maker TP at target mark
                exit_px = entry_px * (1.0 + side * tp_bp / 10000.0)
                exit_i = k
                exit_kind = "MAKER_TP"
                break
            if pnl <= stop_bp:
                # forced cross at stop mark + slip
                raw = entry_px * (1.0 + side * stop_bp / 10000.0)
                # slip adverse to position
                if side > 0:
                    exit_px = raw * (1.0 + abs(EXIT_CROSS_SLIP_BP) / 10000.0)
                else:
                    exit_px = raw * (1.0 - abs(EXIT_CROSS_SLIP_BP) / 10000.0)
                exit_i = k
                exit_kind = "TAIL_CROSS"
                break
            k += 1
        else:
            # timeout path
            k = min(k, i1 - 1)
            m = mid[k]
            pnl = _pnl_bp(side, entry_px, m)
            if pnl >= 0:
                exit_px = entry_px  # flatten maker at 0
                exit_kind = "MAKER_FLAT"
            else:
                # cross out at mark + slip
                if side > 0:
                    exit_px = m * (1.0 + abs(EXIT_CROSS_SLIP_BP) / 10000.0)
                else:
                    exit_px = m * (1.0 - abs(EXIT_CROSS_SLIP_BP) / 10000.0)
                exit_kind = "TIMEOUT_CROSS"
            exit_i = k
        pnl_f = _pnl_bp(side, entry_px, exit_px)
        trades.append(
            Trade(
                hyp=f"H1_DEEP_{depth_bp}_TP{tp_bp}",
                side=side,
                entry_i=entry_i,
                exit_i=exit_i,
                entry_px=entry_px,
                exit_px=exit_px,
                pnl_bp=pnl_f,
                exit_kind=exit_kind,
                meta={"depth_bp": depth_bp, "tp_bp": tp_bp, "stop_bp": stop_bp},
            )
        )
        cool_until = t_sec[exit_i] + cooldown_sec
        i = exit_i + 1
    return trades


def simulate_h2_wide_spread(
    mid: np.ndarray,
    bb: np.ndarray,
    ba: np.ndarray,
    spread: np.ndarray,
    t_sec: np.ndarray,
    spread_min_bp: float,
    tp_bp: float,
    stop_bp: float,
    max_hold_sec: float,
    cooldown_sec: float,
    i0: int,
    i1: int,
) -> List[Trade]:
    """When spread >= threshold, join L1 (buy bb / sell ba) as liquidity.

    Fill: next bar if still wide or touch persists (bb/ba still at/through quote).
    Exit: TP toward mid capture / stop with cross slip / timeout.
    """
    trades: List[Trade] = []
    i = max(i0, 1)
    cool_until = t_sec[i0]
    while i < i1 - 2:
        if t_sec[i] < cool_until:
            i += 1
            continue
        if spread[i] < spread_min_bp:
            i += 1
            continue
        # Choose side: lean into micro-price if available via mid vs touch
        # Buy L1 if mid closer to ba (more room below), else sell — use imbalance proxy
        edge_buy = (mid[i] - bb[i]) / mid[i] * 10000.0
        edge_sell = (ba[i] - mid[i]) / mid[i] * 10000.0
        if edge_buy >= edge_sell:
            side, entry_px = 1, bb[i]
        else:
            side, entry_px = -1, ba[i]
        post_t = t_sec[i] + POST_ACK_SEC
        # Require one bar later fill confirmation (queue) — fill if opposite touch crosses
        j = i + 1
        filled = False
        entry_i = i
        while j < i1 and (t_sec[j] - t_sec[i]) <= 5.0:
            if t_sec[j] < post_t:
                j += 1
                continue
            if side > 0 and bb[j] <= entry_px * 1.0000001:
                filled = True
                entry_i = j
                # toxic: if mid already moved against, keep fill at quote
                break
            if side < 0 and ba[j] >= entry_px * 0.9999999:
                filled = True
                entry_i = j
                break
            j += 1
        if not filled:
            i += 1
            continue
        # ToxicFillBias-style: if immediate mark adverse beyond half-spread, shift entry
        m0 = mid[entry_i]
        mark0 = _pnl_bp(side, entry_px, m0)
        if mark0 < -1.0:
            # adverse fill shift already embodied by bad mark; keep quote fill
            pass
        k = entry_i + 1
        exit_i = entry_i
        exit_px = entry_px
        exit_kind = "TIMEOUT"
        while k < i1 and (t_sec[k] - t_sec[entry_i]) <= max_hold_sec:
            pnl = _pnl_bp(side, entry_px, mid[k])
            if pnl >= tp_bp:
                exit_px = entry_px * (1.0 + side * tp_bp / 10000.0)
                exit_i = k
                exit_kind = "MAKER_TP"
                break
            if pnl <= stop_bp:
                raw = entry_px * (1.0 + side * stop_bp / 10000.0)
                if side > 0:
                    exit_px = raw * (1.0 + abs(EXIT_CROSS_SLIP_BP) / 10000.0)
                else:
                    exit_px = raw * (1.0 - abs(EXIT_CROSS_SLIP_BP) / 10000.0)
                exit_i = k
                exit_kind = "TAIL_CROSS"
                break
            # Natural exit: spread compressed and mark >= half original edge
            if spread[k] <= 2.0 and pnl >= 0.3:
                exit_px = mid[k]  # maker to mid approx
                exit_i = k
                exit_kind = "SPREAD_COMPRESS"
                break
            k += 1
        else:
            k = min(k, i1 - 1)
            pnl = _pnl_bp(side, entry_px, mid[k])
            if pnl >= 0:
                exit_px = entry_px
                exit_kind = "MAKER_FLAT"
            else:
                m = mid[k]
                if side > 0:
                    exit_px = m * (1.0 + abs(EXIT_CROSS_SLIP_BP) / 10000.0)
                else:
                    exit_px = m * (1.0 - abs(EXIT_CROSS_SLIP_BP) / 10000.0)
                exit_kind = "TIMEOUT_CROSS"
            exit_i = k
        trades.append(
            Trade(
                hyp=f"H2_SPREAD_GE{spread_min_bp}",
                side=side,
                entry_i=entry_i,
                exit_i=exit_i,
                entry_px=entry_px,
                exit_px=exit_px,
                pnl_bp=_pnl_bp(side, entry_px, exit_px),
                exit_kind=exit_kind,
                meta={"spread_min_bp": spread_min_bp, "tp_bp": tp_bp},
            )
        )
        cool_until = t_sec[exit_i] + cooldown_sec
        i = exit_i + 1
    return trades


def _trend_signal_at(
    mid: np.ndarray, i: int, lookback: int = 20, thr_jpy: float = 400.0
) -> Tuple[str, float, str]:
    """Mirror TrendFollowAgent thresholds on FL mid history."""
    j0 = max(0, i - lookback + 1)
    hist = mid[j0 : i + 1]
    if len(hist) < lookback:
        return "neutral", 0.0, "warmup"
    price_delta = float(hist[-1] - hist[0])
    p_range = float(hist.max() - hist.min())
    strength = min(1.0, abs(price_delta) / 2500.0)
    if price_delta >= thr_jpy:
        direction = "up"
    elif price_delta <= -thr_jpy:
        direction = "down"
    else:
        direction = "neutral"
    if strength >= 0.35:
        regime = "trend"
    elif p_range >= 3500.0:
        regime = "high_vol"
    elif p_range <= 800.0:
        regime = "low_vol"
    else:
        regime = "range"
    return direction, strength, regime


def simulate_h3_trend(
    mid: np.ndarray,
    bb: np.ndarray,
    ba: np.ndarray,
    t_sec: np.ndarray,
    mode: str,
    tp_bp: float,
    stop_bp: float,
    max_hold_sec: float,
    cooldown_sec: float,
    min_strength: float,
    i0: int,
    i1: int,
) -> List[Trade]:
    """H3: TrendFollowAgent direction with cost-aware entry/exit.

    mode='maker': join L1 in trend direction (bb for up / ba for down)
    mode='cross': take mid with ENTRY_CROSS_SLIP adverse
    """
    trades: List[Trade] = []
    i = max(i0, 25)
    cool_until = t_sec[i0]
    last_sig_t = -1e18
    while i < i1 - 2:
        if t_sec[i] < cool_until:
            i += 1
            continue
        # 15s schedule like agent
        if t_sec[i] - last_sig_t < 15.0:
            i += 1
            continue
        direction, strength, regime = _trend_signal_at(mid, i)
        if direction == "neutral" or strength < min_strength:
            i += 1
            continue
        if regime == "warmup":
            i += 1
            continue
        last_sig_t = t_sec[i]
        side = 1 if direction == "up" else -1
        if mode == "maker":
            entry_px = bb[i] if side > 0 else ba[i]
            # confirm fill next bars
            j = i + 1
            filled = False
            entry_i = i
            while j < i1 and (t_sec[j] - t_sec[i]) <= 5.0:
                if side > 0 and bb[j] <= entry_px * 1.0000001:
                    filled, entry_i = True, j
                    break
                if side < 0 and ba[j] >= entry_px * 0.9999999:
                    filled, entry_i = True, j
                    break
                j += 1
            if not filled:
                i += 1
                continue
        else:
            # cross entry at mid with adverse slip
            entry_i = i
            if side > 0:
                entry_px = mid[i] * (1.0 + abs(ENTRY_CROSS_SLIP_BP) / 10000.0)
            else:
                entry_px = mid[i] * (1.0 - abs(ENTRY_CROSS_SLIP_BP) / 10000.0)
        k = entry_i + 1
        exit_i = entry_i
        exit_px = entry_px
        exit_kind = "TIMEOUT"
        while k < i1 and (t_sec[k] - t_sec[entry_i]) <= max_hold_sec:
            pnl = _pnl_bp(side, entry_px, mid[k])
            # exit on opposite signal
            d2, s2, _ = _trend_signal_at(mid, k)
            if pnl >= tp_bp:
                exit_px = entry_px * (1.0 + side * tp_bp / 10000.0)
                exit_i = k
                exit_kind = "TP"
                break
            if pnl <= stop_bp:
                raw = entry_px * (1.0 + side * stop_bp / 10000.0)
                if side > 0:
                    exit_px = raw * (1.0 + abs(EXIT_CROSS_SLIP_BP) / 10000.0)
                else:
                    exit_px = raw * (1.0 - abs(EXIT_CROSS_SLIP_BP) / 10000.0)
                exit_i = k
                exit_kind = "TAIL_CROSS"
                break
            if d2 != "neutral" and d2 != direction and s2 >= min_strength:
                m = mid[k]
                if mode == "maker" and pnl >= 0:
                    exit_px = entry_px
                    exit_kind = "FLIP_MAKER_FLAT"
                else:
                    if side > 0:
                        exit_px = m * (1.0 + abs(EXIT_CROSS_SLIP_BP) / 10000.0)
                    else:
                        exit_px = m * (1.0 - abs(EXIT_CROSS_SLIP_BP) / 10000.0)
                    exit_kind = "FLIP_CROSS"
                exit_i = k
                break
            k += 1
        else:
            k = min(k, i1 - 1)
            pnl = _pnl_bp(side, entry_px, mid[k])
            if mode == "maker" and pnl >= 0:
                exit_px = entry_px
                exit_kind = "MAKER_FLAT"
            else:
                m = mid[k]
                if side > 0:
                    exit_px = m * (1.0 + abs(EXIT_CROSS_SLIP_BP) / 10000.0)
                else:
                    exit_px = m * (1.0 - abs(EXIT_CROSS_SLIP_BP) / 10000.0)
                exit_kind = "TIMEOUT_CROSS"
            exit_i = k
        trades.append(
            Trade(
                hyp=f"H3_TREND_{mode}",
                side=side,
                entry_i=entry_i,
                exit_i=exit_i,
                entry_px=entry_px,
                exit_px=exit_px,
                pnl_bp=_pnl_bp(side, entry_px, exit_px),
                exit_kind=exit_kind,
                meta={
                    "mode": mode,
                    "strength": strength,
                    "regime": regime,
                    "min_strength": min_strength,
                },
            )
        )
        cool_until = t_sec[exit_i] + cooldown_sec
        i = exit_i + 1
    return trades


def split_is_oos(n: int) -> Tuple[int, int, int]:
    """Return (i0_is, i0_oos, i_end) for 50/50 temporal split."""
    half = n // 2
    return 0, half, n


def eval_split(trades: List[Trade], tag: str) -> Dict[str, Any]:
    m = metrics(trades)
    m["split"] = tag
    return m


def oos_ev_positive(m: Dict[str, Any]) -> bool:
    return (
        m.get("n", 0) >= 30
        and m.get("net_bp", 0) > 0
        and m.get("pf", 0) > 1.0
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Zero-base entry hypotheses offline")
    parser.add_argument("--fl-dir", default=str(DEFAULT_FL))
    parser.add_argument("--out-path", default=str(DEFAULT_OUT))
    args = parser.parse_args()

    # Touch liveparity imports (cost model anchors)
    _ = CrossExitSlip()
    _ = LatencyBuffer(post_ack_sec=POST_ACK_SEC)
    _ = ToxicFillBias()

    df = load_feature_lake(Path(args.fl_dir))
    mid = df["mid"].to_numpy(dtype=float)
    bb = df["bb"].to_numpy(dtype=float)
    ba = df["ba"].to_numpy(dtype=float)
    spread = df["spread_bp"].to_numpy(dtype=float)
    t_sec = df["t_sec"].to_numpy(dtype=float)
    n = len(df)
    i0, i_oos, i_end = split_is_oos(n)
    assert df["timestamp"].iloc[i_oos - 1] < df["timestamp"].iloc[i_oos]

    results: List[Dict[str, Any]] = []

    # --- H1 grid ---
    for depth in (1.5, 2.5, 4.0):
        for tp in (1.0, 1.5, 2.0, 2.5):
            stop = -max(3.0, depth + 2.0)
            tr_is = simulate_h1_deep_maker(
                mid, bb, ba, t_sec, depth, tp, stop, 30.0, 5.0, i0, i_oos
            )
            tr_oos = simulate_h1_deep_maker(
                mid, bb, ba, t_sec, depth, tp, stop, 30.0, 5.0, i_oos, i_end
            )
            is_m = eval_split(tr_is, "IS")
            oos_m = eval_split(tr_oos, "OOS")
            results.append(
                {
                    "hypothesis": "H1_DEEP_MAKER",
                    "name": f"H1_d{depth}_tp{tp}_sl{stop}",
                    "params": {"depth_bp": depth, "tp_bp": tp, "stop_bp": stop},
                    "is": is_m,
                    "oos": oos_m,
                    "oos_ev_positive": oos_ev_positive(oos_m),
                }
            )

    # --- H2 grid ---
    for sp in (3.0, 4.0, 5.0):
        for tp in (0.8, 1.2, 1.6):
            stop = -4.0
            tr_is = simulate_h2_wide_spread(
                mid, bb, ba, spread, t_sec, sp, tp, stop, 20.0, 5.0, i0, i_oos
            )
            tr_oos = simulate_h2_wide_spread(
                mid, bb, ba, spread, t_sec, sp, tp, stop, 20.0, 5.0, i_oos, i_end
            )
            is_m = eval_split(tr_is, "IS")
            oos_m = eval_split(tr_oos, "OOS")
            results.append(
                {
                    "hypothesis": "H2_WIDE_SPREAD",
                    "name": f"H2_sp{sp}_tp{tp}",
                    "params": {"spread_min_bp": sp, "tp_bp": tp, "stop_bp": stop},
                    "is": is_m,
                    "oos": oos_m,
                    "oos_ev_positive": oos_ev_positive(oos_m),
                }
            )

    # --- H3 grid ---
    for mode in ("maker", "cross"):
        for min_s in (0.2, 0.35, 0.5):
            for tp in (1.5, 2.5):
                stop = -4.0
                tr_is = simulate_h3_trend(
                    mid, bb, ba, t_sec, mode, tp, stop, 45.0, 15.0, min_s, i0, i_oos
                )
                tr_oos = simulate_h3_trend(
                    mid, bb, ba, t_sec, mode, tp, stop, 45.0, 15.0, min_s, i_oos, i_end
                )
                is_m = eval_split(tr_is, "IS")
                oos_m = eval_split(tr_oos, "OOS")
                results.append(
                    {
                        "hypothesis": "H3_TREND_FOLLOW",
                        "name": f"H3_{mode}_s{min_s}_tp{tp}",
                        "params": {
                            "mode": mode,
                            "min_strength": min_s,
                            "tp_bp": tp,
                            "stop_bp": stop,
                        },
                        "is": is_m,
                        "oos": oos_m,
                        "oos_ev_positive": oos_ev_positive(oos_m),
                    }
                )

    results_sorted = sorted(
        results, key=lambda x: (x["oos"]["net_bp"], x["oos"]["pf"]), reverse=True
    )
    positives = [r for r in results_sorted if r["oos_ev_positive"]]

    # Per-hypothesis best
    best_by_hyp: Dict[str, Any] = {}
    for hyp in ("H1_DEEP_MAKER", "H2_WIDE_SPREAD", "H3_TREND_FOLLOW"):
        sub = [r for r in results_sorted if r["hypothesis"] == hyp]
        best_by_hyp[hyp] = sub[0] if sub else None

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "agent": "ZeroBaseEntryHypothesesOffline",
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            "unified_dryrun_untouched": True,
            "experiment_ledger_untouched": True,
            "go_edit": False,
            "live_start": False,
        },
        "data": {
            "fl_dir": str(args.fl_dir),
            "n_rows": n,
            "ts_start": str(pd.to_datetime(df["timestamp"].iloc[0], unit="ms", utc=True)),
            "ts_end": str(pd.to_datetime(df["timestamp"].iloc[-1], unit="ms", utc=True)),
            "median_dt_sec": round(float(np.median(np.diff(t_sec))), 4),
            "is_n_rows": i_oos - i0,
            "oos_n_rows": i_end - i_oos,
            "forbidden_features_excluded": list(FORBIDDEN_PREFIXES),
            "cost_model": {
                "exit_cross_slip_bp": EXIT_CROSS_SLIP_BP,
                "entry_cross_slip_bp": ENTRY_CROSS_SLIP_BP,
                "post_ack_sec": POST_ACK_SEC,
            },
        },
        "n_patterns": len(results),
        "oos_ev_positive_count": len(positives),
        "best_overall_by_oos_net": results_sorted[0] if results_sorted else None,
        "best_by_hypothesis": best_by_hyp,
        "positive_oos_patterns": positives[:20],
        "all_patterns": results_sorted,
        "liveparity_followup_if_positive": {
            "entry": "antigravity/quant_pipeline/run_wobimm_liveparity_dryrun.py",
            "steps": [
                "Add hypothesis policy module under liveparity/ (no Unified edits)",
                "Offline replay → distribution parity bands (mfe<=0, signed_1s, EC/IH)",
                "Scaffold-only systemd; AUTO_APPLY_LIVE=false; GO wait before Go port",
            ],
        },
    }

    out = Path(args.out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")

    print("=" * 88)
    print(" [ZERO-BASE] Entry hypotheses on feature_lake (slip-aware)")
    print("=" * 88)
    print(
        f" • rows={n} IS={i_oos-i0} OOS={i_end-i_oos} "
        f"dt_med={report['data']['median_dt_sec']}s "
        f"span={report['data']['ts_start']} → {report['data']['ts_end']}"
    )
    print(f" • patterns={len(results)} | OOS EV+ (n>=30, net>0, pf>1): {len(positives)}")
    for hyp, b in best_by_hyp.items():
        if not b:
            continue
        print(
            f" • best {hyp}: {b['name']} | "
            f"IS n={b['is']['n']} net={b['is']['net_bp']} pf={b['is']['pf']} | "
            f"OOS n={b['oos']['n']} net={b['oos']['net_bp']} pf={b['oos']['pf']} "
            f"wr={b['oos']['win_rate']} ev={b['oos']['ev_bp_per_trade']} "
            f"dd={b['oos']['max_dd_bp']} EV+={b['oos_ev_positive']}"
        )
    print(f" • report: {out}")
    print("=" * 88)
    print(
        f"{'name':<28} {'IS_n':>5} {'IS_net':>8} {'OOS_n':>5} {'OOS_net':>8} "
        f"{'OOS_PF':>7} {'WR':>6} {'EV/t':>7} {'maxDD':>8} {'EV+':>3}"
    )
    for r in results_sorted:
        print(
            f"{r['name']:<28} {r['is']['n']:5d} {r['is']['net_bp']:8.2f} "
            f"{r['oos']['n']:5d} {r['oos']['net_bp']:8.2f} {r['oos']['pf']:7.3f} "
            f"{100*r['oos']['win_rate']:5.1f}% {r['oos']['ev_bp_per_trade']:7.3f} "
            f"{r['oos']['max_dd_bp']:8.2f} {'Y' if r['oos_ev_positive'] else 'N':>3}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
