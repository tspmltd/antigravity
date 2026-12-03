#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Track A-Axis 2 — 49-day BTC/JPY Medium-Horizon TF under Promotion Gate v2.

READ-ONLY. mid_horizon_lab bars_{5m,15m,30m,1h}.parquet
Train 60% / OOS 40% / 5 chronological folds. exec_model=HONEST_TAKER.
Signal @ close[t], fill @ open[t+1]. No ledger / LIVE / feeder / shadow edits.
Writes: data/research/signal_interaction/mid_horizon_tf_v2_bt.{md,json}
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

from scripts.research.governance_v2_gates import evaluate_v2_gates  # noqa: E402

OUT_DIR = ROOT / "data" / "research" / "signal_interaction"
OUT_MD = OUT_DIR / "mid_horizon_tf_v2_bt.md"
OUT_JSON = OUT_DIR / "mid_horizon_tf_v2_bt.json"
LAB = ROOT / "data" / "mm_research" / "mid_horizon_lab"

TRAIN_FRAC = 0.60
N_FOLDS = 5
EXEC_MODEL = "HONEST_TAKER"
C_RT_PRIMARY = 2.50
C_RT_SENS = 3.00
C_RT_UPSIDE = 1.50
C_RT_GRID = (C_RT_UPSIDE, C_RT_PRIMARY, C_RT_SENS)

TIMEFRAMES = ("5m", "15m", "30m", "1h")
TF_FILES = {
    "5m": LAB / "bars_5m.parquet",
    "15m": LAB / "bars_15m.parquet",
    "30m": LAB / "bars_30m.parquet",
    "1h": LAB / "bars_1h.parquet",
}
BAR_HOURS = {"5m": 5.0 / 60.0, "15m": 0.25, "30m": 0.5, "1h": 1.0}

# Native grids (5×5)
M1_N_ENTRY = [12, 20, 32, 48, 72]
M1_EXIT_RATIO = [0.33, 0.40, 0.50, 0.60, 0.67]
M2_EMA_FAST = [8, 12, 16, 24, 36]
M2_Z_TH = [0.2, 0.4, 0.6, 0.8, 1.0]
M2_SLOW_RATIO = 3.0
M3_K_ATR = [1.2, 1.6, 2.0, 2.5, 3.0]
M3_M_TRAIL = [1.5, 2.0, 2.5, 3.0, 4.0]
M3_EMA_BASE = 20
M3_ATR_N = 14

FORBIDDEN_LEAK_PREFIXES = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")


# ---------------------------------------------------------------------------
# Load / helpers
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


def _mwu_p(net: np.ndarray) -> float:
    x = np.asarray(net, dtype=np.float64)
    x = x[np.isfinite(x)]
    n = len(x)
    if n < 5:
        return 1.0
    try:
        from scipy.stats import mannwhitneyu

        return float(mannwhitneyu(x, np.zeros(n), alternative="greater").pvalue)
    except Exception:
        m = float(x.mean())
        s = float(x.std(ddof=1)) if n > 1 else 0.0
        if s < 1e-12:
            return 0.0 if m > 0 else 1.0
        z = m / (s / math.sqrt(n))
        return float(0.5 * math.erfc(z / math.sqrt(2.0)))


def load_tf(tf: str) -> Dict[str, Any]:
    """Load OHLCV bars via DuckDB. No forward-fill of prices across gaps."""
    import duckdb

    path = TF_FILES[tf]
    assert path.exists(), path
    con = duckdb.connect(":memory:")
    con.execute("SET threads TO 1; SET memory_limit = '1GB';")
    df = con.execute(
        f"""
        SELECT ts_ms, ts_jst, open, high, low, close, volume,
               spread_bp_mean, spread_bp_med, n_trades
        FROM '{path.resolve()}'
        ORDER BY ts_ms
        """
    ).fetchdf()
    con.close()
    ts_ms = df["ts_ms"].to_numpy(dtype=np.int64)
    # gap flags: dt much larger than median → no fake bars inserted
    dt = np.diff(ts_ms.astype(np.float64), prepend=ts_ms[0])
    med = float(np.median(dt[1:])) if len(dt) > 1 else 1.0
    gap_after = np.zeros(len(ts_ms), dtype=np.bool_)
    gap_after[:-1] = dt[1:] > 2.5 * med
    bar = {
        "tf": tf,
        "path": str(path),
        "ts_ms": ts_ms,
        "ts_jst": df["ts_jst"].astype(str).to_numpy(),
        "open": df["open"].to_numpy(dtype=np.float64),
        "high": df["high"].to_numpy(dtype=np.float64),
        "low": df["low"].to_numpy(dtype=np.float64),
        "close": df["close"].to_numpy(dtype=np.float64),
        "volume": df["volume"].to_numpy(dtype=np.float64),
        "spread_bp_med": df["spread_bp_med"].to_numpy(dtype=np.float64),
        "spread_bp_mean": df["spread_bp_mean"].to_numpy(dtype=np.float64),
        "n_trades": df["n_trades"].to_numpy(dtype=np.float64),
        "gap_after": gap_after,
        "median_dt_ms": med,
        "n_gaps": int(gap_after.sum()),
        "n": int(len(ts_ms)),
        "span_days": float((ts_ms[-1] - ts_ms[0]) / 1000.0 / 86400.0),
        "bar_hours": BAR_HOURS[tf],
    }
    for k in ("open", "high", "low", "close", "volume"):
        assert not any(k.startswith(p) for p in FORBIDDEN_LEAK_PREFIXES)
    return bar


