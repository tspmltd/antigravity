#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Route 3 — Volatility-Scaled Deep Maker MM under Promotion Gate v2.

READ-ONLY. Same 153.5h tape / Train 60% / OOS 40% / 5 chronological folds.
exec_model = HONEST_MAKER (strict trade-through + 1s cancel latency).
Writes: data/research/signal_interaction/deep_vol_mm_v2_bt.{md,json}
Does NOT touch experiment_ledger / LIVE / feeder / shadow.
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

from scripts.research.factor_decomposition_bt import TRAIN_FRAC  # noqa: E402
from scripts.research.governance_v2_gates import (  # noqa: E402
    evaluate_v2_gates,
)
from scripts.research.hybrid_taker_maker_bt import load_bars  # noqa: E402

OUT_DIR = ROOT / "data" / "research" / "signal_interaction"
OUT_MD = OUT_DIR / "deep_vol_mm_v2_bt.md"
OUT_JSON = OUT_DIR / "deep_vol_mm_v2_bt.json"

N_FOLDS = 5
EXEC_MODEL = "HONEST_MAKER"
CTAKER = 1.25
CTAKER_SENS = 1.50
LATENCY_BARS = 1  # ~1s proxy for 100–200ms update/cancel latency on 1s grid
REFRESH_S = 15.0
EXIT_WAIT_S = 60.0
REPEG_MIN_S = 1.0
MIN_OFF_BP = 8.0
TICK_BP = 0.5  # ~0.5bp ≈ 1 JPY tick proxy at mid~10M? use mid-relative 1 tick ≈ max(1.0 JPY, mid*1e-4*0.1)
D2_TTL_S = 15.0

K_GRID = [1.2, 1.6, 2.0, 2.5, 3.0]
TP_GRID = [0.30, 0.50, 0.70, 0.90, 1.10]
W_GRID = [300.0, 900.0]
HOLD_GRID = [300.0, 900.0]
SL_GRID = [1.5, 2.0]
ARCHETYPES = ("D0", "D1", "D2")

FORBIDDEN_LEAK_PREFIXES = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _pf(arr: np.ndarray) -> float:
    if len(arr) == 0:
        return 0.0
    w = float(arr[arr > 0].sum())
    l = float(abs(arr[arr <= 0].sum()))
    if l < 1e-12:
        return 999.0 if w > 0 else 0.0
    return w / l


def _maxdd(arr: np.ndarray) -> float:
    if len(arr) == 0:
        return 0.0
    eq = np.cumsum(arr)
    return float((eq - np.maximum.accumulate(eq)).min())


def _mwu_p_onesided(net: np.ndarray) -> float:
    """One-sided MWU vs 0 (H1: median > 0). Fallback if scipy missing."""
    x = np.asarray(net, dtype=np.float64)
    x = x[np.isfinite(x)]
    n = len(x)
    if n < 5:
        return 1.0
    try:
        from scipy.stats import mannwhitneyu

        # compare sample to zeros of same length
        zeros = np.zeros(n, dtype=np.float64)
        # greater: x stochastically larger than 0
        res = mannwhitneyu(x, zeros, alternative="greater")
        return float(res.pvalue)
    except Exception:
        # normal approx on mean
        m = float(x.mean())
        s = float(x.std(ddof=1)) if n > 1 else 0.0
        if s < 1e-12:
            return 0.0 if m > 0 else 1.0
        z = m / (s / math.sqrt(n))
        # 1 - Phi(z)
        return float(0.5 * math.erfc(z / math.sqrt(2.0)))


def _rolling_lookback_mid(ts: np.ndarray, mid: np.ndarray, win_s: float) -> np.ndarray:
    n = len(ts)
    out = np.full(n, np.nan)
    j = 0
    for i in range(n):
        tcut = ts[i] - win_s
        while j < i and ts[j] < tcut:
            j += 1
        out[i] = mid[j]
    return out


