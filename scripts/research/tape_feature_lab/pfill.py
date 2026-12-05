# -*- coding: utf-8 -*-
"""Causal maker P_fill + exit re-peg helpers (BT-identical).

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False

Formula (no future leak):
  P_fill = clip((1 - exp(-(opp_vel * rem_ttl) / need)) * exp(-2 * ticks_off), 0, 1)
  need = queue_left + own_left
  ticks_off = BBO distance in ticks (BUY: bb-quote; SELL: quote-ba)
  opp_vel = opposing print BTC/s over lookback (default 20s)

Exit re-peg (BT-stable): scope=exit_only, θ=0.50, CD=2.5s.
Exit rem_ttl = horizon remaining (NOT entry qh=60s).
"""
from __future__ import annotations

import math
from typing import Tuple

import numpy as np

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

# BT-stable defaults (pfill_repeg_bt_latest.json best_stable)
PFILL_THETA = 0.50
REPEG_COOLDOWN_S = 2.5
VEL_LOOKBACK_S = 20.0
OFF_BBO_DECAY = 2.0
TICK_JPY = 1.0


def estimate_p_fill(
    *,
    side: str,
    quote_px: float,
    bb: float,
    ba: float,
    queue_left: float,
    own_left: float,
    opp_vel: float,
    rem_ttl_s: float,
) -> float:
    """Causal fill probability in [0, 1]. Off-BBO decays P_fill. No future inputs."""
    if quote_px <= 0 or rem_ttl_s <= 0:
        return 0.0
    if side == "BUY":
        ticks_off = max(0.0, (float(bb) - float(quote_px)) / TICK_JPY)
    else:
        ticks_off = max(0.0, (float(quote_px) - float(ba)) / TICK_JPY)
    need = max(float(queue_left), 0.0) + max(float(own_left), 0.0)
    if need <= 1e-12:
        p_at = 1.0
    elif float(opp_vel) <= 1e-12:
        p_at = 0.0
    else:
        lam = (float(opp_vel) * float(rem_ttl_s)) / need
        p_at = 1.0 - math.exp(-lam)
    p = p_at * math.exp(-OFF_BBO_DECAY * ticks_off)
    if not math.isfinite(p):
        return 0.0
    return float(min(1.0, max(0.0, p)))


def should_exit_pfill_repeg(
    p_fill: float,
    *,
    now: float,
    last_repeg_t: float,
    theta: float = PFILL_THETA,
    cooldown_s: float = REPEG_COOLDOWN_S,
) -> bool:
    """True when exit quote should cancel→rejoin BBO queue tail."""
    if (float(now) - float(last_repeg_t)) < float(cooldown_s):
        return False
    return float(p_fill) < float(theta)


def opp_velocity_series(
    t_sec: np.ndarray,
    print_buy_qty: np.ndarray,
    print_sell_qty: np.ndarray,
    *,
    lookback_s: float = VEL_LOOKBACK_S,
) -> Tuple[np.ndarray, np.ndarray]:
    """Causal opposing print velocity (BTC/s).

    vel_buy: SELL-print rate (hits BUY maker).
    vel_sell: BUY-print rate (hits SELL maker).
    Uses only past+present via searchsorted on wall times.
    """
    t = np.asarray(t_sec, dtype=np.float64)
    buy_c = np.cumsum(np.asarray(print_buy_qty, dtype=np.float64))
    sell_c = np.cumsum(np.asarray(print_sell_qty, dtype=np.float64))
    j = np.searchsorted(t, t - float(lookback_s), side="left")
    prev_sell = np.concatenate(([0.0], sell_c[:-1]))
    prev_buy = np.concatenate(([0.0], buy_c[:-1]))
    sell_sum = sell_c - prev_sell[j]
    buy_sum = buy_c - prev_buy[j]
    dt = np.maximum(t - t[j], 1e-6)
    vel_buy = sell_sum / dt
    vel_sell = buy_sum / dt
    return vel_buy.astype(np.float64), vel_sell.astype(np.float64)


def assert_pfill_causal_mask_invariant(
    t_sec: np.ndarray,
    print_buy_qty: np.ndarray,
    print_sell_qty: np.ndarray,
    *,
    probe_i: int,
    lookback_s: float = VEL_LOOKBACK_S,
) -> None:
    """Values at probe_i must be unchanged when future prints are zeroed."""
    n = int(t_sec.shape[0])
    if n < 3:
        return
    i = int(min(max(probe_i, 0), n - 1))
    vb0, vs0 = opp_velocity_series(
        t_sec, print_buy_qty, print_sell_qty, lookback_s=lookback_s
    )
    buy_m = np.asarray(print_buy_qty, dtype=np.float64).copy()
    sell_m = np.asarray(print_sell_qty, dtype=np.float64).copy()
    if i + 1 < n:
        buy_m[i + 1 :] = 0.0
        sell_m[i + 1 :] = 0.0
    vb1, vs1 = opp_velocity_series(t_sec, buy_m, sell_m, lookback_s=lookback_s)
    if not np.isclose(vb0[i], vb1[i], rtol=0.0, atol=1e-12):
        raise AssertionError(
            f"pfill vel_buy leak at i={i}: {vb0[i]} vs masked {vb1[i]}"
        )
    if not np.isclose(vs0[i], vs1[i], rtol=0.0, atol=1e-12):
        raise AssertionError(
            f"pfill vel_sell leak at i={i}: {vs0[i]} vs masked {vs1[i]}"
        )