def wilder_atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, n: int) -> np.ndarray:
    nbar = len(close)
    tr = np.zeros(nbar)
    tr[0] = high[0] - low[0]
    for i in range(1, nbar):
        tr[i] = max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1]))
    atr = np.zeros(nbar)
    if nbar < n:
        return atr
    atr[n - 1] = tr[:n].mean()
    for i in range(n, nbar):
        atr[i] = (atr[i - 1] * (n - 1) + tr[i]) / n
    return atr


def ema_series(x: np.ndarray, period: int) -> np.ndarray:
    a = 2.0 / (period + 1.0)
    out = np.zeros_like(x)
    out[0] = x[0]
    for i in range(1, len(x)):
        out[i] = a * x[i] + (1.0 - a) * out[i - 1]
    return out


def rolling_prior_max(high: np.ndarray, n: int) -> np.ndarray:
    """max(high[i-n:i]) — prior N bars only (excludes i)."""
    out = np.full_like(high, np.nan)
    for i in range(n, len(high)):
        out[i] = np.max(high[i - n : i])
    return out


def rolling_prior_min(low: np.ndarray, n: int) -> np.ndarray:
    out = np.full_like(low, np.nan)
    for i in range(n, len(low)):
        out[i] = np.min(low[i - n : i])
    return out


@dataclass
class Trade:
    entry_i: int
    exit_i: int
    side: int  # +1 long / -1 short
    entry_px: float
    exit_px: float
    gross_bp: float
    hold_bars: int


# ---------------------------------------------------------------------------
# Simulators — signal @ close[t], fill @ open[t+1]
# ---------------------------------------------------------------------------


def _exec_px(bar: Dict[str, Any], i_signal: int) -> Optional[Tuple[int, float]]:
    """Next-bar open execution. Skip if no next bar (EOD). Gaps: use next available open (no fake fill)."""
    j = i_signal + 1
    if j >= bar["n"]:
        return None
    px = float(bar["open"][j])
    if px <= 0 or not np.isfinite(px):
        return None
    return j, px


def simulate_m1(
    bar: Dict[str, Any],
    n_entry: int,
    exit_ratio: float,
) -> List[Trade]:
    high, low, close = bar["high"], bar["low"], bar["close"]
    n_exit = max(2, int(round(n_entry * exit_ratio)))
    prior_hi = rolling_prior_max(high, n_entry)
    prior_lo = rolling_prior_min(low, n_entry)
    exit_hi = rolling_prior_max(high, n_exit)
    exit_lo = rolling_prior_min(low, n_exit)

    trades: List[Trade] = []
    pos = 0
    entry_i = 0
    entry_px = 0.0
    pending = 0  # +1/-1 entry, 2=exit
    i = n_entry + 1
    while i < bar["n"] - 1:
        # fills from prior-bar signal at this bar's open
        if pending == 2 and pos != 0:
            px = float(bar["open"][i])
            if px > 0:
                side = pos
                gross = (px - entry_px) / entry_px * 1e4 * side
                trades.append(Trade(entry_i, i, side, entry_px, px, float(gross), i - entry_i))
                pos = 0
            pending = 0
        elif pending in (+1, -1) and pos == 0:
            px = float(bar["open"][i])
            if px > 0:
                pos = pending
                entry_i = i
                entry_px = px
            pending = 0

        if pos != 0:
            if pos > 0 and np.isfinite(exit_lo[i]) and close[i] < exit_lo[i]:
                pending = 2
            elif pos < 0 and np.isfinite(exit_hi[i]) and close[i] > exit_hi[i]:
                pending = 2
        elif pending == 0:
            if np.isfinite(prior_hi[i]) and close[i] > prior_hi[i]:
                pending = +1
            elif np.isfinite(prior_lo[i]) and close[i] < prior_lo[i]:
                pending = -1
        i += 1

    if pos != 0:
        j = bar["n"] - 1
        xpx = float(bar["open"][j]) if bar["open"][j] > 0 else float(bar["close"][j])
        side = pos
        gross = (xpx - entry_px) / entry_px * 1e4 * side
        trades.append(Trade(entry_i, j, side, entry_px, xpx, float(gross), j - entry_i))
    return trades


