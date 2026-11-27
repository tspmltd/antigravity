#!/usr/bin/env python3
"""Isolated dual_stable test: HTF regime filters on mid_horizon TrendBO.

- Does NOT touch experiment_ledger / dryrun / systemd / tape_feature_lab
- Keeps -3.0bp RT cost, gap_action=skip, single position, causal IS/OOS
- Writes only to data/mm_research/mid_horizon_lab/regime_filter_dual_stable_report.json

WIRE=NO / ENFORCE=0 / LIVE=OFF / AUTO_APPLY_LIVE=False
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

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
    corr_daily,
    daily_pnl_series,
    oos_gate,
    time_split_by_ts,
)
from scripts.research.mid_horizon_lab.explore_uncorrelated import (  # noqa: E402
    _atr,
    _ema,
    arrays_from,
    eval_trades,
    load_bars,
    package_result,
    run_meanrev_bb,
    run_trend_breakout_atr,
    simulate_path,
)

DEFAULT_DIR = ROOT / "data" / "mm_research" / "mid_horizon_lab"

# Base + named top candidates from CSR-701 audit
BASE_CFGS: List[Dict[str, Any]] = [
    {"tag": "PASS1_lb8_ema100_v1.2_atr2.5_mh24", "lookback": 8, "trend_filter_ema": 100, "vol_mult": 1.2, "trail_atr_mult": 2.5, "max_hold": 24},
    {"tag": "Vol_lb14_ema50_v1.5_atr2.5_mh12", "lookback": 14, "trend_filter_ema": 50, "vol_mult": 1.5, "trail_atr_mult": 2.5, "max_hold": 12},
    {"tag": "PASS2_lb14_ema50_v1.0_atr2.5_mh24", "lookback": 14, "trend_filter_ema": 50, "vol_mult": 1.0, "trail_atr_mult": 2.5, "max_hold": 24},
    {"tag": "PASS3_lb14_ema50_v1.0_atr2.5_mh12", "lookback": 14, "trend_filter_ema": 50, "vol_mult": 1.0, "trail_atr_mult": 2.5, "max_hold": 12},
    {"tag": "Fast3h_lb8_ema100_v1.2_atr3.0_mh6", "lookback": 8, "trend_filter_ema": 100, "vol_mult": 1.2, "trail_atr_mult": 3.0, "max_hold": 6},
    {"tag": "lb8_ema50_v1.0_atr2.5_mh24", "lookback": 8, "trend_filter_ema": 50, "vol_mult": 1.0, "trail_atr_mult": 2.5, "max_hold": 24},
    {"tag": "lb10_ema100_v1.0_atr2.5_mh24", "lookback": 10, "trend_filter_ema": 100, "vol_mult": 1.0, "trail_atr_mult": 2.5, "max_hold": 24},
    {"tag": "lb14_ema100_v1.0_atr2.5_mh12", "lookback": 14, "trend_filter_ema": 100, "vol_mult": 1.0, "trail_atr_mult": 2.5, "max_hold": 12},
]


def _asof_map(src_ts: np.ndarray, dst_ts: np.ndarray) -> np.ndarray:
    """For each dst_ts[i], index of last src bar with src_ts <= dst_ts (causal). -1 if none."""
    idx = np.searchsorted(src_ts, dst_ts, side="right") - 1
    return idx.astype(np.int64)


def efficiency_ratio(close: np.ndarray, n: int) -> np.ndarray:
    """Causal ER on HTF: |close[i]-close[i-n]| / sum_{k=i-n+1..i} |Δclose[k]|."""
    out = np.full(len(close), np.nan, dtype=np.float64)
    if n < 1 or len(close) <= n:
        return out
    d = np.abs(np.diff(close, prepend=close[0]))
    csum = np.cumsum(d)
    for i in range(n, len(close)):
        net = abs(close[i] - close[i - n])
        path = csum[i] - csum[i - n]
        out[i] = (net / path) if path > 1e-12 else 0.0
    return out


def atr_ratio(high: np.ndarray, low: np.ndarray, close: np.ndarray, atr_n: int, avg_n: int) -> np.ndarray:
    atr = _atr(high, low, close, atr_n)
    out = np.full(len(close), np.nan, dtype=np.float64)
    for i in range(max(atr_n, avg_n), len(close)):
        w = atr[i - avg_n + 1 : i + 1]
        if not np.all(np.isfinite(w)) or float(np.mean(w)) <= 1e-12:
            continue
        if not math.isfinite(atr[i]):
            continue
        out[i] = float(atr[i] / np.mean(w))
    return out


def ema_slope_sign(close: np.ndarray, span: int) -> np.ndarray:
    """+1 if EMA rising vs prior bar, -1 if falling, 0 else. Causal."""
    ema = _ema(close, span)
    out = np.zeros(len(close), dtype=np.int8)
    for i in range(1, len(close)):
        if not (math.isfinite(ema[i]) and math.isfinite(ema[i - 1])):
            continue
        if ema[i] > ema[i - 1]:
            out[i] = 1
        elif ema[i] < ema[i - 1]:
            out[i] = -1
    return out


def align_feature(src_ts: np.ndarray, src_val: np.ndarray, dst_ts: np.ndarray) -> np.ndarray:
    idx = _asof_map(src_ts, dst_ts)
    out = np.full(len(dst_ts), np.nan, dtype=np.float64)
    ok = idx >= 0
    out[ok] = src_val[idx[ok]]
    return out


def align_int(src_ts: np.ndarray, src_val: np.ndarray, dst_ts: np.ndarray) -> np.ndarray:
    idx = _asof_map(src_ts, dst_ts)
    out = np.zeros(len(dst_ts), dtype=np.int8)
    ok = idx >= 0
    out[ok] = src_val[idx[ok]]
    return out


def dual_stable(is_sc: Dict[str, Any], oos_sc: Dict[str, Any], oos_p: float) -> bool:
    is_ok = (
        is_sc.get("N", 0) >= 20
        and is_sc.get("median_bp", 0) > 0
        and (is_sc.get("leave_top3_net_bp") or is_sc.get("L3") or 0) > 0
        and is_sc.get("PF", 0) > 1.2
    )
    oos_ok = oos_gate(oos_sc, oos_p)
    return bool(is_ok and oos_ok)


def run_trend_breakout_atr_regime(
    a: Dict[str, np.ndarray],
    *,
    lookback: int,
    trend_filter_ema: int,
    vol_mult: float,
    trail_atr_mult: float,
    max_hold: int,
    allow: np.ndarray,
    long_ok: np.ndarray,
    short_ok: np.ndarray,
) -> List:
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
        if close[i] > hh and close[i] > ema[i] and vol_ok and bool(long_ok[i]):
            sig[i] = 1
        elif close[i] < ll and close[i] < ema[i] and vol_ok and bool(short_ok[i]):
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


def card(sc: Dict[str, Any]) -> Dict[str, Any]:
    return {
        k: sc.get(k)
        for k in ["N", "WR", "median_bp", "leave_top3_net_bp", "L3", "PF", "maxDD", "sum_bp", "p_pnl"]
    }


def explore_regime(bars_dir: Path) -> Dict[str, Any]:
    df30 = load_bars(bars_dir / "bars_30m.parquet")
    df1h = load_bars(bars_dir / "bars_1h.parquet")
    df4h = load_bars(bars_dir / "bars_4h.parquet")
    df5 = load_bars(bars_dir / "bars_5m.parquet")

    a30 = arrays_from(df30)
    a1h = arrays_from(df1h)
    a4h = arrays_from(df4h)
    a5 = arrays_from(df5)

    is_m30, oos_m30, train_max, test_min = time_split_by_ts(a30["ts"])
    is_m5, oos_m5, _, _ = time_split_by_ts(a5["ts"])
    assert train_max < test_min

    allow30 = np.ones(len(a30["ts"]), dtype=bool)
    allow5 = np.ones(len(a5["ts"]), dtype=bool)

    # HTF features (causal on own TF)
    er_win = 10
    er4 = efficiency_ratio(a4h["close"], er_win)
    atr4_ratio = atr_ratio(a4h["high"], a4h["low"], a4h["close"], atr_n=14, avg_n=20)
    slope4 = ema_slope_sign(a4h["close"], span=10)
    slope1h = ema_slope_sign(a1h["close"], span=20)

    er4_30 = align_feature(a4h["ts"], er4, a30["ts"])
    atr4_30 = align_feature(a4h["ts"], atr4_ratio, a30["ts"])
    s4_30 = align_int(a4h["ts"], slope4, a30["ts"])
    s1_30 = align_int(a1h["ts"], slope1h, a30["ts"])

    # meanrev ref for corr
    ref = run_meanrev_bb(a5, win=40, k=2.5, max_hold=24, allow=allow5)
    _, _, ref_oos = eval_trades(ref, oos_m5)
    ref_daily = daily_pnl_series([t.entry_ts for t in ref_oos], [t.pnl_bp for t in ref_oos])

    er_ths = [0.25, 0.35, 0.45]
    atr_ths = [1.0, 1.2]
    trend_modes = ["off", "align"]  # align = 1h/4h same slope required for side

    results: List[Dict[str, Any]] = []
    baselines: Dict[str, Dict[str, Any]] = {}

    # Baselines (no regime)
    for cfg in BASE_CFGS:
        tr = run_trend_breakout_atr(
            a30,
            lookback=cfg["lookback"],
            trend_filter_ema=cfg["trend_filter_ema"],
            vol_mult=cfg["vol_mult"],
            trail_atr_mult=cfg["trail_atr_mult"],
            max_hold=cfg["max_hold"],
            allow=allow30,
        )
        pkg = package_result(
            f"BASE_{cfg['tag']}",
            "baseline",
            tr,
            is_m30,
            oos_m30,
            ref_daily,
            {**{k: cfg[k] for k in cfg if k != "tag"}, "regime": None},
            fleet_dailies={},
        )
        pkg["dual_stable"] = dual_stable(pkg["IS"], pkg["OOS"], float(pkg["OOS"].get("p_pnl") or 1.0))
        baselines[cfg["tag"]] = pkg
        results.append(pkg)

    # Grid
    for cfg in BASE_CFGS:
        for er_th in er_ths:
            for atr_th in atr_ths:
                for tmode in trend_modes:
                    er_ok = np.isfinite(er4_30) & (er4_30 >= er_th)
                    atr_ok = np.isfinite(atr4_30) & (atr4_30 >= atr_th)
                    allow = allow30 & er_ok & atr_ok
                    if tmode == "align":
                        long_ok = (s4_30 > 0) & (s1_30 > 0)
                        short_ok = (s4_30 < 0) & (s1_30 < 0)
                    else:
                        long_ok = np.ones(len(a30["ts"]), dtype=bool)
                        short_ok = np.ones(len(a30["ts"]), dtype=bool)

                    tr = run_trend_breakout_atr_regime(
                        a30,
                        lookback=cfg["lookback"],
                        trend_filter_ema=cfg["trend_filter_ema"],
                        vol_mult=cfg["vol_mult"],
                        trail_atr_mult=cfg["trail_atr_mult"],
                        max_hold=cfg["max_hold"],
                        allow=allow,
                        long_ok=long_ok,
                        short_ok=short_ok,
                    )
                    name = (
                        f"{cfg['tag']}__ER{er_th}_ATR{atr_th}_trend{tmode}"
                    )
                    pkg = package_result(
                        name,
                        "regime_filter",
                        tr,
                        is_m30,
                        oos_m30,
                        ref_daily,
                        {
                            "base": cfg["tag"],
                            "er_th": er_th,
                            "atr_th": atr_th,
                            "trend_mode": tmode,
                            "er_win_4h": er_win,
                            "lookback": cfg["lookback"],
                            "trend_filter_ema": cfg["trend_filter_ema"],
                            "vol_mult": cfg["vol_mult"],
                            "trail_atr_mult": cfg["trail_atr_mult"],
                            "max_hold": cfg["max_hold"],
                        },
                        fleet_dailies={},
                    )
                    pkg["dual_stable"] = dual_stable(
                        pkg["IS"], pkg["OOS"], float(pkg["OOS"].get("p_pnl") or 1.0)
                    )
                    # IS improvement vs baseline
                    b = baselines[cfg["tag"]]
                    pkg["is_delta"] = {
                        "median_bp": float(pkg["IS"].get("median_bp") or 0)
                        - float(b["IS"].get("median_bp") or 0),
                        "L3": float(pkg["IS"].get("L3") or 0) - float(b["IS"].get("L3") or 0),
                        "PF": float(pkg["IS"].get("PF") or 0) - float(b["IS"].get("PF") or 0),
                        "sum_bp": float(pkg["IS"].get("sum_bp") or 0)
                        - float(b["IS"].get("sum_bp") or 0),
                        "N": int(pkg["IS"].get("N") or 0) - int(b["IS"].get("N") or 0),
                    }
                    pkg["allow_frac"] = float(allow.mean())
                    results.append(pkg)

    duals = [r for r in results if r.get("dual_stable")]
    # rank IS improvement among filtered (not baseline)
    filtered = [r for r in results if r.get("family") == "regime_filter"]
    # composite IS improvement score: prioritize L3 then median then PF
    def is_improve_key(r: Dict[str, Any]) -> Tuple:
        d = r.get("is_delta") or {}
        return (
            -float(d.get("L3") or -1e18),
            -float(d.get("median_bp") or -1e18),
            -float(d.get("PF") or -1e18),
            -float(d.get("sum_bp") or -1e18),
        )

    top_is_improve = sorted(filtered, key=is_improve_key)[:5]

    # also candidates closest to dual: IS med>0 count etc
    near = []
    for r in filtered:
        is_sc, oos_sc = r["IS"], r["OOS"]
        near.append(
            {
                "name": r["name"],
                "IS_med": is_sc.get("median_bp"),
                "IS_L3": is_sc.get("L3"),
                "IS_PF": is_sc.get("PF"),
                "IS_N": is_sc.get("N"),
                "OOS_pass": r.get("OOS_pass"),
                "dual_stable": r.get("dual_stable"),
                "corr_vs_meanrev": r.get("corr_vs_meanrev"),
                "is_delta": r.get("is_delta"),
            }
        )

    return {
        "WIRE": WIRE,
        "ENFORCE": ENFORCE,
        "LIVE": LIVE,
        "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        "cost_rt_bp": ROUND_TRIP_COST_BP,
        "split": {
            "train_max_ts": train_max,
            "test_min_ts": test_min,
            "assert_train_max_lt_test_min": bool(train_max < test_min),
        },
        "filters": {
            "er_4h_thresholds": er_ths,
            "atr_4h_ratio_thresholds": atr_ths,
            "trend_modes": trend_modes,
            "er_win_4h": er_win,
            "note": "HTF asof-aligned to 30m with src_ts<=dst_ts only",
        },
        "n_base": len(BASE_CFGS),
        "n_candidates": len(results),
        "n_regime_grid": len(filtered),
        "n_dual_stable": len(duals),
        "dual_stable_candidates": [
            {
                "name": r["name"],
                "params": r.get("params"),
                "IS": card(r["IS"]),
                "OOS": card(r["OOS"]),
                "corr_vs_meanrev": r.get("corr_vs_meanrev"),
                "is_delta": r.get("is_delta"),
                "allow_frac": r.get("allow_frac"),
            }
            for r in duals
        ],
        "baselines": {
            k: {
                "IS": card(v["IS"]),
                "OOS": card(v["OOS"]),
                "OOS_pass": v.get("OOS_pass"),
                "dual_stable": v.get("dual_stable"),
                "corr_vs_meanrev": v.get("corr_vs_meanrev"),
            }
            for k, v in baselines.items()
        },
        "top5_is_improve": [
            {
                "name": r["name"],
                "params": r.get("params"),
                "IS": card(r["IS"]),
                "OOS": card(r["OOS"]),
                "OOS_pass": r.get("OOS_pass"),
                "dual_stable": r.get("dual_stable"),
                "corr_vs_meanrev": r.get("corr_vs_meanrev"),
                "is_delta": r.get("is_delta"),
                "allow_frac": r.get("allow_frac"),
                "baseline_IS": card(baselines[r["params"]["base"]]["IS"]),
            }
            for r in top_is_improve
        ],
        "gate": {
            "IS": "N>=20 ∧ median>0 ∧ L3>0 ∧ PF>1.2",
            "OOS": "N>=30 ∧ median>0 ∧ L3>0 ∧ PF>1.2 ∧ p_pnl<0.05",
        },
    }


def main(argv: Optional[List[str]] = None) -> int:
    os.environ.setdefault("DISABLE_DISCORD_NOTIFY", "1")
    ap = argparse.ArgumentParser()
    ap.add_argument("--bars-dir", type=Path, default=DEFAULT_DIR)
    ap.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_DIR / "regime_filter_dual_stable_report.json",
    )
    args = ap.parse_args(argv)
    t0 = time.time()
    print(
        f"[regime] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} cost_rt={ROUND_TRIP_COST_BP}",
        flush=True,
    )
    report = explore_regime(args.bars_dir)
    report["elapsed_sec"] = round(time.time() - t0, 3)

    def _san(o: Any) -> Any:
        if isinstance(o, float):
            return None if not math.isfinite(o) else o
        if isinstance(o, dict):
            return {k: _san(v) for k, v in o.items()}
        if isinstance(o, list):
            return [_san(v) for v in o]
        return o

    report = _san(report)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[regime] n_candidates={report['n_candidates']} "
        f"n_dual_stable={report['n_dual_stable']} elapsed={report['elapsed_sec']}s",
        flush=True,
    )
    for r in report["dual_stable_candidates"]:
        print("DUAL", r["name"], "IS", r["IS"], "OOS", r["OOS"], "corr", r["corr_vs_meanrev"], flush=True)
    print("[regime] top5 IS improve:", flush=True)
    for r in report["top5_is_improve"]:
        print(
            f"  {r['name'][:70]} | dIS_med={r['is_delta']['median_bp']:+.1f} "
            f"dL3={r['is_delta']['L3']:+.1f} dPF={r['is_delta']['PF']:+.2f} | "
            f"IS_N={r['IS']['N']} med={r['IS']['median_bp']} L3={r['IS']['L3']} PF={r['IS']['PF']} | "
            f"OOS_pass={r['OOS_pass']} dual={r['dual_stable']}",
            flush=True,
        )
    print(f"[regime] wrote {args.out}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
