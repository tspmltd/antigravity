# -*- coding: utf-8 -*-
"""Shared rolling helpers for feature plugins (no registry imports)."""
from __future__ import annotations

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False


import numpy as np


def rolling_sum(x: np.ndarray, win: int) -> np.ndarray:
    n = len(x)
    out = np.full(n, np.nan, dtype=np.float64)
    if win <= 0 or n == 0:
        return out
    x0 = np.nan_to_num(np.asarray(x, dtype=np.float64), nan=0.0)
    c = np.cumsum(x0, dtype=np.float64)
    out[win - 1 :] = c[win - 1 :] - np.concatenate(([0.0], c[:-win]))
    return out


def rolling_std(x: np.ndarray, win: int) -> np.ndarray:
    """Population std over causal window (ddof=0), NaN until window filled."""
    n = len(x)
    out = np.full(n, np.nan, dtype=np.float64)
    if win <= 1 or n == 0:
        return out
    x0 = np.nan_to_num(np.asarray(x, dtype=np.float64), nan=0.0)
    c1 = np.cumsum(x0, dtype=np.float64)
    c2 = np.cumsum(x0 * x0, dtype=np.float64)
    sum1 = c1[win - 1 :] - np.concatenate(([0.0], c1[:-win]))
    sum2 = c2[win - 1 :] - np.concatenate(([0.0], c2[:-win]))
    mean = sum1 / float(win)
    var = np.maximum(sum2 / float(win) - mean * mean, 0.0)
    out[win - 1 :] = np.sqrt(var)
    return out


def rolling_mean(x: np.ndarray, win: int) -> np.ndarray:
    n = len(x)
    out = np.full(n, np.nan, dtype=np.float64)
    if win <= 0 or n == 0:
        return out
    s = rolling_sum(x, win)
    out[win - 1 :] = s[win - 1 :] / float(win)
    return out


def rolling_max(x: np.ndarray, win: int) -> np.ndarray:
    """Causal rolling max (inclusive of current bar). NaN until window filled."""
    n = len(x)
    out = np.full(n, np.nan, dtype=np.float64)
    if win <= 0 or n == 0:
        return out
    x0 = np.asarray(x, dtype=np.float64)
    if n < win:
        return out
    from numpy.lib.stride_tricks import sliding_window_view

    sw = sliding_window_view(x0, win)
    out[win - 1 :] = np.nanmax(sw, axis=1)
    return out


def rolling_min(x: np.ndarray, win: int) -> np.ndarray:
    """Causal rolling min (inclusive of current bar). NaN until window filled."""
    n = len(x)
    out = np.full(n, np.nan, dtype=np.float64)
    if win <= 0 or n == 0:
        return out
    x0 = np.asarray(x, dtype=np.float64)
    if n < win:
        return out
    from numpy.lib.stride_tricks import sliding_window_view

    sw = sliding_window_view(x0, win)
    out[win - 1 :] = np.nanmin(sw, axis=1)
    return out


def prior_window_max(x: np.ndarray, win: int) -> np.ndarray:
    """max(x[i-win:i]) — excludes current; NaN until i>=win."""
    n = len(x)
    out = np.full(n, np.nan, dtype=np.float64)
    if win <= 0 or n <= win:
        return out
    # rolling_max inclusive on shifted series: max of last `win` ending at i-1
    rm = rolling_max(x, win)
    out[win:] = rm[win - 1 : -1]
    return out


def prior_window_min(x: np.ndarray, win: int) -> np.ndarray:
    n = len(x)
    out = np.full(n, np.nan, dtype=np.float64)
    if win <= 0 or n <= win:
        return out
    rm = rolling_min(x, win)
    out[win:] = rm[win - 1 : -1]
    return out


def apply_event_cooldown(
    raw: np.ndarray,
    wall_ms: np.ndarray,
    cooldown_s: float,
) -> np.ndarray:
    """Keep first non-zero finite fire; suppress until cooldown_s by wall time.

    Unreached / cooldown ticks → 0.0 (not NaN) so Stage1 sign() stays quiet.
    """
    n = len(raw)
    out = np.zeros(n, dtype=np.float64)
    if n == 0:
        return out
    last_fire_ms = -1.0e30
    cd_ms = float(cooldown_s) * 1000.0
    raw0 = np.asarray(raw, dtype=np.float64)
    t = np.asarray(wall_ms, dtype=np.float64)
    for i in range(n):
        v = raw0[i]
        if not np.isfinite(v) or v == 0.0:
            continue
        ti = float(t[i])
        if ti - last_fire_ms < cd_ms:
            continue
        out[i] = float(v)
        last_fire_ms = ti
    return out


def flow_imbalance(buy: np.ndarray, sell: np.ndarray, win: int) -> np.ndarray:
    b = rolling_sum(buy, win)
    s = rolling_sum(sell, win)
    tot = b + s
    out = np.zeros(len(buy), dtype=np.float64)
    np.divide(b - s, tot, out=out, where=tot > 1e-12)
    return out