def simulate_m2(
    bar: Dict[str, Any],
    ema_fast: int,
    z_th: float,
) -> List[Trade]:
    close = bar["close"]
    high, low = bar["high"], bar["low"]
    slow_n = max(ema_fast + 1, int(round(ema_fast * M2_SLOW_RATIO)))
    atr_n = slow_n
    ef = ema_series(close, ema_fast)
    es = ema_series(close, slow_n)
    atr = wilder_atr(high, low, close, atr_n)
    z = np.zeros(len(close))
    ok = atr > 1e-12
    z[ok] = (ef[ok] - es[ok]) / atr[ok]

    trades: List[Trade] = []
    pos = 0
    entry_i = 0
    entry_px = 0.0
    pending = 0  # +1/-1 entry, 2=exit flat
    warm = slow_n + atr_n + 2
    i = warm
    while i < bar["n"] - 1:
        if pending == 2 and pos != 0:
            px = float(bar["open"][i])
            if px > 0:
                side = pos
                gross = (px - entry_px) / entry_px * 1e4 * side
                trades.append(Trade(entry_i, i, side, entry_px, px, float(gross), i - entry_i))
                pos = 0
            pending = 0
        elif pending in (+1, -1) and pos == 0:
            px = float(bar["open"][i])
            if px > 0:
                pos = pending
                entry_i = i
                entry_px = px
            pending = 0

        if pos != 0:
            # exit when z crosses 0 / flips
            if (pos > 0 and z[i] <= 0.0) or (pos < 0 and z[i] >= 0.0):
                pending = 2
                i += 1
                continue
        else:
            if z[i] >= z_th:
                pending = +1
            elif z[i] <= -z_th:
                pending = -1
        i += 1

    if pos != 0:
        j = bar["n"] - 1
        xpx = float(bar["open"][j]) if bar["open"][j] > 0 else float(bar["close"][j])
        side = pos
        gross = (xpx - entry_px) / entry_px * 1e4 * side
        trades.append(Trade(entry_i, j, side, entry_px, xpx, float(gross), j - entry_i))
    return trades


def simulate_m3(
    bar: Dict[str, Any],
    k_atr: float,
    m_trail: float,
) -> List[Trade]:
    close = bar["close"]
    high, low = bar["high"], bar["low"]
    ema = ema_series(close, M3_EMA_BASE)
    atr = wilder_atr(high, low, close, M3_ATR_N)
    # dead-flat vol filter: ATR/close in bp below tiny threshold → no entry
    atr_bp = np.zeros(len(close))
    ok = close > 0
    atr_bp[ok] = atr[ok] / close[ok] * 1e4

    trades: List[Trade] = []
    pos = 0
    entry_i = 0
    entry_px = 0.0
    peak = 0.0  # favorable extreme price
    pending = 0
    warm = max(M3_EMA_BASE, M3_ATR_N) + 2
    i = warm
    while i < bar["n"] - 1:
        if pending == 2 and pos != 0:
            px = float(bar["open"][i])
            if px > 0:
                side = pos
                gross = (px - entry_px) / entry_px * 1e4 * side
                trades.append(Trade(entry_i, i, side, entry_px, px, float(gross), i - entry_i))
                pos = 0
            pending = 0
        elif pending in (+1, -1) and pos == 0:
            px = float(bar["open"][i])
            if px > 0:
                pos = pending
                entry_i = i
                entry_px = px
                peak = px
            pending = 0

        if pos != 0:
            if pos > 0:
                peak = max(peak, float(high[i]))
                stop = peak - m_trail * atr[i]
                if close[i] < stop:
                    pending = 2
            else:
                peak = min(peak, float(low[i]))
                stop = peak + m_trail * atr[i]
                if close[i] > stop:
                    pending = 2
            i += 1
            continue

        # entry: break EMA ± k*ATR, require ATR not dead-flat
        if atr[i] > 0 and atr_bp[i] >= 2.0:  # at least ~2bp ATR
            up = ema[i] + k_atr * atr[i]
            dn = ema[i] - k_atr * atr[i]
            if close[i] > up:
                pending = +1
            elif close[i] < dn:
                pending = -1
        i += 1

    if pos != 0:
        j = bar["n"] - 1
        xpx = float(bar["open"][j]) if bar["open"][j] > 0 else float(bar["close"][j])
        side = pos
        gross = (xpx - entry_px) / entry_px * 1e4 * side
        trades.append(Trade(entry_i, j, side, entry_px, xpx, float(gross), j - entry_i))
    return trades