def build_features(bar: Dict[str, Any]) -> Dict[str, np.ndarray]:
    """Causal features only — no future leak prefixes."""
    ts = bar["ts"]
    mid = bar["mid"]
    buy = bar["buy"]
    sell = bar["sell"]
    n = len(ts)
    for name, arr in (("ts", ts), ("mid", mid), ("buy", buy), ("sell", sell)):
        assert not any(name.startswith(p) for p in FORBIDDEN_LEAK_PREFIXES)

    # EMA 300 / 900 (1s period)
    ema: Dict[float, np.ndarray] = {}
    for W in W_GRID:
        a = 2.0 / (W + 1.0)
        e = np.zeros(n)
        e[0] = mid[0]
        for i in range(1, n):
            e[i] = a * mid[i] + (1.0 - a) * e[i - 1]
        ema[W] = e

    # VWAP rolling W via cumulative notional / volume
    tot = buy + sell
    notional = mid * tot
    c_n = np.concatenate([[0.0], np.cumsum(notional)])
    c_v = np.concatenate([[0.0], np.cumsum(tot)])
    vwap: Dict[float, np.ndarray] = {}
    for W in W_GRID:
        out = mid.copy()
        j = 0
        for i in range(n):
            tcut = ts[i] - W
            while j < i and ts[j] < tcut:
                j += 1
            v = c_v[i + 1] - c_v[j]
            if v > 1e-12:
                out[i] = (c_n[i + 1] - c_n[j]) / v
        vwap[W] = out

    # sigma_5m = |ret_5m| bp
    m5 = _rolling_lookback_mid(ts, mid, 300.0)
    sigma_5m = np.zeros(n)
    ok = (m5 > 0) & (mid > 0)
    sigma_5m[ok] = np.abs((mid[ok] - m5[ok]) / m5[ok]) * 1e4

    # ret_30m bp + EMA_30m slope proxy (ema diff over 60s)
    m30 = _rolling_lookback_mid(ts, mid, 1800.0)
    ret_30m = np.zeros(n)
    ok30 = (m30 > 0) & (mid > 0)
    ret_30m[ok30] = (mid[ok30] - m30[ok30]) / m30[ok30] * 1e4
    ema30 = np.zeros(n)
    a30 = 2.0 / (1800.0 + 1.0)
    ema30[0] = mid[0]
    for i in range(1, n):
        ema30[i] = a30 * mid[i] + (1.0 - a30) * ema30[i - 1]
    slope_30m = np.zeros(n)
    lag = 60
    slope_30m[lag:] = (ema30[lag:] - ema30[:-lag]) / np.maximum(ema30[:-lag], 1e-12) * 1e4

    # 10s flow / ret for D2 stall
    m10 = _rolling_lookback_mid(ts, mid, 10.0)
    ret_10s = np.zeros(n)
    ok10 = (m10 > 0) & (mid > 0)
    ret_10s[ok10] = (mid[ok10] - m10[ok10]) / m10[ok10] * 1e4
    # flow imbalance 10s
    j = 0
    c_b = np.concatenate([[0.0], np.cumsum(buy)])
    c_s = np.concatenate([[0.0], np.cumsum(sell)])
    flow10 = np.zeros(n)
    for i in range(n):
        tcut = ts[i] - 10.0
        while j < i and ts[j] < tcut:
            j += 1
        b = c_b[i + 1] - c_b[j]
        s = c_s[i + 1] - c_s[j]
        t = b + s
        flow10[i] = (b - s) / t if t > 1e-12 else 0.0
    # deceleration: |ret_10s| shrinks vs 10s earlier AND |flow| shrinks
    stall = np.zeros(n, dtype=np.bool_)
    lag10 = 10
    if n > lag10:
        stall[lag10:] = (np.abs(ret_10s[lag10:]) <= np.abs(ret_10s[:-lag10]) * 0.5 + 0.5) & (
            np.abs(flow10[lag10:]) <= np.abs(flow10[:-lag10]) * 0.7 + 0.05
        )

    feats = {
        "sigma_5m": sigma_5m,
        "ret_30m": ret_30m,
        "slope_30m": slope_30m,
        "ret_10s": ret_10s,
        "flow10": flow10,
        "stall": stall.astype(np.float64),
    }
    for W in W_GRID:
        feats[f"ema_{int(W)}"] = ema[W]
        feats[f"vwap_{int(W)}"] = vwap[W]
    for k in feats:
        assert not any(k.startswith(p) for p in FORBIDDEN_LEAK_PREFIXES), k
    return feats


@dataclass
class Cfg:
    archetype: str
    W: float
    k_entry: float
    tp_ratio: float
    max_hold_s: float
    sl_mult: float
    anchor: str = "ema"  # ema|vwap
    c_taker: float = CTAKER


def _post_only_buy(px: float, bb: float, ba: float) -> float:
    """Clamp buy to not cross ask."""
    if ba <= 0 or bb <= 0:
        return 0.0
    return min(px, bb)


def _post_only_sell(px: float, bb: float, ba: float) -> float:
    if ba <= 0 or bb <= 0:
        return 0.0
    return max(px, ba)


