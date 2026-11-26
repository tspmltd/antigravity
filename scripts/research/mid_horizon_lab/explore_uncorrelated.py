#!/usr/bin/env python3
"""Strict mid-horizon uncorrelated strategy search (30m–4h).

- Single position only
- Round-trip taker cost -3.0bp on every trade
- Causal IS/OOS (train max_ts < test min_ts)
- Families: donchian_trail / trend_ema_mom / session_window + meanrev_bb_ref
- corr_vs_meanrev on daily PnL

WIRE=NO / ENFORCE=0 / LIVE=OFF / AUTO_APPLY_LIVE=False
Does NOT append experiment_ledger.jsonl.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.research.mid_horizon_lab.common import (  # noqa: E402
    ROUND_TRIP_COST_BP,
    apply_round_trip_cost,
    corr_daily,
    daily_pnl_series,
    oos_gate,
    p_value_greater_zero,
    score_pnls,
    time_split_by_ts,
)

DEFAULT_DIR = ROOT / "data" / "mm_research" / "mid_horizon_lab"


@dataclass
class Trade:
    side: int  # +1 long / -1 short
    entry_i: int
    exit_i: int
    entry_ts: int
    exit_ts: int
    pnl_bp: float
    reason: str


def _atr(high: np.ndarray, low: np.ndarray, close: np.ndarray, n: int) -> np.ndarray:
    prev = np.roll(close, 1)
    prev[0] = close[0]
    tr = np.maximum(high - low, np.maximum(np.abs(high - prev), np.abs(low - prev)))
    out = np.full_like(tr, np.nan, dtype=np.float64)
    if len(tr) < n:
        return out
    csum = np.cumsum(tr)
    out[n - 1] = csum[n - 1] / n
    for i in range(n, len(tr)):
        out[i] = out[i - 1] + (tr[i] - tr[i - n]) / n
    return out


def _ema(x: np.ndarray, span: int) -> np.ndarray:
    out = np.full_like(x, np.nan, dtype=np.float64)
    if len(x) == 0:
        return out
    alpha = 2.0 / (span + 1.0)
    out[0] = x[0]
    for i in range(1, len(x)):
        out[i] = alpha * x[i] + (1.0 - alpha) * out[i - 1]
    return out


def simulate_path(
    *,
    side_signal: np.ndarray,
    close: np.ndarray,
    high: np.ndarray,
    low: np.ndarray,
    ts: np.ndarray,
    allow_mask: np.ndarray,
    trail_bp: Optional[float] = None,
    trail_atr_mult: Optional[float] = None,
    atr: Optional[np.ndarray] = None,
    max_hold: int,
    cost_bp: float = ROUND_TRIP_COST_BP,
    exit_to_mid: bool = False,
    mid_line: Optional[np.ndarray] = None,
    max_gap_ms: Optional[int] = None,
    gap_action: str = "skip",
) -> List[Trade]:
    """Causal single-position simulator.

    Signal at bar i uses only info <= i; entry at close[i]; exit checked from i+1.
    If max_gap_ms is set (or auto-detected), trades whose holding window bridges
    across missing bar intervals > max_gap_ms are skipped (gap_action='skip')
    or force-closed (gap_action='cut').
    """
    n = len(close)
    if n == 0:
        return []

    # Auto-detect max_gap_ms if not provided
    if max_gap_ms is None and len(ts) > 1:
        diffs = np.diff(ts[: min(len(ts), 200)])
        med_step = float(np.median(diffs)) if len(diffs) > 0 else 300_000.0
        if med_step <= 60_000.0:
            max_gap_ms = 600_000  # 10 min for 1m bars
        else:
            max_gap_ms = int(med_step * 1.8)

    trades: List[Trade] = []
    i = 0
    while i < n:
        if not allow_mask[i]:
            i += 1
            continue
        side = int(side_signal[i])
        if side == 0:
            i += 1
            continue
        entry_i = i
        entry_px = float(close[i])
        if not math.isfinite(entry_px) or entry_px <= 0:
            i += 1
            continue

        extreme = entry_px
        exit_i = min(n - 1, entry_i + max_hold)
        reason = "MAX_HOLD"
        crossed_gap = False
        gap_at_j = None
        for j in range(entry_i + 1, min(n, entry_i + max_hold + 1)):
            if max_gap_ms is not None and max_gap_ms > 0 and (ts[j] - ts[j - 1] > max_gap_ms):
                crossed_gap = True
                gap_at_j = j
                break
            px = float(close[j])
            if not math.isfinite(px):
                continue
            if side > 0:
                extreme = max(extreme, float(high[j]))
                stop = None
                if trail_bp is not None:
                    stop = extreme * (1.0 - trail_bp / 10000.0)
                if trail_atr_mult is not None and atr is not None and math.isfinite(atr[j]):
                    s2 = extreme - trail_atr_mult * float(atr[j])
                    stop = s2 if stop is None else max(stop, s2)
                if stop is not None and px <= stop:
                    exit_i = j
                    reason = "TRAIL"
                    break
                if exit_to_mid and mid_line is not None and math.isfinite(mid_line[j]):
                    if px >= float(mid_line[j]):
                        exit_i = j
                        reason = "MEAN_TOUCH"
                        break
            else:
                extreme = min(extreme, float(low[j]))
                stop = None
                if trail_bp is not None:
                    stop = extreme * (1.0 + trail_bp / 10000.0)
                if trail_atr_mult is not None and atr is not None and math.isfinite(atr[j]):
                    s2 = extreme + trail_atr_mult * float(atr[j])
                    stop = s2 if stop is None else min(stop, s2)
                if stop is not None and px >= stop:
                    exit_i = j
                    reason = "TRAIL"
                    break
                if exit_to_mid and mid_line is not None and math.isfinite(mid_line[j]):
                    if px <= float(mid_line[j]):
                        exit_i = j
                        reason = "MEAN_TOUCH"
                        break

        if crossed_gap:
            if gap_action == "skip":
                # Invalidate / skip trade bridging across missing data gap
                i = gap_at_j if gap_at_j is not None else entry_i + 1
                continue
            elif gap_action == "cut":
                exit_i = max(entry_i, (gap_at_j - 1) if gap_at_j is not None else entry_i)
                reason = "GAP_CUT"

        exit_px = float(close[exit_i])
        gross = side * ((exit_px / entry_px) - 1.0) * 10000.0
        pnl = apply_round_trip_cost(gross, cost_bp)
        trades.append(
            Trade(
                side=side,
                entry_i=entry_i,
                exit_i=exit_i,
                entry_ts=int(ts[entry_i]),
                exit_ts=int(ts[exit_i]),
                pnl_bp=float(pnl),
                reason=reason,
            )
        )
        # no overlapping entries
        i = exit_i + 1
    return trades


def eval_trades(
    trades: Sequence[Trade], split_mask: np.ndarray
) -> Tuple[Dict[str, Any], float, List[Trade]]:
    sel = [t for t in trades if bool(split_mask[t.entry_i])]
    pnls = [t.pnl_bp for t in sel]
    sc = score_pnls(pnls)
    p = p_value_greater_zero(pnls)
    sc["p_pnl"] = p
    return sc, p, sel


def load_bars(path: Path) -> pd.DataFrame:
    df = pd.read_parquet(path)
    df = df.sort_values("ts_ms").reset_index(drop=True)
    return df


def arrays_from(df: pd.DataFrame) -> Dict[str, np.ndarray]:
    return {
        "ts": df["ts_ms"].to_numpy(dtype=np.int64),
        "open": df["open"].to_numpy(dtype=np.float64),
        "high": df["high"].to_numpy(dtype=np.float64),
        "low": df["low"].to_numpy(dtype=np.float64),
        "close": df["close"].to_numpy(dtype=np.float64),
        "volume": df["volume"].to_numpy(dtype=np.float64),
        "buy_vol": df["buy_vol"].to_numpy(dtype=np.float64),
        "sell_vol": df["sell_vol"].to_numpy(dtype=np.float64),
        "taker_imb": df["taker_imb"].to_numpy(dtype=np.float64),
    }


def jst_hour(ts_ms: np.ndarray) -> np.ndarray:
    # UTC+9
    return ((ts_ms // 1000 + 9 * 3600) % 86400) // 3600


def run_meanrev_bb(
    a: Dict[str, np.ndarray],
    *,
    win: int = 40,
    k: float = 2.5,
    max_hold: int = 30,
    allow: np.ndarray,
) -> List[Trade]:
    close = a["close"]
    n = len(close)
    mid = np.full(n, np.nan)
    std = np.full(n, np.nan)
    # causal rolling
    for i in range(win - 1, n):
        w = close[i - win + 1 : i + 1]
        mid[i] = float(np.mean(w))
        std[i] = float(np.std(w, ddof=0))
    upper = mid + k * std
    lower = mid - k * std
    sig = np.zeros(n, dtype=np.int8)
    for i in range(win, n):
        if not math.isfinite(lower[i]) or not math.isfinite(upper[i]):
            continue
        # use prior bar band vs current close — still causal if band uses <=i
        if close[i] < lower[i]:
            sig[i] = 1
        elif close[i] > upper[i]:
            sig[i] = -1
    return simulate_path(
        side_signal=sig,
        close=close,
        high=a["high"],
        low=a["low"],
        ts=a["ts"],
        allow_mask=allow,
        trail_bp=None,
        max_hold=max_hold,
        exit_to_mid=True,
        mid_line=mid,
    )


def run_donchian(
    a: Dict[str, np.ndarray],
    *,
    lookback: int,
    trail_bp: float,
    max_hold: int,
    flow_confirm: bool,
    allow: np.ndarray,
) -> List[Trade]:
    high, low, close = a["high"], a["low"], a["close"]
    imb = a["taker_imb"]
    n = len(close)
    sig = np.zeros(n, dtype=np.int8)
    for i in range(lookback, n):
        # breakout vs prior lookback window EXCLUDING current bar (causal)
        hh = float(np.max(high[i - lookback : i]))
        ll = float(np.min(low[i - lookback : i]))
        long_ok = close[i] > hh
        short_ok = close[i] < ll
        if flow_confirm:
            if long_ok and (not math.isfinite(imb[i]) or imb[i] <= 0):
                long_ok = False
            if short_ok and (not math.isfinite(imb[i]) or imb[i] >= 0):
                short_ok = False
        if long_ok:
            sig[i] = 1
        elif short_ok:
            sig[i] = -1
    return simulate_path(
        side_signal=sig,
        close=close,
        high=high,
        low=low,
        ts=a["ts"],
        allow_mask=allow,
        trail_bp=trail_bp,
        max_hold=max_hold,
    )


def run_trend_ema(
    a: Dict[str, np.ndarray],
    *,
    fast: int,
    slow: int,
    vol_mult: float,
    trail_bp: float,
    max_hold: int,
    allow: np.ndarray,
) -> List[Trade]:
    close = a["close"]
    vol = a["volume"]
    n = len(close)
    ema_f = _ema(close, fast)
    ema_s = _ema(close, slow)
    # causal vol SMA
    vol_sma = np.full(n, np.nan)
    w = 20
    for i in range(w - 1, n):
        vol_sma[i] = float(np.mean(vol[i - w + 1 : i + 1]))
    sig = np.zeros(n, dtype=np.int8)
    for i in range(max(slow, w), n):
        if not (math.isfinite(ema_f[i]) and math.isfinite(ema_s[i]) and math.isfinite(vol_sma[i])):
            continue
        vol_ok = vol[i] >= vol_mult * vol_sma[i]
        # crossover / alignment using current EMAs (updated with close[i])
        if ema_f[i] > ema_s[i] and ema_f[i - 1] <= ema_s[i - 1] and vol_ok:
            sig[i] = 1
        elif ema_f[i] < ema_s[i] and ema_f[i - 1] >= ema_s[i - 1] and vol_ok:
            sig[i] = -1
    return simulate_path(
        side_signal=sig,
        close=close,
        high=a["high"],
        low=a["low"],
        ts=a["ts"],
        allow_mask=allow,
        trail_bp=trail_bp,
        max_hold=max_hold,
    )


def run_session(
    a: Dict[str, np.ndarray],
    *,
    hours: Sequence[int],
    side_mode: str,
    lookback: int,
    trail_bp: float,
    max_hold: int,
    allow: np.ndarray,
) -> List[Trade]:
    """Session window drift: enter in given JST hours in direction of recent momentum."""
    close = a["close"]
    ts = a["ts"]
    hh = jst_hour(ts)
    n = len(close)
    sig = np.zeros(n, dtype=np.int8)
    hour_set = set(int(h) for h in hours)
    for i in range(lookback, n):
        if int(hh[i]) not in hour_set:
            continue
        # only first bar of the hour to avoid spam
        if i > 0 and int(hh[i]) == int(hh[i - 1]):
            continue
        mom = close[i] / close[i - lookback] - 1.0
        if side_mode == "long_only":
            if mom > 0:
                sig[i] = 1
        elif side_mode == "short_only":
            if mom < 0:
                sig[i] = -1
        else:  # follow
            if mom > 0:
                sig[i] = 1
            elif mom < 0:
                sig[i] = -1
    return simulate_path(
        side_signal=sig,
        close=close,
        high=a["high"],
        low=a["low"],
        ts=ts,
        allow_mask=allow,
        trail_bp=trail_bp,
        max_hold=max_hold,
    )


def run_trend_breakout_atr(
    a: Dict[str, np.ndarray],
    *,
    lookback: int,
    trend_filter_ema: int,
    vol_mult: float,
    trail_atr_mult: float,
    max_hold: int,
    allow: np.ndarray,
) -> List[Trade]:
    high, low, close, vol = a["high"], a["low"], a["close"], a["volume"]
    n = len(close)
    ema = _ema(close, trend_filter_ema)
    atr = _atr(high, low, close, 14)
    vol_sma = np.full(n, np.nan)
    w = 20
    for i in range(w - 1, n):
        vol_sma[i] = float(np.mean(vol[i - w + 1 : i + 1]))
    sig = np.zeros(n, dtype=np.int8)
    for i in range(max(lookback, trend_filter_ema, w), n):
        if not (math.isfinite(ema[i]) and math.isfinite(vol_sma[i])):
            continue
        hh = float(np.max(high[i - lookback : i]))
        ll = float(np.min(low[i - lookback : i]))
        vol_ok = vol[i] >= vol_mult * vol_sma[i]
        if close[i] > hh and close[i] > ema[i] and vol_ok:
            sig[i] = 1
        elif close[i] < ll and close[i] < ema[i] and vol_ok:
            sig[i] = -1
    return simulate_path(
        side_signal=sig,
        close=close,
        high=high,
        low=low,
        ts=a["ts"],
        allow_mask=allow,
        trail_bp=None,
        trail_atr_mult=trail_atr_mult,
        atr=atr,
        max_hold=max_hold,
    )


def load_fleet_dailies() -> Dict[str, Dict[str, float]]:
    """Daily PnL series from existing dryrun paired ledgers (correlation baseline)."""
    fleet_paths = {
        "MS1": ROOT / "data/mm_research/ms1_s2_exit_lead/paired_ledger.jsonl",
        "TF2B": ROOT / "data/mm_research/tf2b_wobi_dryrun/paired_ledger.jsonl",
        "ABS1": ROOT / "data/mm_research/abs1_wobi_honest_dryrun/paired_ledger.jsonl",
        "WOBIMM4x2": ROOT / "data/mm_research/wobimm4x2_honest_dryrun/paired_ledger.jsonl",
    }
    out: Dict[str, Dict[str, float]] = {}
    for name, p in fleet_paths.items():
        if not p.exists():
            continue
        d: Dict[str, float] = {}
        with p.open("r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                ts = float(rec.get("ts") or rec.get("fill_ts") or 0.0)
                if ts <= 0:
                    continue
                if ts > 100_000_000_000.0:  # ms → s
                    ts /= 1000.0
                pnl = float(rec.get("pnl_bp_net", rec.get("pnl_bp", 0.0)))
                sec = ts + 32400  # JST offset seconds
                day = int(sec // 86400)
                key = str(np.datetime64(day, "D"))
                d[key] = d.get(key, 0.0) + pnl
        out[name] = d
    return out


def package_result(
    name: str,
    family: str,
    trades: List[Trade],
    is_m: np.ndarray,
    oos_m: np.ndarray,
    ref_daily: Dict[str, float],
    params: Dict[str, Any],
    fleet_dailies: Optional[Dict[str, Dict[str, float]]] = None,
) -> Dict[str, Any]:
    is_sc, is_p, is_tr = eval_trades(trades, is_m)
    oos_sc, oos_p, oos_tr = eval_trades(trades, oos_m)
    daily_oos = daily_pnl_series(
        [t.entry_ts for t in oos_tr], [t.pnl_bp for t in oos_tr]
    )
    daily_all = daily_pnl_series(
        [t.entry_ts for t in trades], [t.pnl_bp for t in trades]
    )
    corr = corr_daily(daily_oos, ref_daily)
    passed = oos_gate(oos_sc, oos_p)

    if fleet_dailies is None:
        fleet_dailies = load_fleet_dailies()

    fleet_corrs: Dict[str, Any] = {}
    fleet_uncorr = True
    if fleet_dailies:
        for fname, fseries in fleet_dailies.items():
            c = corr_daily(daily_all, fseries)
            fleet_corrs[f"corr_vs_{fname}"] = c
            if c is not None and abs(float(c)) >= 0.25:
                fleet_uncorr = False

    # Dual stability (informational): IS & OOS both N>=20 ∧ med>0 ∧ L3>0 ∧ PF>1.2
    def _stable(sc: Dict[str, Any]) -> bool:
        return bool(
            sc.get("N", 0) >= 20
            and sc.get("median_bp", 0) > 0
            and (sc.get("leave_top3_net_bp") or sc.get("L3") or 0) > 0
            and sc.get("PF", 0) > 1.2
        )

    is_stable = _stable(is_sc)
    oos_stable = _stable(oos_sc)

    hold_hours = [(t.exit_ts - t.entry_ts) / 3600_000.0 for t in trades]
    avg_hold = float(np.mean(hold_hours)) if hold_hours else 0.0
    med_hold = float(np.median(hold_hours)) if hold_hours else 0.0

    out: Dict[str, Any] = {
        "name": name,
        "family": family,
        "params": params,
        "holding_hours": {
            "avg": round(avg_hold, 2),
            "median": round(med_hold, 2),
        },
        "IS": {**is_sc, "p_pnl": is_p},
        "OOS": {**oos_sc, "p_pnl": oos_p},
        "OOS_pass": bool(passed),
        "IS_stable": is_stable,
        "OOS_stable": oos_stable,
        "dual_stable": is_stable and oos_stable,
        "corr_vs_meanrev": corr,
        "uncorrelated_ok": (corr is not None and abs(float(corr)) < 0.3),
    }
    out.update(fleet_corrs)
    out["fleet_uncorrelated"] = fleet_uncorr
    return out


def explore(bars_dir: Path) -> Dict[str, Any]:
    df1 = load_bars(bars_dir / "bars_1m.parquet")
    df5 = load_bars(bars_dir / "bars_5m.parquet")
    df15 = load_bars(bars_dir / "bars_15m.parquet") if (bars_dir / "bars_15m.parquet").exists() else None
    df30 = load_bars(bars_dir / "bars_30m.parquet") if (bars_dir / "bars_30m.parquet").exists() else None
    df1h = load_bars(bars_dir / "bars_1h.parquet")


    a5 = arrays_from(df5)
    a1 = arrays_from(df1)
    a1h = arrays_from(df1h)
    a15 = arrays_from(df15) if df15 is not None else None
    a30 = arrays_from(df30) if df30 is not None else None

    is_m5, oos_m5, train_max, test_min = time_split_by_ts(a5["ts"])
    is_m1, oos_m1, _, _ = time_split_by_ts(a1["ts"])
    is_m1h, oos_m1h, _, _ = time_split_by_ts(a1h["ts"])
    if a15 is not None:
        is_m15, oos_m15, _, _ = time_split_by_ts(a15["ts"])
        allow15 = np.ones(len(a15["ts"]), dtype=bool)
    if a30 is not None:
        is_m30, oos_m30, _, _ = time_split_by_ts(a30["ts"])
        allow30 = np.ones(len(a30["ts"]), dtype=bool)

    allow5 = np.ones(len(a5["ts"]), dtype=bool)
    allow1 = np.ones(len(a1["ts"]), dtype=bool)
    allow1h = np.ones(len(a1h["ts"]), dtype=bool)

    # Reference mean-reversion on 5m
    ref_trades = run_meanrev_bb(a5, win=40, k=2.5, max_hold=24, allow=allow5)
    _, _, ref_oos = eval_trades(ref_trades, oos_m5)
    ref_daily = daily_pnl_series(
        [t.entry_ts for t in ref_oos], [t.pnl_bp for t in ref_oos]
    )
    results: List[Dict[str, Any]] = []

    ref_pkg = package_result(
        "meanrev_bb_ref_5m_w40_k2.5",
        "meanrev_bb_ref",
        ref_trades,
        is_m5,
        oos_m5,
        ref_daily,
        {"tf": "5m", "win": 40, "k": 2.5, "max_hold": 24},
            )
    ref_pkg["corr_vs_meanrev"] = 1.0
    ref_pkg["uncorrelated_ok"] = False
    results.append(ref_pkg)

    # 1m meanrev reference
    mr1 = run_meanrev_bb(a1, win=60, k=2.5, max_hold=60, allow=allow1)
    results.append(
        package_result(
            "meanrev_bb_ref_1m_w60_k2.5",
            "meanrev_bb_ref",
            mr1,
            is_m1,
            oos_m1,
            ref_daily,
            {"tf": "1m", "win": 60, "k": 2.5, "max_hold": 60},
                    )
    )

    # --- Trend Breakout ATR (30m, 15m, 1h) ---
    if a30 is not None:
        for lb in [8, 10, 14, 20]:
            for tf_ema in [50, 100]:
                for v_mult in [1.0, 1.2, 1.5]:
                    for trail_atr in [2.0, 2.5, 3.0]:
                        for mh in [6, 12, 18, 24]:  # 3h, 6h, 9h, 12h max hold on 30m
                            tr = run_trend_breakout_atr(
                                a30,
                                lookback=lb,
                                trend_filter_ema=tf_ema,
                                vol_mult=v_mult,
                                trail_atr_mult=trail_atr,
                                max_hold=mh,
                                allow=allow30,
                            )
                            name = f"trend_bo_atr_30m_lb{lb}_ema{tf_ema}_v{v_mult}_atr{trail_atr}_mh{mh}"
                            results.append(
                                package_result(
                                    name,
                                    "trend_breakout_atr",
                                    tr,
                                    is_m30,
                                    oos_m30,
                                    ref_daily,
                                    {
                                        "tf": "30m",
                                        "lookback": lb,
                                        "trend_filter_ema": tf_ema,
                                        "vol_mult": v_mult,
                                        "trail_atr_mult": trail_atr,
                                        "max_hold": mh,
                                    },
                                                                    )
                            )

    if a15 is not None:
        for lb in [10, 16, 24]:
            for tf_ema in [50, 100]:
                for v_mult in [1.0, 1.2]:
                    for trail_atr in [2.0, 2.5]:
                        for mh in [8, 16, 24]:  # 2h, 4h, 6h max hold on 15m
                            tr = run_trend_breakout_atr(
                                a15,
                                lookback=lb,
                                trend_filter_ema=tf_ema,
                                vol_mult=v_mult,
                                trail_atr_mult=trail_atr,
                                max_hold=mh,
                                allow=allow15,
                            )
                            name = f"trend_bo_atr_15m_lb{lb}_ema{tf_ema}_v{v_mult}_atr{trail_atr}_mh{mh}"
                            results.append(
                                package_result(
                                    name,
                                    "trend_breakout_atr",
                                    tr,
                                    is_m15,
                                    oos_m15,
                                    ref_daily,
                                    {
                                        "tf": "15m",
                                        "lookback": lb,
                                        "trend_filter_ema": tf_ema,
                                        "vol_mult": v_mult,
                                        "trail_atr_mult": trail_atr,
                                        "max_hold": mh,
                                    },
                                                                    )
                            )

    for lb in [6, 10, 16]:
        for tf_ema in [24, 50]:
            for trail_atr in [2.0, 2.5]:
                for mh in [4, 8, 12]:  # 4h, 8h, 12h max hold on 1h
                    tr = run_trend_breakout_atr(
                        a1h,
                        lookback=lb,
                        trend_filter_ema=tf_ema,
                        vol_mult=1.0,
                        trail_atr_mult=trail_atr,
                        max_hold=mh,
                        allow=allow1h,
                    )
                    name = f"trend_bo_atr_1h_lb{lb}_ema{tf_ema}_atr{trail_atr}_mh{mh}"
                    results.append(
                        package_result(
                            name,
                            "trend_breakout_atr",
                            tr,
                            is_m1h,
                            oos_m1h,
                            ref_daily,
                            {
                                "tf": "1h",
                                "lookback": lb,
                                "trend_filter_ema": tf_ema,
                                "vol_mult": 1.0,
                                "trail_atr_mult": trail_atr,
                                "max_hold": mh,
                            },
                                                    )
                    )

    # --- donchian_trail (baseline) ---
    for tf_name, arr, allow, is_m, oos_m, hold_grid, lb_grid in [
        ("5m", a5, allow5, is_m5, oos_m5, [48, 72, 96], [12, 24, 36]),
        ("1h", a1h, allow1h, is_m1h, oos_m1h, [4, 8, 12], [6, 12, 24]),
    ]:
        for lb in lb_grid:
            for trail in (30.0, 50.0):
                for mh in hold_grid:
                    for flow in (True, False):
                        tr = run_donchian(
                            arr,
                            lookback=lb,
                            trail_bp=trail,
                            max_hold=mh,
                            flow_confirm=flow,
                            allow=allow,
                        )
                        name = (
                            f"donchian_trail_{tf_name}_lb{lb}_tr{int(trail)}"
                            f"_mh{mh}_flow{int(flow)}"
                        )
                        results.append(
                            package_result(
                                name,
                                "donchian_trail",
                                tr,
                                is_m,
                                oos_m,
                                ref_daily,
                                {
                                    "tf": tf_name,
                                    "lookback": lb,
                                    "trail_bp": trail,
                                    "max_hold": mh,
                                    "flow_confirm": flow,
                                },
                                                            )
                        )

    # --- trend_ema_mom ---
    for fast, slow in ((8, 21), (12, 36), (5, 20)):
        for vol_mult in (1.0, 1.5):
            for trail in (30.0, 50.0):
                for mh in (48, 72, 96):
                    tr = run_trend_ema(
                        a5,
                        fast=fast,
                        slow=slow,
                        vol_mult=vol_mult,
                        trail_bp=trail,
                        max_hold=mh,
                        allow=allow5,
                    )
                    results.append(
                        package_result(
                            f"trend_ema_mom_5m_f{fast}_s{slow}_v{vol_mult}_tr{int(trail)}_mh{mh}",
                            "trend_ema_mom",
                            tr,
                            is_m5,
                            oos_m5,
                            ref_daily,
                            {
                                "tf": "5m",
                                "fast": fast,
                                "slow": slow,
                                "vol_mult": vol_mult,
                                "trail_bp": trail,
                                "max_hold": mh,
                            },
                                                    )
                    )

    for fast, slow in ((3, 8), (5, 15)):
        for mh in (4, 8, 12):
            tr = run_trend_ema(
                a1h,
                fast=fast,
                slow=slow,
                vol_mult=1.2,
                trail_bp=50.0,
                max_hold=mh,
                allow=allow1h,
            )
            results.append(
                package_result(
                    f"trend_ema_mom_1h_f{fast}_s{slow}_tr50_mh{mh}",
                    "trend_ema_mom",
                    tr,
                    is_m1h,
                    oos_m1h,
                    ref_daily,
                    {
                        "tf": "1h",
                        "fast": fast,
                        "slow": slow,
                        "vol_mult": 1.2,
                        "trail_bp": 50.0,
                        "max_hold": mh,
                    },
                                    )
            )

    # --- session_window ---
    sessions = {
        "tokyo_open": [9],
        "nakane": [10],
        "europe": [16, 17],
        "ny": [22, 23, 0, 1],
    }
    for sname, hours in sessions.items():
        for side_mode in ("follow", "long_only"):
            for lb in (6, 12):
                for trail in (30.0, 50.0):
                    for mh in (12, 24, 36):
                        tr = run_session(
                            a5,
                            hours=hours,
                            side_mode=side_mode,
                            lookback=lb,
                            trail_bp=trail,
                            max_hold=mh,
                            allow=allow5,
                        )
                        results.append(
                            package_result(
                                f"session_window_{sname}_{side_mode}_lb{lb}_tr{int(trail)}_mh{mh}",
                                "session_window",
                                tr,
                                is_m5,
                                oos_m5,
                                ref_daily,
                                {
                                    "tf": "5m",
                                    "session": sname,
                                    "hours_jst": list(hours),
                                    "side_mode": side_mode,
                                    "lookback": lb,
                                    "trail_bp": trail,
                                    "max_hold": mh,
                                },
                                                            )
                        )

    # Rank: OOS pass first, then uncorrelated (|r|<0.30), then L3 high, then sum_bp high
    def rank_key(r: Dict[str, Any]) -> Tuple:
        o = r.get("OOS") or {}
        l3 = o.get("leave_top3_net_bp")
        uncorr_ok = 0 if r.get("uncorrelated_ok") else 1
        return (
            0 if r.get("OOS_pass") else 1,
            uncorr_ok,
            -float(l3) if l3 is not None else 1e18,
            -float(o.get("sum_bp") or -1e18),
        )

    results_sorted = sorted(results, key=rank_key)
    passes = [r for r in results_sorted if r.get("OOS_pass")]
    top = results_sorted[:30]

    by_family_best: Dict[str, Dict[str, Any]] = {}
    for r in results_sorted:
        fam = str(r.get("family"))
        if fam not in by_family_best:
            by_family_best[fam] = r

    dual_stable = [r for r in results_sorted if r.get("dual_stable")]

    return {
        "WIRE": WIRE,
        "ENFORCE": ENFORCE,
        "LIVE": LIVE,
        "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        "cost_model": {
            "round_trip_bp": ROUND_TRIP_COST_BP,
            "entry_bp": 1.5,
            "exit_bp": 1.5,
        },
        "dual_stability_gate": "IS & OOS both N>=20 ∧ median_bp>0 ∧ L3>0 ∧ PF>1.2",
        "n_dual_stable": len(dual_stable),
        "dual_stable_candidates": dual_stable,
        "split": {
            "tf": "5m_primary",
            "train_max_ts": train_max,
            "test_min_ts": test_min,
            "assert_train_max_lt_test_min": bool(train_max < test_min),
        },
        "bars": {
            "n_1m": int(len(df1)),
            "n_5m": int(len(df5)),
            "n_15m": int(len(df15)) if df15 is not None else 0,
            "n_30m": int(len(df30)) if df30 is not None else 0,
            "n_1h": int(len(df1h)),
            "min_ts_jst": str(df5["ts_jst"].iloc[0]) if len(df5) else None,
            "max_ts_jst": str(df5["ts_jst"].iloc[-1]) if len(df5) else None,
        },
        "n_candidates": len(results),
        "n_oos_pass": len(passes),
        "passes": passes,
        "top_candidates": top,
        "by_family_best": by_family_best,
        "gate": "OOS N>=30 ∧ median_bp>0 ∧ L3>0 ∧ PF>1.2 ∧ p_pnl<0.05; cost=-3.0bp RT; uncorr |r|<0.25",
    }


def main(argv: Optional[List[str]] = None) -> int:
    os.environ.setdefault("DISABLE_DISCORD_NOTIFY", "1")
    ap = argparse.ArgumentParser()
    ap.add_argument("--bars-dir", type=Path, default=DEFAULT_DIR)
    ap.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_DIR / "exploration_report.json",
    )
    args = ap.parse_args(argv)
    t0 = time.time()
    print(
        f"[explore] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} "
        f"cost_rt={ROUND_TRIP_COST_BP}bp",
        flush=True,
    )
    report = explore(args.bars_dir)
    report["elapsed_sec"] = round(time.time() - t0, 3)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    # sanitize inf for JSON
    def _san(o: Any) -> Any:
        if isinstance(o, float):
            if not math.isfinite(o):
                return None
            return o
        if isinstance(o, dict):
            return {k: _san(v) for k, v in o.items()}
        if isinstance(o, list):
            return [_san(v) for v in o]
        return o

    report = _san(report)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[explore] n_candidates={report['n_candidates']} "
        f"n_oos_pass={report['n_oos_pass']} elapsed={report['elapsed_sec']}s",
        flush=True,
    )
    print(f"[explore] n_dual_stable={report.get('n_dual_stable', 0)}", flush=True)
    for r in (report.get("passes") or report.get("top_candidates") or [])[:20]:
        o = r["OOS"]
        is_sc = r["IS"]
        h = r.get("holding_hours", {})
        c_ref = r.get("corr_vs_meanrev")
        c_ref_s = f"{c_ref:+.3f}" if c_ref is not None else "N/A"
        print(
            f"  {r['name'][:50]:50s} | OOS_pass={str(r['OOS_pass']):5s} | "
            f"IS(N={is_sc.get('N'):2d} med={is_sc.get('median_bp', 0):+5.1f} L3={is_sc.get('L3', 0):+6.1f} PF={is_sc.get('PF', 0):.2f}) | "
            f"OOS(N={o.get('N'):2d} med={o.get('median_bp', 0):+5.1f} L3={o.get('L3', 0):+6.1f} PF={o.get('PF', 0):.2f} p={o.get('p_pnl', 1):.4f}) | "
            f"hold={h.get('avg', 0):.1f}h | corr_meanrev={c_ref_s} uncorr={r.get('uncorrelated_ok')} dual_stable={r.get('dual_stable')}",
            flush=True,
        )
    print(f"[explore] wrote {args.out}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