# ---------------------------------------------------------------------------
# Metrics / gates
# ---------------------------------------------------------------------------


def trades_to_arrays(trades: Sequence[Trade]) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    if not trades:
        return (
            np.asarray([], dtype=np.int64),
            np.asarray([], dtype=np.float64),
            np.asarray([], dtype=np.int64),
        )
    e = np.asarray([t.entry_i for t in trades], dtype=np.int64)
    g = np.asarray([t.gross_bp for t in trades], dtype=np.float64)
    h = np.asarray([t.hold_bars for t in trades], dtype=np.int64)
    return e, g, h


def slice_metrics(
    entry_i: np.ndarray,
    gross: np.ndarray,
    hold: np.ndarray,
    lo: int,
    hi: int,
    c_rt: float,
    bar_hours: float,
    n_bars_slice: int,
) -> Dict[str, Any]:
    m = (entry_i >= lo) & (entry_i < hi)
    g = gross[m]
    h = hold[m]
    net = g - float(c_rt)
    n = len(net)
    wins = net[net > 0]
    losses = net[net <= 0]
    avg_win = float(wins.mean()) if len(wins) else 0.0
    avg_loss = float(losses.mean()) if len(losses) else 0.0
    payoff = (avg_win / abs(avg_loss)) if avg_loss < -1e-12 else (999.0 if avg_win > 0 else 0.0)
    hold_h = float(h.mean() * bar_hours) if n else 0.0
    time_in_mkt = float(h.sum() / max(1, n_bars_slice)) if n else 0.0
    return {
        "N": n,
        "PF": round(_pf(net), 4),
        "net_bp": round(float(net.sum()), 4) if n else 0.0,
        "WR": round(100.0 * float((net > 0).mean()), 2) if n else 0.0,
        "Avg_Win_bp": round(avg_win, 4),
        "Avg_Loss_bp": round(avg_loss, 4),
        "Payoff": round(payoff, 4),
        "Avg_Hold_h": round(hold_h, 4),
        "Time_In_Market%": round(100.0 * time_in_mkt, 2),
        "MaxDD_bp": round(_maxdd(net), 4) if n else 0.0,
        "p_value": round(_mwu_p(net), 6) if n else 1.0,
        "mean_gross_bp": round(float(g.mean()), 4) if n else 0.0,
        "nets": net,
    }


def plateau_3x3(
    train_pf: np.ndarray,
    oos_pf: np.ndarray,
    oos_n: np.ndarray,
    i: int,
    j: int,
) -> bool:
    nk, nt = train_pf.shape
    for i0 in range(max(0, i - 2), min(i + 1, nk - 2)):
        for j0 in range(max(0, j - 2), min(j + 1, nt - 2)):
            if not (i0 <= i <= i0 + 2 and j0 <= j <= j0 + 2):
                continue
            ok = True
            for di in range(3):
                for dj in range(3):
                    if not (
                        train_pf[i0 + di, j0 + dj] >= 1.10
                        and oos_pf[i0 + di, j0 + dj] >= 1.15
                        and oos_n[i0 + di, j0 + dj] >= 30
                    ):
                        ok = False
                        break
                if not ok:
                    break
            if ok:
                return True
    return False


