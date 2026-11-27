#!/usr/bin/env python3
"""Isolated explore: JST fixed-time sessions + 4h long swings.

- Does NOT touch experiment_ledger / dryrun / systemd / tape_feature_lab
- -3.0bp RT · gap_action=skip · single position · causal IS/OOS
- Writes data/mm_research/mid_horizon_lab/session_swing_report.json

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
    jst_hour,
    load_bars,
    package_result,
    run_meanrev_bb,
    simulate_path,
)

DEFAULT_DIR = ROOT / "data" / "mm_research" / "mid_horizon_lab"


def card(sc: Dict[str, Any]) -> Dict[str, Any]:
    return {
        k: sc.get(k)
        for k in [
            "N",
            "WR",
            "median_bp",
            "leave_top3_net_bp",
            "L3",
            "PF",
            "maxDD",
            "sum_bp",
            "p_pnl",
        ]
    }


def dual_stable_session(is_sc: Dict[str, Any], oos_sc: Dict[str, Any], oos_p: float) -> bool:
    """Axis A gate: IS N>=20, OOS N>=20 (+ shared med/L3/PF), OOS p<0.05."""
    def side_ok(sc: Dict[str, Any], min_n: int) -> bool:
        return bool(
            sc.get("N", 0) >= min_n
            and sc.get("median_bp", 0) > 0
            and (sc.get("leave_top3_net_bp") or sc.get("L3") or 0) > 0
            and sc.get("PF", 0) > 1.2
        )

    return bool(side_ok(is_sc, 20) and side_ok(oos_sc, 20) and float(oos_p) < 0.05)


def is_weekday_jst(ts_ms: np.ndarray) -> np.ndarray:
    """Mon-Fri in JST (UTC+9)."""
    # unix day of week in JST
    sec = (ts_ms // 1000) + 9 * 3600
    # 1970-01-01 Thursday; weekday: 0=Mon ... 6=Sun via (days+3)%7? 
    # Python: time.gmtime; easier with numpy datetime64
    # ts_ms is epoch ms UTC; add 9h then take weekday
    jst_ns = (ts_ms.astype(np.int64) + 9 * 3600_000) * 1_000_000
    # weekday: Monday=0
    # numpy datetime64[ns] weekday via (days since epoch + 3) % 7 for Thursday=epoch
    days = (ts_ms // 1000 + 9 * 3600) // 86400
    # 1970-01-01 = Thursday = 3 if Mon=0
    wd = (days + 3) % 7  # Mon=0 ... Sun=6
    return wd < 5


def jst_minute_of_day(ts_ms: np.ndarray) -> np.ndarray:
    sec = (ts_ms // 1000) + 9 * 3600
    return ((sec % 86400) // 60).astype(np.int64)


def run_fixed_time(
    a: Dict[str, np.ndarray],
    *,
    entry_minute: int,
    side: int,
    hold_bars: int,
    weekdays_only: bool,
) -> List:
    """Enter once per day at given JST minute-of-day (or every matching bar if hourly)."""
    ts = a["ts"]
    n = len(ts)
    mod = jst_minute_of_day(ts)
    wd_ok = is_weekday_jst(ts) if weekdays_only else np.ones(n, dtype=bool)
    sig = np.zeros(n, dtype=np.int8)
    allow = np.ones(n, dtype=bool)
    # fire on first bar whose minute_of_day == entry_minute (for 5m bars: exact bucket)
    # also support :00 of each hour via entry_minute = hour*60
    for i in range(n):
        if not wd_ok[i]:
            continue
        if int(mod[i]) != int(entry_minute):
            continue
        # avoid double-entry same calendar day: skip if previous signal same day
        if i > 0 and int(mod[i]) == int(mod[i - 1]):
            continue
        sig[i] = int(side)
    return simulate_path(
        side_signal=sig,
        close=a["close"],
        high=a["high"],
        low=a["low"],
        ts=ts,
        allow_mask=allow,
        trail_bp=None,
        max_hold=hold_bars,
        cost_bp=ROUND_TRIP_COST_BP,
        gap_action="skip",
    )


def run_4h_trend_pullback(
    a: Dict[str, np.ndarray],
    *,
    ema_slow: int,
    ema_fast: int,
    pullback_atr: float,
    trail_atr_mult: float,
    max_hold: int,
) -> List:
    """Long-only when close > slow EMA, fast EMA rising, and pullback toward EMA within ATR."""
    close, high, low = a["close"], a["high"], a["low"]
    n = len(close)
    es = _ema(close, ema_slow)
    ef = _ema(close, ema_fast)
    atr = _atr(high, low, close, 14)
    sig = np.zeros(n, dtype=np.int8)
    for i in range(max(ema_slow, ema_fast, 15), n):
        if not all(math.isfinite(x) for x in (es[i], ef[i], atr[i], ef[i - 1])):
            continue
        if atr[i] <= 0:
            continue
        uptrend = close[i] > es[i] and ef[i] > es[i] and ef[i] >= ef[i - 1]
        # pullback: close below recent high by pullback_atr*ATR but still above slow EMA
        hh = float(np.max(high[max(0, i - 6) : i]))  # prior 6 bars excl current? use i-6:i
        if i < 6:
            continue
        hh = float(np.max(high[i - 6 : i]))
        pull = (hh - close[i]) >= pullback_atr * atr[i] and close[i] > es[i]
        if uptrend and pull:
            sig[i] = 1
        # short mirror
        downtrend = close[i] < es[i] and ef[i] < es[i] and ef[i] <= ef[i - 1]
        ll = float(np.min(low[i - 6 : i]))
        bounce = (close[i] - ll) >= pullback_atr * atr[i] and close[i] < es[i]
        if downtrend and bounce:
            sig[i] = -1
    return simulate_path(
        side_signal=sig,
        close=close,
        high=high,
        low=low,
        ts=a["ts"],
        allow_mask=np.ones(n, dtype=bool),
        trail_bp=None,
        trail_atr_mult=trail_atr_mult,
        atr=atr,
        max_hold=max_hold,
        gap_action="skip",
    )


def run_4h_extreme_revert(
    a: Dict[str, np.ndarray],
    *,
    ema_span: int,
    ext_atr: float,
    trail_atr_mult: float,
    max_hold: int,
) -> List:
    """Fade when |close-EMA| > ext_atr * ATR; exit via trail/max_hold."""
    close, high, low = a["close"], a["high"], a["low"]
    n = len(close)
    ema = _ema(close, ema_span)
    atr = _atr(high, low, close, 14)
    sig = np.zeros(n, dtype=np.int8)
    for i in range(max(ema_span, 15), n):
        if not (math.isfinite(ema[i]) and math.isfinite(atr[i]) and atr[i] > 0):
            continue
        z = (close[i] - ema[i]) / atr[i]
        if z >= ext_atr:
            sig[i] = -1  # overextended up → short
        elif z <= -ext_atr:
            sig[i] = 1
    return simulate_path(
        side_signal=sig,
        close=close,
        high=high,
        low=low,
        ts=a["ts"],
        allow_mask=np.ones(n, dtype=bool),
        trail_bp=None,
        trail_atr_mult=trail_atr_mult,
        atr=atr,
        max_hold=max_hold,
        gap_action="skip",
    )


def explore(bars_dir: Path) -> Dict[str, Any]:
    df5 = load_bars(bars_dir / "bars_5m.parquet")
    df1h = load_bars(bars_dir / "bars_1h.parquet")
    df4h = load_bars(bars_dir / "bars_4h.parquet")
    a5 = arrays_from(df5)
    a1h = arrays_from(df1h)
    a4h = arrays_from(df4h)

    is_m5, oos_m5, tmax5, tmin5 = time_split_by_ts(a5["ts"])
    is_m1h, oos_m1h, tmax1h, tmin1h = time_split_by_ts(a1h["ts"])
    is_m4h, oos_m4h, tmax4h, tmin4h = time_split_by_ts(a4h["ts"])
    assert tmax5 < tmin5 and tmax1h < tmin1h and tmax4h < tmin4h

    # meanrev ref on 5m for corr
    allow5 = np.ones(len(a5["ts"]), dtype=bool)
    ref = run_meanrev_bb(a5, win=40, k=2.5, max_hold=24, allow=allow5)
    _, _, ref_oos = eval_trades(ref, oos_m5)
    ref_daily = daily_pnl_series(
        [t.entry_ts for t in ref_oos], [t.pnl_bp for t in ref_oos]
    )

    axis_a: List[Dict[str, Any]] = []
    # Hold in 5m bars: 30m=6, 60m=12, 120m=24, 240m=48
    hold_map_5m = {30: 6, 60: 12, 120: 24, 240: 48}
    # entry minutes: every hour :00 + nakane 09:55
    entry_minutes = [h * 60 for h in range(24)] + [9 * 60 + 55]

    for em in entry_minutes:
        for side, side_name in [(1, "long"), (-1, "short")]:
            for hold_m, hb in hold_map_5m.items():
                for wd_only, wd_tag in [(False, "all"), (True, "weekday")]:
                    tr = run_fixed_time(
                        a5,
                        entry_minute=em,
                        side=side,
                        hold_bars=hb,
                        weekdays_only=wd_only,
                    )
                    hh = em // 60
                    mm = em % 60
                    name = f"session_{hh:02d}{mm:02d}_{side_name}_h{hold_m}_{wd_tag}"
                    pkg = package_result(
                        name,
                        "session_fixed",
                        tr,
                        is_m5,
                        oos_m5,
                        ref_daily,
                        {
                            "entry_jst": f"{hh:02d}:{mm:02d}",
                            "side": side_name,
                            "hold_min": hold_m,
                            "weekdays_only": wd_only,
                            "tf": "5m",
                        },
                        fleet_dailies={},
                    )
                    pkg["dual_stable"] = dual_stable_session(
                        pkg["IS"], pkg["OOS"], float(pkg["OOS"].get("p_pnl") or 1.0)
                    )
                    # also track classic oos_gate (N>=30)
                    pkg["OOS_pass_strict30"] = bool(
                        oos_gate(pkg["OOS"], float(pkg["OOS"].get("p_pnl") or 1.0))
                    )
                    axis_a.append(pkg)

    duals = [r for r in axis_a if r.get("dual_stable")]

    def rank_a(r: Dict[str, Any]) -> Tuple:
        o = r["OOS"]
        i = r["IS"]
        return (
            0 if r.get("dual_stable") else 1,
            -float(o.get("leave_top3_net_bp") or o.get("L3") or -1e18),
            -float(o.get("median_bp") or -1e18),
            -float(i.get("median_bp") or -1e18),
        )

    top_a = sorted(axis_a, key=rank_a)[:5]

    # --- Axis B: 4h swings ---
    # hold bars on 4h: 12h=3, 24h=6, 48h=12
    axis_b: List[Dict[str, Any]] = []
    for max_hold, hold_h in [(3, 12), (6, 24), (12, 48)]:
        for ema_slow, ema_fast in [(20, 5), (30, 8)]:
            for pb in [0.5, 0.8, 1.2]:
                for trail in [2.0, 3.0]:
                    tr = run_4h_trend_pullback(
                        a4h,
                        ema_slow=ema_slow,
                        ema_fast=ema_fast,
                        pullback_atr=pb,
                        trail_atr_mult=trail,
                        max_hold=max_hold,
                    )
                    name = f"swing4h_trend_pb_es{ema_slow}_ef{ema_fast}_pb{pb}_tr{trail}_h{hold_h}"
                    pkg = package_result(
                        name,
                        "swing4h_trend",
                        tr,
                        is_m4h,
                        oos_m4h,
                        ref_daily,
                        {
                            "ema_slow": ema_slow,
                            "ema_fast": ema_fast,
                            "pullback_atr": pb,
                            "trail_atr": trail,
                            "hold_h": hold_h,
                            "tf": "4h",
                        },
                        fleet_dailies={},
                    )
                    axis_b.append(pkg)

        for ema_span in [20, 30]:
            for ext in [1.5, 2.0, 2.5]:
                for trail in [2.0, 3.0]:
                    tr = run_4h_extreme_revert(
                        a4h,
                        ema_span=ema_span,
                        ext_atr=ext,
                        trail_atr_mult=trail,
                        max_hold=max_hold,
                    )
                    name = f"swing4h_revert_ema{ema_span}_ext{ext}_tr{trail}_h{hold_h}"
                    pkg = package_result(
                        name,
                        "swing4h_revert",
                        tr,
                        is_m4h,
                        oos_m4h,
                        ref_daily,
                        {
                            "ema_span": ema_span,
                            "ext_atr": ext,
                            "trail_atr": trail,
                            "hold_h": hold_h,
                            "tf": "4h",
                        },
                        fleet_dailies={},
                    )
                    axis_b.append(pkg)

    def rank_b(r: Dict[str, Any]) -> Tuple:
        o = r["OOS"]
        i = r["IS"]
        # prefer both sides med>0 then L3 then N honesty
        both = int(
            (i.get("median_bp") or -1) > 0 and (o.get("median_bp") or -1) > 0
        )
        return (
            -both,
            -float(o.get("leave_top3_net_bp") or o.get("L3") or -1e18),
            -float(o.get("median_bp") or -1e18),
            -float(o.get("sum_bp") or -1e18),
            -int(o.get("N") or 0),
        )

    top_b = sorted(axis_b, key=rank_b)[:5]

    def slim(r: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "name": r["name"],
            "family": r.get("family"),
            "params": r.get("params"),
            "IS": card(r["IS"]),
            "OOS": card(r["OOS"]),
            "OOS_pass": r.get("OOS_pass"),
            "dual_stable": r.get("dual_stable"),
            "corr_vs_meanrev": r.get("corr_vs_meanrev"),
            "holding_hours": r.get("holding_hours"),
        }

    return {
        "WIRE": WIRE,
        "ENFORCE": ENFORCE,
        "LIVE": LIVE,
        "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        "cost_rt_bp": ROUND_TRIP_COST_BP,
        "split_5m": {
            "train_max_ts": int(tmax5),
            "test_min_ts": int(tmin5),
            "assert": bool(tmax5 < tmin5),
        },
        "split_4h": {
            "train_max_ts": int(tmax4h),
            "test_min_ts": int(tmin4h),
            "assert": bool(tmax4h < tmin4h),
        },
        "bars": {
            "n_5m": len(df5),
            "n_1h": len(df1h),
            "n_4h": len(df4h),
        },
        "axis_a": {
            "n_candidates": len(axis_a),
            "n_dual_stable": len(duals),
            "dual_gate": "IS&OOS N>=20 ∧ med>0 ∧ L3>0 ∧ PF>1.2 ∧ OOS p<0.05",
            "dual_stable_candidates": [slim(r) for r in duals],
            "top5": [slim(r) for r in top_a],
        },
        "axis_b": {
            "n_candidates": len(axis_b),
            "note": "N often <30 on 49d 4h; metrics reported honestly without padding",
            "top5": [slim(r) for r in top_b],
        },
    }


def main(argv: Optional[List[str]] = None) -> int:
    os.environ.setdefault("DISABLE_DISCORD_NOTIFY", "1")
    ap = argparse.ArgumentParser()
    ap.add_argument("--bars-dir", type=Path, default=DEFAULT_DIR)
    ap.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_DIR / "session_swing_report.json",
    )
    args = ap.parse_args(argv)
    t0 = time.time()
    print(
        f"[session_swing] WIRE={WIRE} cost_rt={ROUND_TRIP_COST_BP}",
        flush=True,
    )
    report = explore(args.bars_dir)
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
    aa = report["axis_a"]
    ab = report["axis_b"]
    print(
        f"[session_swing] A n={aa['n_candidates']} dual={aa['n_dual_stable']} "
        f"B n={ab['n_candidates']} elapsed={report['elapsed_sec']}s",
        flush=True,
    )
    print("[A duals]", flush=True)
    for r in aa["dual_stable_candidates"][:20]:
        print(
            f"  {r['name']} IS_med={r['IS']['median_bp']} OOS_med={r['OOS']['median_bp']} "
            f"corr={r['corr_vs_meanrev']}",
            flush=True,
        )
    print("[A top5]", flush=True)
    for r in aa["top5"]:
        print(
            f"  {r['name']} dual={r['dual_stable']} "
            f"IS(N={r['IS']['N']} med={r['IS']['median_bp']} L3={r['IS']['L3']} PF={r['IS']['PF']}) "
            f"OOS(N={r['OOS']['N']} med={r['OOS']['median_bp']} L3={r['OOS']['L3']} PF={r['OOS']['PF']} p={r['OOS']['p_pnl']}) "
            f"corr={r['corr_vs_meanrev']}",
            flush=True,
        )
    print("[B top5]", flush=True)
    for r in ab["top5"]:
        print(
            f"  {r['name']} "
            f"IS(N={r['IS']['N']} med={r['IS']['median_bp']} L3={r['IS']['L3']} PF={r['IS']['PF']}) "
            f"OOS(N={r['OOS']['N']} med={r['OOS']['median_bp']} L3={r['OOS']['L3']} PF={r['OOS']['PF']} p={r['OOS']['p_pnl']}) "
            f"corr={r['corr_vs_meanrev']}",
            flush=True,
        )
    print(f"[session_swing] wrote {args.out}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
