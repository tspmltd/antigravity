# -*- coding: utf-8 -*-
"""Causal tape primitives shared by auto feature specs (computed once per chunk).

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

from typing import Dict

import numpy as np

from scripts.research.tape_feature_lab.features._util import (
    flow_imbalance,
    rolling_mean,
    rolling_std,
    rolling_sum,
)
from scripts.research.tape_feature_lab.loaders import WHALE_SIZE_BTC, TapeChunk

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

# 200ms ticks
W_1S = 5
W_3S = 15
W_10S = 50
W_60S = 300
W_1M = 300
BAR_1M = W_1M


def _opt(chunk: TapeChunk, name: str) -> np.ndarray:
    v = getattr(chunk, name, None)
    if v is None:
        return np.zeros(chunk.n, dtype=np.float64)
    return np.asarray(v, dtype=np.float64)


def _rsi_from_mid(mid: np.ndarray, n_bars: int = 6) -> np.ndarray:
    """Causal RSI on 1m closes, forward-filled onto ticks. Idle NaN until ready."""
    n = len(mid)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < BAR_1M * (n_bars + 1):
        return out
    ends = np.arange(BAR_1M - 1, n, BAR_1M, dtype=np.int64)
    closes = mid[ends]
    deltas = np.diff(closes, prepend=closes[0])
    gains = np.where(deltas > 0, deltas, 0.0)
    losses = np.where(deltas < 0, -deltas, 0.0)
    # Wilder-ish SMA over n_bars on bar series
    rsi_bars = np.full(len(closes), np.nan, dtype=np.float64)
    for i in range(n_bars, len(closes)):
        g = float(np.mean(gains[i - n_bars + 1 : i + 1]))
        l = float(np.mean(losses[i - n_bars + 1 : i + 1]))
        if l < 1e-12:
            rsi_bars[i] = 100.0 if g > 0 else 50.0
        else:
            rs = g / l
            rsi_bars[i] = 100.0 - (100.0 / (1.0 + rs))
    for j, e in enumerate(ends):
        if not np.isfinite(rsi_bars[j]):
            continue
        nxt = int(ends[j + 1]) if j + 1 < len(ends) else n
        out[e:nxt] = rsi_bars[j]
    return out


def _bb_z_from_mid(mid: np.ndarray, n_bars: int = 20) -> np.ndarray:
    """Bollinger z = (close - SMA) / STD on 1m closes, ffilled to ticks."""
    n = len(mid)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < BAR_1M * (n_bars + 1):
        return out
    ends = np.arange(BAR_1M - 1, n, BAR_1M, dtype=np.int64)
    closes = mid[ends]
    z_bars = np.full(len(closes), np.nan, dtype=np.float64)
    for i in range(n_bars - 1, len(closes)):
        w = closes[i - n_bars + 1 : i + 1]
        mu = float(np.mean(w))
        sd = float(np.std(w))
        if sd < 1e-12:
            z_bars[i] = 0.0
        else:
            z_bars[i] = (closes[i] - mu) / sd
    for j, e in enumerate(ends):
        if not np.isfinite(z_bars[j]):
            continue
        nxt = int(ends[j + 1]) if j + 1 < len(ends) else n
        out[e:nxt] = z_bars[j]
    return out


def _vwap_dev_bp(chunk: TapeChunk, win: int = W_1M) -> np.ndarray:
    notional = _opt(chunk, "print_notional")
    qty = chunk.print_buy_qty + chunk.print_sell_qty
    # fallback notional ≈ mid * qty when missing
    if float(np.nanmax(np.abs(notional))) < 1e-12:
        notional = chunk.mid * qty
    sum_n = rolling_sum(notional, win)
    sum_q = rolling_sum(qty, win)
    vwap = np.full(chunk.n, np.nan, dtype=np.float64)
    np.divide(sum_n, sum_q, out=vwap, where=sum_q > 1e-12)
    out = np.full(chunk.n, np.nan, dtype=np.float64)
    m = chunk.mid
    ok = np.isfinite(vwap) & (m > 0) & np.isfinite(m)
    out[ok] = (m[ok] - vwap[ok]) / m[ok] * 1e4
    return out


def compute_primitives(chunk: TapeChunk) -> Dict[str, np.ndarray]:
    """Return causal primitive arrays keyed for ComboSpec materialization."""
    n = chunk.n
    buy_q = np.asarray(chunk.print_buy_qty, dtype=np.float64)
    sell_q = np.asarray(chunk.print_sell_qty, dtype=np.float64)
    buy_n = np.asarray(chunk.print_buy_n, dtype=np.float64)
    sell_n = np.asarray(chunk.print_sell_n, dtype=np.float64)
    whale_buy = _opt(chunk, "whale_buy_qty")
    whale_sell = _opt(chunk, "whale_sell_qty")
    # if whale arrays absent, approximate from size floor via buy/sell only as zeros
    if float(np.nanmax(whale_buy + whale_sell)) < 1e-15:
        # keep zeros; WHALE_SIZE_BTC documented for plugins that use prints list
        _ = WHALE_SIZE_BTC

    depth_bid = np.asarray(chunk.bid_depth5, dtype=np.float64)
    depth_ask = np.asarray(chunk.ask_depth5, dtype=np.float64)
    depth_imb = np.zeros(n, dtype=np.float64)
    tot_d = depth_bid + depth_ask
    np.divide(depth_bid - depth_ask, tot_d, out=depth_imb, where=tot_d > 1e-12)

    # depth change over 10s (causal: current - value at t-win)
    def _delta(x: np.ndarray, win: int) -> np.ndarray:
        out = np.full(n, np.nan, dtype=np.float64)
        if n > win:
            out[win:] = x[win:] - x[:-win]
        return out

    mid = np.asarray(chunk.mid, dtype=np.float64)
    logret = np.zeros(n, dtype=np.float64)
    if n > 1:
        prev = np.maximum(mid[:-1], 1e-12)
        logret[1:] = np.log(np.maximum(mid[1:], 1e-12) / prev)
    rvol_60s = rolling_std(logret, W_60S) * np.sqrt(W_60S)

    # JST hour sine/cosine from wall_ms (causal — wall clock of current row)
    wall = np.asarray(chunk.wall_ms, dtype=np.float64)
    # JST = UTC+9
    hour_frac = ((wall / 1000.0) + 9 * 3600.0) / 3600.0 % 24.0
    hour_sin = np.sin(2.0 * np.pi * hour_frac / 24.0)
    hour_cos = np.cos(2.0 * np.pi * hour_frac / 24.0)

    bb_sz = np.asarray(chunk.bb_sz, dtype=np.float64)
    ba_sz = np.asarray(chunk.ba_sz, dtype=np.float64)
    l1_skew = np.zeros(n, dtype=np.float64)
    l1_tot = bb_sz + ba_sz
    np.divide(bb_sz - ba_sz, l1_tot, out=l1_skew, where=l1_tot > 1e-12)

    prims: Dict[str, np.ndarray] = {
        # flow family
        "flow_imb_1s": flow_imbalance(buy_q, sell_q, W_1S),
        "flow_imb_3s": flow_imbalance(buy_q, sell_q, W_3S),
        "flow_imb_10s": flow_imbalance(buy_q, sell_q, W_10S),
        "flow_imb_60s": flow_imbalance(buy_q, sell_q, W_60S),
        "print_rate_10s": rolling_sum(buy_n + sell_n, W_10S),
        "whale_imb_60s": flow_imbalance(whale_buy, whale_sell, W_60S),
        # vwap family
        "vwap_dev_1m": _vwap_dev_bp(chunk, W_1M),
        # vol / bb / rsi family
        "rvol_60s": rvol_60s,
        "bb_z": _bb_z_from_mid(mid),
        "rsi": _rsi_from_mid(mid),
        # book family
        "depth_imb5": depth_imb,
        "depth_bid_d10s": _delta(depth_bid, W_10S),
        "depth_ask_d10s": _delta(depth_ask, W_10S),
        "l1_skew": l1_skew,
        # spread family
        "spread_bp": np.asarray(chunk.spread_bp, dtype=np.float64),
        "micro_skew_bp": np.asarray(chunk.micro_skew_bp, dtype=np.float64),
        # time family
        "hour_sin": hour_sin,
        "hour_cos": hour_cos,
        # mid retained for leak tests / materialize helpers
        "mid": mid,
    }
    for k, v in prims.items():
        if len(v) != n:
            raise ValueError(f"primitive {k} len {len(v)} != chunk.n {n}")
    return prims


# Family category for each primitive key (heterogeneous combo enforcement)
PRIM_FAMILY: Dict[str, str] = {
    "flow_imb_1s": "flow",
    "flow_imb_3s": "flow",
    "flow_imb_10s": "flow",
    "flow_imb_60s": "flow",
    "print_rate_10s": "flow",
    "whale_imb_60s": "flow",
    "vwap_dev_1m": "vwap",
    "rvol_60s": "vol",
    "bb_z": "vol",
    "rsi": "vol",
    "depth_imb5": "book",
    "depth_bid_d10s": "book",
    "depth_ask_d10s": "book",
    "l1_skew": "book",
    "spread_bp": "spread",
    "micro_skew_bp": "spread",
    "hour_sin": "time",
    "hour_cos": "time",
}

__all__ = ["compute_primitives", "PRIM_FAMILY", "WIRE", "ENFORCE", "LIVE", "AUTO_APPLY_LIVE"]