def eval_candidate(
    *,
    arch: str,
    tf: str,
    params: Dict[str, Any],
    entry_i: np.ndarray,
    gross: np.ndarray,
    hold: np.ndarray,
    split: int,
    n: int,
    fold_edges: np.ndarray,
    bar_hours: float,
    trials_tested: int,
    plateau_flag: bool,
    c_rt: float = C_RT_PRIMARY,
) -> Dict[str, Any]:
    tr = slice_metrics(entry_i, gross, hold, 0, split, c_rt, bar_hours, split)
    oo = slice_metrics(entry_i, gross, hold, split, n, c_rt, bar_hours, n - split)
    folds = []
    for f in range(N_FOLDS):
        a, b = int(fold_edges[f]), int(fold_edges[f + 1])
        fs = slice_metrics(entry_i, gross, hold, a, b, c_rt, bar_hours, b - a)
        folds.append(
            {
                "fold": f + 1,
                "pf": fs["PF"],
                "N": fs["N"],
                "net_bp": fs["net_bp"],
                "span_bars": int(b - a),
            }
        )
    wf_pass = sum(1 for f in folds if f["pf"] > 1.0)
    p = oo["p_value"]
    adj = p * float(trials_tested)
    gate_entry = {
        "audit_schema_version": 2,
        "verdict": "PASS",
        "exec_model": EXEC_MODEL,
        "train_pf": tr["PF"],
        "oos_pf": oo["PF"],
        "oos_n": oo["N"],
        "oos_net_bp": oo["net_bp"],
        "plateau_3x3_pass": plateau_flag,
        "trials_tested": trials_tested,
        "p_value": p,
        "adjusted_p_value": adj,
        "wf_folds": folds,
    }
    ok, reasons = evaluate_v2_gates(gate_entry)
    return {
        "archetype": arch,
        "timeframe": tf,
        "params": params,
        "exec_model": EXEC_MODEL,
        "c_rt": c_rt,
        "train_pf": tr["PF"],
        "train_n": tr["N"],
        "train_net_bp": tr["net_bp"],
        "oos_pf": oo["PF"],
        "oos_n": oo["N"],
        "oos_net_bp": oo["net_bp"],
        "WR%": oo["WR"],
        "Avg_Win_bp": oo["Avg_Win_bp"],
        "Avg_Loss_bp": oo["Avg_Loss_bp"],
        "Payoff": oo["Payoff"],
        "Avg_Hold_h": oo["Avg_Hold_h"],
        "Time_In_Market%": oo["Time_In_Market%"],
        "MaxDD_bp": oo["MaxDD_bp"],
        "wf_folds": folds,
        "wf_pass": wf_pass,
        "plateau_3x3_pass": plateau_flag,
        "p_value": p,
        "adjusted_p_value": round(adj, 8),
        "trials_tested": trials_tested,
        "gate_v2_ok": bool(ok),
        "gate_v2_reasons": reasons,
        "mean_gross_bp": oo["mean_gross_bp"],
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    t_all = time.time()

    schema_summary = []
    bars_by_tf: Dict[str, Dict[str, Any]] = {}
    for tf in TIMEFRAMES:
        print(f"[mid_tf] load {tf}…", flush=True)
        bar = load_tf(tf)
        bars_by_tf[tf] = bar
        schema_summary.append(
            {
                "timeframe": tf,
                "path": bar["path"],
                "rows": bar["n"],
                "span_days": round(bar["span_days"], 3),
                "ts_min": str(bar["ts_jst"][0]),
                "ts_max": str(bar["ts_jst"][-1]),
                "median_dt_ms": bar["median_dt_ms"],
                "n_gaps_gt_2_5med": bar["n_gaps"],
                "columns": [
                    "ts_jst",
                    "ts_ms",
                    "open",
                    "high",
                    "low",
                    "close",
                    "volume",
                    "spread_bp_mean",
                    "spread_bp_med",
                    "n_trades",
                ],
            }
        )
        print(
            f"  rows={bar['n']} days={bar['span_days']:.3f} gaps={bar['n_gaps']}",
            flush=True,
        )

    # Build trial list
    trials: List[Tuple[str, str, Dict[str, Any]]] = []
    for tf in TIMEFRAMES:
        for n_e in M1_N_ENTRY:
            for er in M1_EXIT_RATIO:
                trials.append(("M1", tf, {"N_entry": n_e, "exit_ratio": er}))
        for ef in M2_EMA_FAST:
            for zt in M2_Z_TH:
                trials.append(
                    (
                        "M2",
                        tf,
                        {
                            "EMA_fast": ef,
                            "EMA_slow": int(round(ef * M2_SLOW_RATIO)),
                            "z_th": zt,
                        },
                    )
                )
        for ka in M3_K_ATR:
            for mt in M3_M_TRAIL:
                trials.append(
                    (
                        "M3",
                        tf,
                        {
                            "k_atr": ka,
                            "m_trail": mt,
                            "EMA_base": M3_EMA_BASE,
                            "ATR_n": M3_ATR_N,
                        },
                    )
                )
    trials_tested = len(trials)
    print(f"[mid_tf] trials_tested={trials_tested}", flush=True)

    # Plateau stores: (arch, tf) → grids
    plat: Dict[Tuple[str, str], Dict[str, Any]] = {}
    results: List[Dict[str, Any]] = []
    raw_trades: Dict[int, Tuple[np.ndarray, np.ndarray, np.ndarray, int, np.ndarray, float]] = {}

    for ti, (arch, tf, params) in enumerate(trials):
        if ti % 40 == 0:
            print(f"[mid_tf] sim {ti}/{trials_tested} {arch} {tf} {params}", flush=True)
        bar = bars_by_tf[tf]
        n = bar["n"]
        split = int(n * TRAIN_FRAC)
        fold_edges = np.linspace(0, n, N_FOLDS + 1, dtype=int)
        if arch == "M1":
            trades = simulate_m1(bar, int(params["N_entry"]), float(params["exit_ratio"]))
            ax = M1_N_ENTRY.index(params["N_entry"])
            ay = M1_EXIT_RATIO.index(params["exit_ratio"])
            shape = (len(M1_N_ENTRY), len(M1_EXIT_RATIO))
        elif arch == "M2":
            trades = simulate_m2(bar, int(params["EMA_fast"]), float(params["z_th"]))
            ax = M2_EMA_FAST.index(params["EMA_fast"])
            ay = M2_Z_TH.index(params["z_th"])
            shape = (len(M2_EMA_FAST), len(M2_Z_TH))
        else:
            trades = simulate_m3(bar, float(params["k_atr"]), float(params["m_trail"]))
            ax = M3_K_ATR.index(params["k_atr"])
            ay = M3_M_TRAIL.index(params["m_trail"])
            shape = (len(M3_K_ATR), len(M3_M_TRAIL))

        e_i, gross, hold = trades_to_arrays(trades)
        key = (arch, tf)
        if key not in plat:
            plat[key] = {
                "train_pf": np.full(shape, np.nan),
                "oos_pf": np.full(shape, np.nan),
                "oos_n": np.full(shape, 0.0),
            }
        tr_tmp = slice_metrics(e_i, gross, hold, 0, split, C_RT_PRIMARY, bar["bar_hours"], split)
        oo_tmp = slice_metrics(
            e_i, gross, hold, split, n, C_RT_PRIMARY, bar["bar_hours"], n - split
        )
        plat[key]["train_pf"][ax, ay] = tr_tmp["PF"]
        plat[key]["oos_pf"][ax, ay] = oo_tmp["PF"]
        plat[key]["oos_n"][ax, ay] = oo_tmp["N"]
        raw_trades[ti] = (e_i, gross, hold, split, fold_edges, bar["bar_hours"])
        # provisional — plateau filled after all cells for this grid
        results.append(
            {
                "_ti": ti,
                "archetype": arch,
                "timeframe": tf,
                "params": params,
                "_ax": ax,
                "_ay": ay,
            }
        )

    # Second pass: plateau + gate eval
    final: List[Dict[str, Any]] = []
    for stub in results:
        ti = stub["_ti"]
        arch, tf = stub["archetype"], stub["timeframe"]
        e_i, gross, hold, split, fold_edges, bar_hours = raw_trades[ti]
        n = bars_by_tf[tf]["n"]
        st = plat[(arch, tf)]
        pflag = bool(
            plateau_3x3(st["train_pf"], st["oos_pf"], st["oos_n"], stub["_ax"], stub["_ay"])
        )
        rec = eval_candidate(
            arch=arch,
            tf=tf,
            params=stub["params"],
            entry_i=e_i,
            gross=gross,
            hold=hold,
            split=split,
            n=n,
            fold_edges=fold_edges,
            bar_hours=bar_hours,
            trials_tested=trials_tested,
            plateau_flag=pflag,
            c_rt=C_RT_PRIMARY,
        )
        final.append(rec)

    passed = [r for r in final if r["gate_v2_ok"]]

    # Best per archetype
    best_by_arch: Dict[str, Any] = {}
    anatomy: Dict[str, Any] = {}
    for arch in ("M1", "M2", "M3"):
        cand = [r for r in final if r["archetype"] == arch]
        cand.sort(
            key=lambda r: (r["gate_v2_ok"], r["oos_pf"], r["oos_net_bp"], r["wf_pass"]),
            reverse=True,
        )
        best = cand[0]
        best_by_arch[arch] = best
        # find matching raw trades
        match_i = None
        for stub in results:
            if (
                stub["archetype"] == arch
                and stub["timeframe"] == best["timeframe"]
                and stub["params"] == best["params"]
            ):
                match_i = stub["_ti"]
                break
        assert match_i is not None
        e_i, gross, hold, split, fold_edges, bar_hours = raw_trades[match_i]
        n = bars_by_tf[best["timeframe"]]["n"]
        cost_table = {}
        fold_by_cost = {}
        for c in C_RT_GRID:
            oo = slice_metrics(
                e_i, gross, hold, split, n, c, bar_hours, n - split
            )
            tr = slice_metrics(e_i, gross, hold, 0, split, c, bar_hours, split)
            folds = []
            for f in range(N_FOLDS):
                a, b = int(fold_edges[f]), int(fold_edges[f + 1])
                fs = slice_metrics(e_i, gross, hold, a, b, c, bar_hours, b - a)
                folds.append(
                    {
                        "fold": f + 1,
                        "pf": fs["PF"],
                        "N": fs["N"],
                        "net_bp": fs["net_bp"],
                        "WR%": fs["WR"],
                        "MaxDD_bp": fs["MaxDD_bp"],
                    }
                )
            cost_table[str(c)] = {
                "train_pf": tr["PF"],
                "train_n": tr["N"],
                "oos_pf": oo["PF"],
                "oos_n": oo["N"],
                "oos_net_bp": oo["net_bp"],
                "WR%": oo["WR"],
                "Avg_Win_bp": oo["Avg_Win_bp"],
                "Avg_Loss_bp": oo["Avg_Loss_bp"],
                "Payoff": oo["Payoff"],
                "Avg_Hold_h": oo["Avg_Hold_h"],
                "Time_In_Market%": oo["Time_In_Market%"],
                "MaxDD_bp": oo["MaxDD_bp"],
                "p_value": oo["p_value"],
            }
            fold_by_cost[str(c)] = folds
        # spread penalty note on OOS
        bar = bars_by_tf[best["timeframe"]]
        spr = bar["spread_bp_med"][split:]
        anatomy[arch] = {
            "best": best,
            "cost_table": cost_table,
            "folds_by_cost": fold_by_cost,
            "oos_median_spread_bp": round(float(np.nanmedian(spr)), 4),
            "oos_mean_spread_bp": round(float(np.nanmean(spr)), 4),
        }

    # Verdict
    if passed:
        verdict = "GO"
    else:
        # CONDITIONAL if any near-miss: train+oos PF ok-ish and WF>=3
        near = [
            r
            for r in final
            if r["train_pf"] >= 1.10
            and r["oos_pf"] >= 1.10
            and r["oos_n"] >= 30
            and r["oos_net_bp"] > 0
            and r["wf_pass"] >= 3
        ]
        verdict = "CONDITIONAL" if near else "NO-GO"

    # fold day spans for top overall
    top = sorted(
        final,
        key=lambda r: (r["gate_v2_ok"], r["oos_pf"], r["oos_net_bp"]),
        reverse=True,
    )[0]
    top_bar = bars_by_tf[top["timeframe"]]
    fold_edges = np.linspace(0, top_bar["n"], N_FOLDS + 1, dtype=int)
    fold_meta = []
    for f in range(N_FOLDS):
        a, b = int(fold_edges[f]), int(fold_edges[f + 1])
        fold_meta.append(
            {
                "fold": f + 1,
                "span_days": round(
                    (top_bar["ts_ms"][b - 1] - top_bar["ts_ms"][a]) / 1000.0 / 86400.0, 3
                ),
                "ts_start": str(top_bar["ts_jst"][a]),
                "ts_end": str(top_bar["ts_jst"][b - 1]),
            }
        )

    report = {
        "schema": "mid_horizon_tf_v2_bt/v1",
        "exec_model": EXEC_MODEL,
        "governance_lock": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY": AUTO_APPLY,
        },
        "cost_contract": {
            "c_rt_primary_bp": C_RT_PRIMARY,
            "c_rt_sensitivity_bp": C_RT_SENS,
            "c_rt_upside_bp": C_RT_UPSIDE,
            "fill_rule": "signal_close_t_exec_open_t_plus_1",
            "position": "±1",
        },
        "dataset": {
            "source": "data/mm_research/mid_horizon_lab",
            "timeframes": list(TIMEFRAMES),
            "train_frac": TRAIN_FRAC,
            "n_folds": N_FOLDS,
            "schema_summary": schema_summary,
        },
        "grid": {
            "M1_N_entry": M1_N_ENTRY,
            "M1_exit_ratio": M1_EXIT_RATIO,
            "M2_EMA_fast": M2_EMA_FAST,
            "M2_z_th": M2_Z_TH,
            "M3_k_atr": M3_K_ATR,
            "M3_m_trail": M3_M_TRAIL,
            "trials_tested": trials_tested,
        },
        "trials_tested": trials_tested,
        "n_gate_pass": len(passed),
        "verdict": verdict,
        "best_by_archetype": {k: v for k, v in best_by_arch.items()},
        "anatomy": anatomy,
        "top_overall": top,
        "fold_meta_top_tf": fold_meta,
        "passed": passed,
        "top20": sorted(
            final, key=lambda r: (r["oos_pf"], r["oos_net_bp"]), reverse=True
        )[:20],
        "elapsed_s": round(time.time() - t_all, 1),
        "all_results": final,
    }
    OUT_JSON.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Markdown
    lines: List[str] = []
    lines.append("# Medium-Horizon TF — Promotion Gate v2 BT (49-day BTC/JPY)\n\n")
    lines.append(f"- exec_model: `{EXEC_MODEL}` | c_rt primary={C_RT_PRIMARY}bp ")
    lines.append(f"(sens {C_RT_SENS}, upside {C_RT_UPSIDE})\n")
    lines.append(f"- trials_tested: **{trials_tested}** | gate_pass: **{len(passed)}**\n")
    lines.append(f"- **Verdict: {verdict}** | elapsed {report['elapsed_s']}s\n\n")

    lines.append("## Table 1 — Schema + best M1/M2/M3\n\n")
    lines.append("| TF | rows | span_days | ts_min | ts_max | gaps |\n")
    lines.append("|---|---:|---:|---|---|---:|\n")
    for s in schema_summary:
        lines.append(
            f"| {s['timeframe']} | {s['rows']} | {s['span_days']} | {s['ts_min']} | "
            f"{s['ts_max']} | {s['n_gaps_gt_2_5med']} |\n"
        )
    lines.append("\n| Arch | TF | params | TrainPF/N | OOS_PF/N | WR% | Payoff | "
                 "Hold_h | OOS_sum | MaxDD | WF | plat | p_adj | Gate |\n")
    lines.append("|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---|---:|---|\n")
    for arch in ("M1", "M2", "M3"):
        b = best_by_arch[arch]
        lines.append(
            f"| {arch} | {b['timeframe']} | `{b['params']}` | "
            f"{b['train_pf']}/{b['train_n']} | {b['oos_pf']}/{b['oos_n']} | "
            f"{b['WR%']} | {b['Payoff']} | {b['Avg_Hold_h']} | {b['oos_net_bp']} | "
            f"{b['MaxDD_bp']} | {b['wf_pass']}/5 | {b['plateau_3x3_pass']} | "
            f"{b['adjusted_p_value']} | {'PASS' if b['gate_v2_ok'] else 'FAIL'} |\n"
        )

    lines.append("\n## Table 2 — 5-Fold WF for best-per-arch at c_rt=1.50/2.50/3.00\n\n")
    for arch in ("M1", "M2", "M3"):
        an = anatomy[arch]
        b = an["best"]
        lines.append(f"### {arch} ({b['timeframe']} `{b['params']}`)\n\n")
        lines.append("| c_rt | Fold | PF | N | net_bp | WR% | MaxDD |\n")
        lines.append("|---:|---:|---:|---:|---:|---:|---:|\n")
        for c in C_RT_GRID:
            for fr in an["folds_by_cost"][str(c)]:
                lines.append(
                    f"| {c} | {fr['fold']} | {fr['pf']} | {fr['N']} | {fr['net_bp']} | "
                    f"{fr['WR%']} | {fr['MaxDD_bp']} |\n"
                )
        lines.append("\nCost summary OOS:\n\n")
        lines.append("| c_rt | TrainPF | OOS_PF | OOS_N | OOS_net | WR% | Payoff | Hold_h | MaxDD |\n")
        lines.append("|---:|---:|---:|---:|---:|---:|---:|---:|---:|\n")
        for c in C_RT_GRID:
            ct = an["cost_table"][str(c)]
            lines.append(
                f"| {c} | {ct['train_pf']} | {ct['oos_pf']} | {ct['oos_n']} | "
                f"{ct['oos_net_bp']} | {ct['WR%']} | {ct['Payoff']} | "
                f"{ct['Avg_Hold_h']} | {ct['MaxDD_bp']} |\n"
            )
        lines.append(
            f"\nOOS spread_bp_med median={an['oos_median_spread_bp']} "
            f"mean={an['oos_mean_spread_bp']}\n\n"
        )

    lines.append("## Table 3 — Governance\n\n")
    lines.append("- audit_agent_work.py: run post-hoc (see report)\n")
    lines.append(f"- Verdict: **{verdict}**\n")
    if not passed:
        b = top
        lines.append(
            f"- Best attempt: {b['archetype']} {b['timeframe']} {b['params']} "
            f"reasons={b['gate_v2_reasons']}\n"
        )
    lines.append(
        f"\nGovernance: WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY={AUTO_APPLY}\n"
    )

    OUT_MD.write_text("".join(lines), encoding="utf-8")
    print(
        f"[mid_tf] DONE verdict={verdict} pass={len(passed)} "
        f"elapsed={report['elapsed_s']}s → {OUT_MD}",
        flush=True,
    )


if __name__ == "__main__":
    main()