def simulate_cfg(
    bar: Dict[str, Any],
    feats: Dict[str, np.ndarray],
    cfg: Cfg,
    i0: int,
    i1: int,
) -> Tuple[np.ndarray, np.ndarray, Dict[str, Any]]:
    """Return (entry_idx, net_bp) for trades with entry in [i0,i1).

    Honest deep maker:
      - Entry fill only on strict BBO trade-through after LATENCY_BARS.
      - Never cross spread on entry.
      - Max position ±1.
    """
    ts = bar["ts"]
    mid = bar["mid"]
    bb = bar["bb"]
    ba = bar["ba"]
    n = len(ts)
    i1 = min(i1, n)
    i0 = max(0, i0)

    anchor = feats[f"{cfg.anchor}_{int(cfg.W)}"]
    sigma = feats["sigma_5m"]
    ret30 = feats["ret_30m"]
    slope = feats["slope_30m"]
    stall = feats["stall"] > 0.5

    entries: List[int] = []
    nets: List[float] = []
    offsets: List[float] = []
    maker_exits = 0
    taker_exits = 0
    fill_attempts = 0

    # state
    pos = 0  # -1,0,+1
    entry_px = 0.0
    entry_i = -1
    offset_bp = 0.0
    # working quotes (desired); live after latency
    want_bid = 0.0
    want_ask = 0.0
    live_bid = 0.0
    live_ask = 0.0
    quote_ready_i = -1
    last_refresh_t = -1e18
    # exit working
    exit_px = 0.0
    exit_side = 0  # +1 sell to close long, -1 buy to close short
    exit_live = 0.0
    exit_ready_i = -1
    exit_mode = ""  # tp|repeg|none
    last_repeg_t = -1e18
    hold_deadline = 0.0
    exit_wait_deadline = 0.0

    i = i0
    # warm-up: need W and 30m history
    warm = i0 + int(max(cfg.W, 1800.0)) + 5
    if warm >= i1:
        return np.asarray([], dtype=np.int64), np.asarray([], dtype=np.float64), {
            "N": 0,
            "median_offset_bp": 0.0,
            "maker_exits": 0,
            "taker_exits": 0,
            "fill_attempts": 0,
        }
    i = warm

    def clear_quotes() -> None:
        nonlocal want_bid, want_ask, live_bid, live_ask, quote_ready_i
        want_bid = want_ask = live_bid = live_ask = 0.0
        quote_ready_i = -1

    def place_entry_quotes(ii: int) -> None:
        nonlocal want_bid, want_ask, quote_ready_i, last_refresh_t, fill_attempts, offset_bp
        a = float(anchor[ii])
        sig = float(sigma[ii])
        if a <= 0 or mid[ii] <= 0 or bb[ii] <= 0 or ba[ii] <= bb[ii]:
            clear_quotes()
            return
        off = max(MIN_OFF_BP, cfg.k_entry * max(sig, 1e-6))
        offset_bp = off
        bid_px = a * (1.0 - off * 1e-4)
        ask_px = a * (1.0 + off * 1e-4)
        # post-only clamp (never cross)
        bid_px = _post_only_buy(bid_px, float(bb[ii]), float(ba[ii]))
        ask_px = _post_only_sell(ask_px, float(bb[ii]), float(ba[ii]))

        drift = float(ret30[ii])
        if abs(float(slope[ii])) > abs(drift):
            drift = float(slope[ii])

        if cfg.archetype == "D0":
            want_bid, want_ask = bid_px, ask_px
        elif cfg.archetype == "D1":
            # quote deep only on pullback side; counter-trend 2x deeper
            if drift >= 0:
                want_bid = bid_px
                want_ask = a * (1.0 + 2.0 * off * 1e-4)
                want_ask = _post_only_sell(want_ask, float(bb[ii]), float(ba[ii]))
            else:
                want_ask = ask_px
                want_bid = a * (1.0 - 2.0 * off * 1e-4)
                want_bid = _post_only_buy(want_bid, float(bb[ii]), float(ba[ii]))
        else:  # D2 — only when stretched + stall; quote near BBO/1-tick behind
            stretch = abs((mid[ii] - a) / a) * 1e4
            if stretch < off or not stall[ii]:
                clear_quotes()
                return
            tick = max(1.0, mid[ii] * 1e-4 * 0.1)  # ~0.1bp in price units floor 1 JPY
            if mid[ii] > a:  # stretched up → sell snapback
                want_ask = _post_only_sell(float(ba[ii]) - tick, float(bb[ii]), float(ba[ii]))
                want_bid = 0.0
            else:
                want_bid = _post_only_buy(float(bb[ii]) + tick, float(bb[ii]), float(ba[ii]))
                want_ask = 0.0
            # TTL for D2 quotes handled by refresh/cancel below

        quote_ready_i = ii + LATENCY_BARS
        last_refresh_t = float(ts[ii])
        if want_bid > 0:
            fill_attempts += 1
        if want_ask > 0:
            fill_attempts += 1

    def activate_quotes(ii: int) -> None:
        nonlocal live_bid, live_ask
        if quote_ready_i >= 0 and ii >= quote_ready_i:
            live_bid, live_ask = want_bid, want_ask

    def try_entry_fill(ii: int) -> bool:
        """Strict trade-through only (not mere touch)."""
        nonlocal pos, entry_px, entry_i, offset_bp, hold_deadline
        nonlocal exit_px, exit_side, exit_live, exit_ready_i, exit_mode, last_repeg_t
        if live_bid > 0 and ba[ii] < live_bid - 1e-12:  # ask traded through our bid
            pos = 1
            entry_px = live_bid
            entry_i = ii
            offsets.append(offset_bp)
            clear_quotes()
            # TP toward reversion (above entry for long)
            tp = entry_px * (1.0 + cfg.tp_ratio * offset_bp * 1e-4)
            exit_side = +1  # sell
            exit_px = _post_only_sell(tp, float(bb[ii]), float(ba[ii]))
            exit_live = 0.0
            exit_ready_i = ii + LATENCY_BARS
            exit_mode = "tp"
            last_repeg_t = float(ts[ii])
            hold_deadline = float(ts[ii]) + cfg.max_hold_s
            return True
        if live_ask > 0 and bb[ii] > live_ask + 1e-12:  # bid traded through our ask
            pos = -1
            entry_px = live_ask
            entry_i = ii
            offsets.append(offset_bp)
            clear_quotes()
            tp = entry_px * (1.0 - cfg.tp_ratio * offset_bp * 1e-4)
            exit_side = -1  # buy
            exit_px = _post_only_buy(tp, float(bb[ii]), float(ba[ii]))
            exit_live = 0.0
            exit_ready_i = ii + LATENCY_BARS
            exit_mode = "tp"
            last_repeg_t = float(ts[ii])
            hold_deadline = float(ts[ii]) + cfg.max_hold_s
            return True
        return False

    def close_taker(ii: int, reason: str) -> None:
        nonlocal pos, maker_exits, taker_exits, exit_mode, exit_live, exit_px
        if pos == 0:
            return
        if pos > 0:
            xpx = float(bb[ii])  # sell to bid
            gross = (xpx - entry_px) / entry_px * 1e4
        else:
            xpx = float(ba[ii])
            gross = (entry_px - xpx) / entry_px * 1e4
        cost = float(cfg.c_taker)
        nets.append(gross - cost)
        entries.append(entry_i)
        taker_exits += 1
        pos = 0
        exit_mode = ""
        exit_live = exit_px = 0.0

    def try_exit_fill(ii: int) -> bool:
        nonlocal pos, maker_exits, exit_live, exit_mode
        if exit_ready_i >= 0 and ii >= exit_ready_i and exit_live <= 0 and exit_px > 0:
            exit_live = exit_px
        if exit_live <= 0 or pos == 0:
            return False
        filled = False
        if exit_side > 0 and bb[ii] > exit_live + 1e-12:
            # sell exit trade-through
            gross = (exit_live - entry_px) / entry_px * 1e4
            filled = True
        elif exit_side < 0 and ba[ii] < exit_live - 1e-12:
            gross = (entry_px - exit_live) / entry_px * 1e4
            filled = True
        if filled:
            nets.append(gross)
            entries.append(entry_i)
            maker_exits += 1
            pos = 0
            exit_mode = ""
            exit_live = 0.0
            return True
        return False

    while i < i1:
        if mid[i] <= 0 or bb[i] <= 0 or ba[i] <= bb[i]:
            i += 1
            continue
        now = float(ts[i])

        if pos == 0:
            activate_quotes(i)
            # D2 TTL cancel
            if cfg.archetype == "D2" and (live_bid > 0 or live_ask > 0):
                if now - last_refresh_t >= D2_TTL_S:
                    clear_quotes()
            if try_entry_fill(i):
                i += 1
                continue
            # refresh when flat
            if now - last_refresh_t >= REFRESH_S or (live_bid <= 0 and live_ask <= 0 and want_bid <= 0 and want_ask <= 0):
                place_entry_quotes(i)
            # skip ahead when flat with live quotes waiting — still need bar scan for through
            if live_bid <= 0 and live_ask <= 0 and want_bid <= 0 and want_ask <= 0:
                # jump almost to next refresh
                i += max(1, int(REFRESH_S) // 2)
            else:
                i += 1
            continue

        # in position
        clear_quotes()
        # hard SL
        if pos > 0:
            pnl_now = (mid[i] - entry_px) / entry_px * 1e4
            sl_level = -cfg.sl_mult * offset_bp
        else:
            pnl_now = (entry_px - mid[i]) / entry_px * 1e4
            sl_level = -cfg.sl_mult * offset_bp
        if pnl_now <= sl_level:
            close_taker(i, "SL")
            i += 1
            continue

        if try_exit_fill(i):
            i += 1
            continue

        # after max_hold → switch to BBO re-peg exit window
        if exit_mode == "tp" and now >= hold_deadline:
            exit_mode = "repeg"
            exit_wait_deadline = now + EXIT_WAIT_S
            # place at BBO
            if pos > 0:
                exit_side = +1
                exit_px = _post_only_sell(float(bb[i]), float(bb[i]), float(ba[i]))
            else:
                exit_side = -1
                exit_px = _post_only_buy(float(ba[i]), float(bb[i]), float(ba[i]))
            exit_live = 0.0
            exit_ready_i = i + LATENCY_BARS
            last_repeg_t = now

        if exit_mode == "repeg":
            if now - last_repeg_t >= REPEG_MIN_S:
                if pos > 0:
                    exit_px = _post_only_sell(float(bb[i]), float(bb[i]), float(ba[i]))
                else:
                    exit_px = _post_only_buy(float(ba[i]), float(bb[i]), float(ba[i]))
                exit_live = 0.0
                exit_ready_i = i + LATENCY_BARS
                last_repeg_t = now
            if now >= exit_wait_deadline:
                close_taker(i, "TIME_FALLBACK")
                i += 1
                continue

        i += 1

    # force flat at end (mark mid, 0 cost — conservative: charge taker)
    if pos != 0:
        j = i1 - 1
        close_taker(j, "EOD")

    entry_idx = np.asarray(entries, dtype=np.int64)
    net = np.asarray(nets, dtype=np.float64)
    meta = {
        "N": int(len(net)),
        "median_offset_bp": round(float(np.median(offsets)), 4) if offsets else 0.0,
        "maker_exits": maker_exits,
        "taker_exits": taker_exits,
        "fill_attempts": fill_attempts,
    }
    return entry_idx, net, meta


def summarize_slice(
    entry_idx: np.ndarray,
    net: np.ndarray,
    lo: int,
    hi: int,
) -> Dict[str, Any]:
    m = (entry_idx >= lo) & (entry_idx < hi)
    x = net[m]
    return {
        "N": int(len(x)),
        "PF": round(_pf(x), 4),
        "net_bp": round(float(x.sum()), 4) if len(x) else 0.0,
        "mean_bp": round(float(x.mean()), 4) if len(x) else 0.0,
        "WR": round(100.0 * float((x > 0).mean()), 2) if len(x) else 0.0,
        "MaxDD": round(_maxdd(x), 4) if len(x) else 0.0,
        "p_value": round(_mwu_p_onesided(x), 6) if len(x) else 1.0,
        "nets": x,
    }


def plateau_3x3(
    grid_pf_train: np.ndarray,
    grid_pf_oos: np.ndarray,
    grid_n_oos: np.ndarray,
    ki: int,
    ti: int,
) -> bool:
    """True if a contiguous 3×3 neighborhood covering (ki,ti) is all profitable."""
    nk, nt = grid_pf_train.shape
    for i0 in range(max(0, ki - 2), min(ki + 1, nk - 2)):
        for j0 in range(max(0, ti - 2), min(ti + 1, nt - 2)):
            if not (i0 <= ki <= i0 + 2 and j0 <= ti <= j0 + 2):
                continue
            ok = True
            for di in range(3):
                for dj in range(3):
                    tr = grid_pf_train[i0 + di, j0 + dj]
                    oo = grid_pf_oos[i0 + di, j0 + dj]
                    nn = grid_n_oos[i0 + di, j0 + dj]
                    if not (tr >= 1.10 and oo >= 1.15 and nn >= 30):
                        ok = False
                        break
                if not ok:
                    break
            if ok:
                return True
    return False


def inventory_ohlcv() -> List[Dict[str, Any]]:
    """Read-only local OHLCV inventory for Route 2."""
    import duckdb

    rows: List[Dict[str, Any]] = []
    paths = [
        ROOT / "data" / "mm_research" / "mid_horizon_lab" / "bars_1m.parquet",
        ROOT / "data" / "mm_research" / "mid_horizon_lab" / "bars_5m.parquet",
        ROOT / "data" / "mm_research" / "mid_horizon_lab" / "bars_15m.parquet",
        ROOT / "data" / "mm_research" / "mid_horizon_lab" / "bars_30m.parquet",
        ROOT / "data" / "mm_research" / "mid_horizon_lab" / "bars_1h.parquet",
        ROOT / "data" / "mm_research" / "mid_horizon_lab" / "bars_4h.parquet",
    ]
    con = duckdb.connect(":memory:")
    con.execute("SET threads TO 1; SET memory_limit = '1GB';")
    for p in paths:
        if not p.exists():
            rows.append({"path": str(p), "exists": False})
            continue
        n, t0, t1 = con.execute(
            f"SELECT count(*), min(ts_jst), max(ts_jst) FROM '{p.resolve()}'"
        ).fetchone()
        rows.append(
            {
                "path": str(p),
                "exists": True,
                "rows": int(n),
                "ts_min_jst": str(t0),
                "ts_max_jst": str(t1),
                "bytes": int(p.stat().st_size),
                "symbol_note": "BTC/JPY-derived mid/BBO bars (local mid_horizon_lab)",
            }
        )
    con.close()
    return rows


def main() -> None:
    assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    t_all = time.time()

    print("[deep_vol] inventory OHLCV…", flush=True)
    ohlcv = inventory_ohlcv()
    for r in ohlcv:
        if r.get("exists"):
            print(
                f"  {r['path']} rows={r['rows']} {r['ts_min_jst']}→{r['ts_max_jst']}",
                flush=True,
            )

    print("[deep_vol] load bars…", flush=True)
    bar = load_bars()
    n = len(bar["ts"])
    split = int(n * TRAIN_FRAC)
    fold_edges = np.linspace(0, n, N_FOLDS + 1, dtype=int)
    span_h = (bar["ts"][-1] - bar["ts"][0]) / 3600.0
    span_tr = (bar["ts"][split - 1] - bar["ts"][0]) / 3600.0
    span_oos = (bar["ts"][-1] - bar["ts"][split]) / 3600.0
    print(
        f"[deep_vol] bars={n} span_h={span_h:.3f} train_h={span_tr:.3f} oos_h={span_oos:.3f}",
        flush=True,
    )

    print("[deep_vol] features…", flush=True)
    feats = build_features(bar)

    # Full factorial grid
    configs: List[Cfg] = []
    for arch in ARCHETYPES:
        for W in W_GRID:
            for k in K_GRID:
                for tp in TP_GRID:
                    for hold in HOLD_GRID:
                        for sl in SL_GRID:
                            configs.append(
                                Cfg(
                                    archetype=arch,
                                    W=W,
                                    k_entry=k,
                                    tp_ratio=tp,
                                    max_hold_s=hold,
                                    sl_mult=sl,
                                    anchor="ema",
                                    c_taker=CTAKER,
                                )
                            )
    trials_tested = len(configs)
    print(f"[deep_vol] trials_tested={trials_tested}", flush=True)

    results: List[Dict[str, Any]] = []
    # For plateau: store PF grids keyed by (arch, W, hold, sl)
    plateau_store: Dict[Tuple[Any, ...], Dict[str, Any]] = {}

    for ti, cfg in enumerate(configs):
        if ti % 25 == 0:
            print(
                f"[deep_vol] sim {ti}/{trials_tested} {cfg.archetype} "
                f"W={cfg.W} k={cfg.k_entry} tp={cfg.tp_ratio} hold={cfg.max_hold_s} sl={cfg.sl_mult}",
                flush=True,
            )
        eidx, nets, meta = simulate_cfg(bar, feats, cfg, 0, n)
        tr = summarize_slice(eidx, nets, 0, split)
        oo = summarize_slice(eidx, nets, split, n)
        folds = []
        for f in range(N_FOLDS):
            a, b = int(fold_edges[f]), int(fold_edges[f + 1])
            fs = summarize_slice(eidx, nets, a, b)
            folds.append({"fold": f + 1, "pf": fs["PF"], "N": fs["N"], "net_bp": fs["net_bp"]})
        wf_ok = sum(1 for f in folds if f["pf"] > 1.0)

        key = (cfg.archetype, cfg.W, cfg.max_hold_s, cfg.sl_mult)
        if key not in plateau_store:
            plateau_store[key] = {
                "train_pf": np.full((len(K_GRID), len(TP_GRID)), np.nan),
                "oos_pf": np.full((len(K_GRID), len(TP_GRID)), np.nan),
                "oos_n": np.full((len(K_GRID), len(TP_GRID)), 0.0),
            }
        ki = K_GRID.index(cfg.k_entry)
        tpi = TP_GRID.index(cfg.tp_ratio)
        plateau_store[key]["train_pf"][ki, tpi] = tr["PF"]
        plateau_store[key]["oos_pf"][ki, tpi] = oo["PF"]
        plateau_store[key]["oos_n"][ki, tpi] = oo["N"]

        p_raw = oo["p_value"]
        adj = p_raw * float(trials_tested)
        rec = {
            "archetype": cfg.archetype,
            "W": cfg.W,
            "k_entry": cfg.k_entry,
            "tp_ratio": cfg.tp_ratio,
            "max_hold_s": cfg.max_hold_s,
            "sl_mult": cfg.sl_mult,
            "exec_model": EXEC_MODEL,
            "c_taker": cfg.c_taker,
            "c_taker_sens": CTAKER_SENS,
            "median_offset_bp": meta["median_offset_bp"],
            "train_pf": tr["PF"],
            "train_n": tr["N"],
            "train_net_bp": tr["net_bp"],
            "oos_pf": oo["PF"],
            "oos_n": oo["N"],
            "oos_net_bp": oo["net_bp"],
            "oos_wr": oo["WR"],
            "oos_maxdd": oo["MaxDD"],
            "wf_folds": folds,
            "wf_pass": wf_ok,
            "p_value": p_raw,
            "trials_tested": trials_tested,
            "adjusted_p_value": round(adj, 8),
            "maker_exits": meta["maker_exits"],
            "taker_exits": meta["taker_exits"],
            "fill_attempts": meta["fill_attempts"],
        }
        results.append(rec)

    # Plateau flags
    for rec in results:
        key = (rec["archetype"], rec["W"], rec["max_hold_s"], rec["sl_mult"])
        st = plateau_store[key]
        ki = K_GRID.index(rec["k_entry"])
        tpi = TP_GRID.index(rec["tp_ratio"])
        rec["plateau_3x3_pass"] = bool(
            plateau_3x3(st["train_pf"], st["oos_pf"], st["oos_n"], ki, tpi)
        )
        gate_entry = {
            "audit_schema_version": 2,
            "verdict": "PASS",
            "exec_model": EXEC_MODEL,
            "train_pf": rec["train_pf"],
            "oos_pf": rec["oos_pf"],
            "oos_n": rec["oos_n"],
            "oos_net_bp": rec["oos_net_bp"],
            "plateau_3x3_pass": rec["plateau_3x3_pass"],
            "trials_tested": trials_tested,
            "p_value": rec["p_value"],
            "adjusted_p_value": rec["adjusted_p_value"],
            "wf_folds": rec["wf_folds"],
        }
        ok, reasons = evaluate_v2_gates(gate_entry)
        rec["gate_v2_ok"] = bool(ok)
        rec["gate_v2_reasons"] = reasons

    passed = [r for r in results if r["gate_v2_ok"]]
    # sensitivity re-check top candidates at c_taker=1.50 (re-sim)
    sens_rows = []
    # pick best by oos_net among near-miss / pass for sens
    ranked = sorted(
        results,
        key=lambda r: (r["gate_v2_ok"], r["oos_pf"], r["oos_net_bp"], r["wf_pass"]),
        reverse=True,
    )[:12]
    for r in ranked:
        cfg = Cfg(
            archetype=r["archetype"],
            W=r["W"],
            k_entry=r["k_entry"],
            tp_ratio=r["tp_ratio"],
            max_hold_s=r["max_hold_s"],
            sl_mult=r["sl_mult"],
            c_taker=CTAKER_SENS,
        )
        eidx, nets, meta = simulate_cfg(bar, feats, cfg, 0, n)
        oo = summarize_slice(eidx, nets, split, n)
        tr = summarize_slice(eidx, nets, 0, split)
        sens_rows.append(
            {
                "archetype": r["archetype"],
                "W": r["W"],
                "k_entry": r["k_entry"],
                "tp_ratio": r["tp_ratio"],
                "max_hold_s": r["max_hold_s"],
                "sl_mult": r["sl_mult"],
                "c_taker": CTAKER_SENS,
                "train_pf": tr["PF"],
                "oos_pf": oo["PF"],
                "oos_n": oo["N"],
                "oos_net_bp": oo["net_bp"],
            }
        )

    # Fold regime appendix
    fold_regimes = []
    for f in range(N_FOLDS):
        a, b = int(fold_edges[f]), int(fold_edges[f + 1])
        mids = bar["mid"][a:b]
        spreads = bar["spread_bp"][a:b]
        sig = feats["sigma_5m"][a:b]
        drift = (mids[-1] - mids[0]) / mids[0] * 1e4 if mids[0] > 0 else 0.0
        fold_regimes.append(
            {
                "fold": f + 1,
                "span_h": round((bar["ts"][b - 1] - bar["ts"][a]) / 3600.0, 3),
                "median_spread_bp": round(float(np.nanmedian(spreads)), 4),
                "median_sigma_5m_bp": round(float(np.nanmedian(sig)), 4),
                "net_drift_bp": round(float(drift), 4),
            }
        )

    best_by_arch = {}
    for arch in ARCHETYPES:
        cand = [r for r in results if r["archetype"] == arch]
        cand.sort(key=lambda r: (r["gate_v2_ok"], r["oos_pf"], r["oos_net_bp"]), reverse=True)
        best_by_arch[arch] = cand[0] if cand else None

    verdict = "GO" if passed else "NO-GO"
    report = {
        "schema": "deep_vol_mm_v2_bt/v1",
        "exec_model": EXEC_MODEL,
        "governance_lock": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY": AUTO_APPLY,
        },
        "dataset": {
            "bars": n,
            "span_h": round(span_h, 3),
            "train_span_h": round(span_tr, 3),
            "oos_span_h": round(span_oos, 3),
            "train_frac": TRAIN_FRAC,
            "n_folds": N_FOLDS,
        },
        "cost_contract": {
            "maker_fee_bp": 0.0,
            "c_taker_primary_bp": CTAKER,
            "c_taker_sensitivity_bp": CTAKER_SENS,
            "latency_bars": LATENCY_BARS,
            "entry_fill": "strict_trade_through_BBO",
            "exit_wait_s": EXIT_WAIT_S,
        },
        "grid": {
            "archetypes": list(ARCHETYPES),
            "W": W_GRID,
            "k_entry": K_GRID,
            "tp_ratio": TP_GRID,
            "max_hold_s": HOLD_GRID,
            "sl_mult": SL_GRID,
            "trials_tested": trials_tested,
        },
        "trials_tested": trials_tested,
        "n_gate_pass": len(passed),
        "verdict": verdict,
        "best_by_archetype": best_by_arch,
        "passed": passed,
        "top_results": ranked[:20],
        "sensitivity_c_taker_1_50": sens_rows,
        "fold_regimes": fold_regimes,
        "ohlcv_inventory": ohlcv,
        "elapsed_s": round(time.time() - t_all, 1),
        # omit bulky nets from all results — keep metrics only
        "all_results": [
            {k: v for k, v in r.items() if k != "nets"} for r in results
        ],
    }

    OUT_JSON.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    lines = []
    lines.append("# Deep Vol-Scaled Maker MM — Promotion Gate v2 BT\n")
    lines.append(f"- Dataset: **{report['dataset']['span_h']} h** ")
    lines.append(
        f"(Train {report['dataset']['train_span_h']}h / OOS {report['dataset']['oos_span_h']}h)\n"
    )
    lines.append(f"- exec_model: `{EXEC_MODEL}` | c_taker={CTAKER}bp (sens {CTAKER_SENS})\n")
    lines.append(f"- trials_tested: **{trials_tested}** | gate_pass: **{len(passed)}**\n")
    lines.append(f"- **Verdict: {verdict}** | elapsed {report['elapsed_s']}s\n")
    lines.append("\n## Table 1 — Best per archetype vs Gate v2\n\n")
    lines.append(
        "| Arch | W | k | tp | hold | sl | med_off | TrainPF | OOS_PF | OOS_N | OOS_net | WF | plateau | Gate |\n"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|\n")
    for arch in ARCHETYPES:
        r = best_by_arch.get(arch)
        if not r:
            continue
        lines.append(
            f"| {arch} | {r['W']} | {r['k_entry']} | {r['tp_ratio']} | {r['max_hold_s']} | "
            f"{r['sl_mult']} | {r['median_offset_bp']} | {r['train_pf']} | {r['oos_pf']} | "
            f"{r['oos_n']} | {r['oos_net_bp']} | {r['wf_pass']}/5 | {r['plateau_3x3_pass']} | "
            f"{'PASS' if r['gate_v2_ok'] else 'FAIL'} |\n"
        )
    lines.append("\n## Table 2 — Top 10 by OOS_PF (all trials)\n\n")
    lines.append(
        "| # | Arch | W | k | tp | hold | sl | TrainPF | OOS_PF | N | net | WF | plat | adj_p | Gate |\n"
    )
    lines.append("|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|---|\n")
    top10 = sorted(results, key=lambda r: (r["oos_pf"], r["oos_net_bp"]), reverse=True)[:10]
    for i, r in enumerate(top10, 1):
        lines.append(
            f"| {i} | {r['archetype']} | {r['W']} | {r['k_entry']} | {r['tp_ratio']} | "
            f"{r['max_hold_s']} | {r['sl_mult']} | {r['train_pf']} | {r['oos_pf']} | "
            f"{r['oos_n']} | {r['oos_net_bp']} | {r['wf_pass']}/5 | {r['plateau_3x3_pass']} | "
            f"{r['adjusted_p_value']} | {'PASS' if r['gate_v2_ok'] else 'FAIL'} |\n"
        )
    lines.append("\n## Table 3 — Fold regimes\n\n")
    lines.append("| Fold | span_h | spread_med | sigma_5m_med | net_drift_bp |\n")
    lines.append("|---:|---:|---:|---:|---:|\n")
    for fr in fold_regimes:
        lines.append(
            f"| {fr['fold']} | {fr['span_h']} | {fr['median_spread_bp']} | "
            f"{fr['median_sigma_5m_bp']} | {fr['net_drift_bp']} |\n"
        )
    lines.append("\n## Route 2 — Local OHLCV inventory\n\n")
    lines.append("| path | rows | ts_min | ts_max | bytes |\n")
    lines.append("|---|---:|---|---|---:|\n")
    for r in ohlcv:
        if not r.get("exists"):
            lines.append(f"| {r['path']} | — | — | — | — |\n")
            continue
        lines.append(
            f"| `{r['path']}` | {r['rows']} | {r['ts_min_jst']} | {r['ts_max_jst']} | {r['bytes']} |\n"
        )
    lines.append("\n### Verdict detail\n\n")
    if passed:
        lines.append(f"- Gate v2 PASS configs: {len(passed)}\n")
    else:
        lines.append("- No config satisfied Promotion Gate v2 under HONEST_MAKER.\n")
        # show dominant fail reasons for best attempt
        b = ranked[0]
        lines.append(
            f"- Best attempt: {b['archetype']} W={b['W']} k={b['k_entry']} tp={b['tp_ratio']} "
            f"→ reasons={b['gate_v2_reasons']}\n"
        )
    lines.append(
        f"\nGovernance: WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY={AUTO_APPLY}\n"
    )

    OUT_MD.write_text("".join(lines), encoding="utf-8")
    print(
        f"[deep_vol] DONE verdict={verdict} pass={len(passed)} "
        f"elapsed={report['elapsed_s']}s → {OUT_MD}",
        flush=True,
    )


if __name__ == "__main__":
    main()
