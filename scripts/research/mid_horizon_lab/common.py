"""Shared metrics / cost / gates for mid-horizon lab (offline only)."""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
from scipy import stats

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

ROUND_TRIP_COST_BP = 3.0  # entry -1.5 + exit -1.5 taker
ENTRY_COST_BP = 1.5
EXIT_COST_BP = 1.5

PASS_MIN_N = 30
PASS_MIN_MED = 0.0
PASS_MIN_L3 = 0.0
PASS_MIN_PF = 1.2
PASS_MAX_P = 0.05


def apply_round_trip_cost(gross_bp: float, cost_bp: float = ROUND_TRIP_COST_BP) -> float:
    """Deduct round-trip taker cost from gross pnl (bp)."""
    return float(gross_bp) - float(cost_bp)


def score_pnls(xs: Sequence[float]) -> Dict[str, Any]:
    arr = np.asarray([float(x) for x in xs if math.isfinite(float(x))], dtype=np.float64)
    n = int(arr.size)
    if n == 0:
        return {
            "N": 0,
            "WR": None,
            "median_bp": None,
            "leave_top3_net_bp": None,
            "L3": None,
            "PF": None,
            "maxDD": None,
            "sum_bp": None,
        }
    med = float(np.median(arr))
    wr = float((arr > 0).sum()) / float(n)
    top3 = np.sort(arr)[::-1][:3]
    l3 = float(arr.sum() - top3.sum())
    gp = float(arr[arr > 0].sum())
    gl = float(-arr[arr < 0].sum())
    if gl > 0:
        pf = gp / gl
    elif gp > 0:
        pf = float("inf")
    else:
        pf = None
    eq = 0.0
    peak = 0.0
    maxdd = 0.0
    for x in arr:
        eq += float(x)
        peak = max(peak, eq)
        maxdd = min(maxdd, eq - peak)
    return {
        "N": n,
        "WR": wr,
        "median_bp": med,
        "leave_top3_net_bp": l3,
        "L3": l3,
        "PF": pf,
        "maxDD": maxdd,
        "sum_bp": float(arr.sum()),
    }


def p_value_greater_zero(pnls: Sequence[float]) -> float:
    arr = np.asarray([float(x) for x in pnls if math.isfinite(float(x))], dtype=float)
    if arr.size < 2:
        return 1.0
    res = stats.ttest_1samp(arr, 0.0, alternative="greater")
    if res.pvalue is None or np.isnan(res.pvalue):
        return 1.0
    return float(res.pvalue)


def oos_gate(sc: Dict[str, Any], p_pnl: float) -> bool:
    n = int(sc.get("N") or 0)
    med = sc.get("median_bp")
    l3 = sc.get("leave_top3_net_bp", sc.get("L3"))
    pf = sc.get("PF")
    if n < PASS_MIN_N:
        return False
    if med is None or not (float(med) > PASS_MIN_MED):
        return False
    if l3 is None or not (float(l3) > PASS_MIN_L3):
        return False
    if pf is None or not math.isfinite(float(pf)) or not (float(pf) > PASS_MIN_PF):
        return False
    if float(p_pnl) >= PASS_MAX_P:
        return False
    return True


def time_split_by_ts(ts_ms: np.ndarray) -> Tuple[np.ndarray, np.ndarray, int, int]:
    """Causal IS/OOS: first half by time; enforce train_max < test_min."""
    n = len(ts_ms)
    order = np.argsort(ts_ms, kind="mergesort")
    split = n // 2
    is_idx = order[:split]
    oos_idx = order[split:]
    train_max = int(ts_ms[is_idx].max()) if len(is_idx) else 0
    if len(oos_idx):
        oos_idx = oos_idx[ts_ms[oos_idx] > train_max]
    test_min = int(ts_ms[oos_idx].min()) if len(oos_idx) else train_max + 1
    assert train_max < test_min, "time split violated"
    is_m = np.zeros(n, dtype=bool)
    oos_m = np.zeros(n, dtype=bool)
    is_m[is_idx] = True
    oos_m[oos_idx] = True
    return is_m, oos_m, train_max, test_min


def daily_pnl_series(
    entry_ts_ms: Sequence[int], pnls: Sequence[float], *, tz_offset_h: int = 9
) -> Dict[str, float]:
    """Bucket trade pnls by JST calendar day (YYYY-MM-DD)."""
    out: Dict[str, float] = {}
    for t, p in zip(entry_ts_ms, pnls):
        if not math.isfinite(float(p)):
            continue
        # ms UTC -> JST date
        sec = int(t) / 1000.0 + tz_offset_h * 3600.0
        day = int(sec // 86400)
        # reconstruct YYYY-MM-DD via numpy datetime64
        dt = np.datetime64(day, "D")
        key = str(dt)
        out[key] = out.get(key, 0.0) + float(p)
    return out


def corr_daily(
    a: Dict[str, float], b: Dict[str, float]
) -> Optional[float]:
    keys = sorted(set(a) & set(b))
    if len(keys) < 5:
        return None
    xa = np.asarray([a[k] for k in keys], dtype=float)
    xb = np.asarray([b[k] for k in keys], dtype=float)
    if xa.std() < 1e-12 or xb.std() < 1e-12:
        return None
    return float(np.corrcoef(xa, xb)[0, 1])


def enforce_single_position(
    entries: List[int], exits: List[int]
) -> List[Tuple[int, int]]:
    """Keep non-overlapping (entry_i, exit_i) pairs; entry order assumed sorted."""
    out: List[Tuple[int, int]] = []
    busy_until = -1
    for e, x in zip(entries, exits):
        if e <= busy_until:
            continue
        if x <= e:
            continue
        out.append((int(e), int(x)))
        busy_until = int(x)
    return out
