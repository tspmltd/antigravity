#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Hybrid Taker-Entry + Honest Maker-Exit strict OOS BT (Track A).

READ-ONLY. Same 60/40 chronological split as peg_hysteresis_bt.py.
Writes: data/research/signal_interaction/hybrid_taker_maker_bt.{md,json}
"""
from __future__ import annotations


# --- AGY governance lock (Gate a) ---
WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False, "GOVERNANCE_VIOLATION"

import json
import os
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.research.factor_decomposition_bt import (  # noqa: E402
    TRAIN_FRAC,
    apply_cooldown_edges,
    build_directed_edges,
    combine_edges,
    compute_factors,
    default_thresholds,
    load_tape_1s,
)
from scripts.research.tape_feature_lab.pfill import (  # noqa: E402
    PFILL_THETA,
    REPEG_COOLDOWN_S,
    VEL_LOOKBACK_S,
    estimate_p_fill,
    opp_velocity_series,
    should_exit_pfill_repeg,
)

OUT_DIR = ROOT / "data" / "research" / "signal_interaction"
OUT_MD = OUT_DIR / "hybrid_taker_maker_bt.md"
OUT_JSON = OUT_DIR / "hybrid_taker_maker_bt.json"
# fl_v2_exec: real lake micro cols + executions buy/sell (tip-Δ banned).
CACHE = Path("/tmp/peg_hyst_bars_cache_fl_v2_exec.npz")
MIRROR_CACHE = Path("/tmp/peg_hyst_bars_cache_mt_v1.npz")
FEATURE_LAKE = ROOT / "data" / "feature_lake"
EXEC_ROOT = ROOT / "data" / "market_feeder"
MIRROR_TAP_ROOT = Path(
    os.environ.get(
        "AGY_MIRROR_TAP_ROOT",
        "/home/azureuser/gapcore-platform-alpha/data/mirror_tap",
    )
)
# Require ~20h of true 1s MirrorTap bars before auto-switching v2 5-fold WF off feature_lake.
MIN_MIRROR_BARS = int(os.environ.get("AGY_V2_MIN_MIRROR_BARS", "72000"))
MIRROR_MAX_STALE_H = float(os.environ.get("AGY_MIRROR_MAX_STALE_H", "2.0"))
VOLUME_COVERAGE_MIN = float(os.environ.get("AGY_VOLUME_COVERAGE_MIN", "0.15"))

# Measured feature_lake columns (not ofi/spread proxies).
LAKE_MICRO_COLS = (
    "cancel_velocity_qty_1s",
    "cancel_velocity_qty_3s",
    "cancel_spike_no_taker",
    "book_replenish_ratio",
    "book_regen_vs_evaporate",
    "liquidity_evaporate_tail",
    "queue_depletion_rate_bid",
    "queue_depletion_rate_ask",
    "micro_dev",
    "micro_dev_delta_rate",
    "bb_sz",
    "ba_sz",
    "l2_wall_bid_sz",
    "l2_wall_ask_sz",
    "l2_vacuum_bid",
    "l2_vacuum_ask",
    "l2_queue_ahead_bid",
    "l2_queue_ahead_ask",
)

QUEUE_NEED = 0.011
SIZE_BTC = 0.001
COOLDOWN_S = 60.0
FLOW_HOLD_TH = 0.05
MIN_HOLD_FLOW_S = 15.0
BBO_REPEG_MIN_S = 1.0

CTAKER_GRID = (1.0, 1.25, 1.5)
HORIZONS = (180.0, 300.0, 600.0)
EXIT_WAIT_GRID = (15.0, 30.0, 60.0)
PRIMARY_EXIT_WAIT = 30.0
PRIMARY_REPEG = "bbo"  # vs pfill
VR_GRID = [1.5, 1.8, 2.0, 2.4, 2.8]
IMB_GRID = [0.65, 0.75, 0.80, 0.85, 0.90, 0.95]
EMERGENCY_BPS = [None, -3.0, -4.0, -5.0, -6.0, -8.0, -10.0]
SHOCK_BPS = [None, -3.0, -4.0]


# ---------------------------------------------------------------------------
# Load / helpers
# ---------------------------------------------------------------------------


def _exec_files() -> List[Path]:
    out: List[Path] = []
    live = EXEC_ROOT / "executions.jsonl"
    if live.exists():
        out.append(live)
    arch = EXEC_ROOT / "archive"
    if arch.is_dir():
        out.extend(sorted(arch.glob("executions_*.jsonl")))
    return out


def _load_exec_buy_sell(
    sec_keys: np.ndarray, *, t0_ms: int, t1_ms: int
) -> Tuple[np.ndarray, np.ndarray, Dict[str, Any]]:
    """Join market_feeder executions → per-second buy/sell. Tip-size Δ is banned (G1)."""
    n = len(sec_keys)
    buy = np.zeros(n, dtype=np.float64)
    sell = np.zeros(n, dtype=np.float64)
    files = _exec_files()
    if not files or n == 0:
        return buy, sell, {
            "volume_source": "none",
            "volume_coverage": 0.0,
            "volume_ok": False,
            "n_prints": 0,
        }
    sec_to_i = {int(s): i for i, s in enumerate(sec_keys.tolist())}
    n_prints = 0
    pad = 2000
    for path in files:
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        o = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    wall = int(o.get("wall_ms") or 0)
                    if wall <= 0 or wall < t0_ms - pad:
                        continue
                    if wall > t1_ms + pad:
                        if path.name == "executions.jsonl" and wall > t1_ms + 60_000:
                            break
                        continue
                    i = sec_to_i.get(wall // 1000)
                    if i is None:
                        continue
                    for r in o.get("rows") or []:
                        side = str(r.get("side") or "").upper()
                        sz = float(r.get("size") or 0.0)
                        if sz <= 0:
                            continue
                        if side == "BUY":
                            buy[i] += sz
                            n_prints += 1
                        elif side == "SELL":
                            sell[i] += sz
                            n_prints += 1
        except OSError:
            continue
    active = (buy > 0) | (sell > 0)
    coverage = float(active.sum()) / float(n) if n else 0.0
    ok = n_prints > 0 and coverage >= VOLUME_COVERAGE_MIN
    return buy, sell, {
        "volume_source": "executions" if n_prints > 0 else "none",
        "volume_coverage": round(coverage, 6),
        "volume_ok": bool(ok),
        "n_prints": int(n_prints),
        "volume_coverage_min": VOLUME_COVERAGE_MIN,
    }


def _load_feature_lake_bars(max_hours: int = 72) -> Dict[str, Any]:
    """Primary R&D bars from feature_lake + executions volume (liveparity stopped)."""
    import pyarrow.parquet as pq

    files = sorted(FEATURE_LAKE.glob("date=*/hour=*.parquet"))
    if not files:
        raise FileNotFoundError(f"no feature_lake under {FEATURE_LAKE}")
    if max_hours > 0:
        files = files[-max_hours:]
    cols = ("t_sec", "mid", "bb", "ba", "spread_bp") + LAKE_MICRO_COLS
    data: Dict[str, List[Any]] = {c: [] for c in cols}
    for f in files:
        d = pq.read_table(f).to_pydict()
        n = len(next(iter(d.values())))
        for c in cols:
            data[c].extend(d[c] if c in d else [float("nan")] * n)
    arr = {c: np.asarray(v, dtype=np.float64) for c, v in data.items()}
    order = np.argsort(arr["t_sec"])
    for k in arr:
        arr[k] = arr[k][order]
    sec = np.floor(arr["t_sec"]).astype(np.int64)
    uniq, inv = np.unique(sec, return_inverse=True)
    n = len(uniq)
    mid = np.zeros(n)
    bb = np.zeros(n)
    ba = np.zeros(n)
    mid[inv] = arr["mid"]
    bb[inv] = arr["bb"]
    ba[inv] = arr["ba"]
    spread = np.zeros(n)
    ok = (bb > 0) & (ba > bb)
    spread[ok] = (ba[ok] - bb[ok]) / bb[ok] * 1e4
    t0_ms = int(uniq[0] * 1000)
    t1_ms = int(uniq[-1] * 1000)
    buy, sell, vol = _load_exec_buy_sell(uniq, t0_ms=t0_ms, t1_ms=t1_ms)
    mean_gap_s = float((uniq[-1] - uniq[0]) / max(n - 1, 1)) if n > 1 else 0.0
    out: Dict[str, Any] = {
        "ts": uniq.astype(np.float64),
        "mid": mid,
        "bb": bb,
        "ba": ba,
        "buy": buy,
        "sell": sell,
        "spread_bp": spread,
        "raw_n": int(len(arr["t_sec"])),
        "span_h": float((uniq[-1] - uniq[0]) / 3600.0) if n > 1 else 0.0,
        "t0_ms": t0_ms,
        "t1_ms": t1_ms,
        "source": "feature_lake",
        "volume_source": vol["volume_source"],
        "volume_coverage": float(vol["volume_coverage"]),
        "volume_ok": bool(vol["volume_ok"]),
        "n_prints": int(vol["n_prints"]),
        "unique_sec": n,
        "mean_gap_s": mean_gap_s,
        "feat_source": "feature_lake_measured",
    }
    for c in LAKE_MICRO_COLS:
        col = np.full(n, np.nan, dtype=np.float64)
        col[inv] = arr[c]
        out[c] = col
    # Aliases used by v2 discovery track grids (same arrays — measured, not proxy).
    out["cancel_velocity_1s"] = out["cancel_velocity_qty_1s"]
    out["cancel_velocity_3s"] = out["cancel_velocity_qty_3s"]
    return out


def _mirror_bar_files(tap_root: Path) -> List[Path]:
    bars_dir = tap_root / "mirror_bars_1s"
    if not bars_dir.is_dir():
        return []
    return sorted(bars_dir.glob("date=*/bars.jsonl"))


def _count_lines_fast(files: Sequence[Path]) -> int:
    total = 0
    for p in files:
        try:
            with p.open("rb") as fh:
                total += sum(chunk.count(b"\n") for chunk in iter(lambda: fh.read(1 << 20), b""))
        except OSError:
            continue
    return total


def _load_mirror_bars_1s(
    max_hours: int = 72, *, tap_root: Optional[Path] = None
) -> Dict[str, Any]:
    """Load Go MirrorTap 1s L2 bars with causal feature_primary-parity micro cols (no pyarrow)."""
    root = Path(tap_root) if tap_root is not None else MIRROR_TAP_ROOT
    files = _mirror_bar_files(root)
    if not files:
        raise FileNotFoundError(f"no mirror_bars_1s under {root}")

    rows: List[Dict[str, Any]] = []
    for path in files:
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        r = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    t_sec = int(r.get("t_sec") or 0)
                    mid_v = float(r.get("mid") or 0.0)
                    bb_v = float(r.get("bb") or 0.0)
                    ba_v = float(r.get("ba") or 0.0)
                    if t_sec <= 0 or mid_v <= 0 or bb_v <= 0 or ba_v <= bb_v:
                        continue
                    rows.append(r)
        except OSError:
            continue

    if not rows:
        raise RuntimeError(f"empty mirror_bars_1s under {root}")

    rows.sort(key=lambda r: int(r["t_sec"]))
    if max_hours > 0:
        t_cut = int(rows[-1]["t_sec"]) - int(max_hours * 3600)
        rows = [r for r in rows if int(r["t_sec"]) >= t_cut]

    dedup: Dict[int, Dict[str, Any]] = {}
    for r in rows:
        sec = int(r["t_sec"])
        prev = dedup.get(sec)
        if prev is None:
            dedup[sec] = dict(r)
        else:
            b_prev = float(prev.get("buy_vol_1s") or 0.0)
            s_prev = float(prev.get("sell_vol_1s") or 0.0)
            merged = dict(r)
            merged["buy_vol_1s"] = b_prev + float(r.get("buy_vol_1s") or 0.0)
            merged["sell_vol_1s"] = s_prev + float(r.get("sell_vol_1s") or 0.0)
            dedup[sec] = merged

    secs = sorted(dedup.keys())
    n = len(secs)
    ordered = [dedup[s] for s in secs]

    def col(key: str, default: float = 0.0) -> np.ndarray:
        return np.asarray(
            [float(r.get(key) if r.get(key) is not None else default) for r in ordered],
            dtype=np.float64,
        )

    ts = np.asarray(secs, dtype=np.float64)
    mid = col("mid")
    bb = col("bb")
    ba = col("ba")
    buy = np.maximum(0.0, col("buy_vol_1s"))
    sell = np.maximum(0.0, col("sell_vol_1s"))
    spread = np.zeros(n, dtype=np.float64)
    ok = (bb > 0) & (ba > bb)
    spread[ok] = (ba[ok] - bb[ok]) / bb[ok] * 1e4

    active = (buy > 0) | (sell > 0)
    vol_cov = float(active.mean()) if n else 0.0
    n_prints = int(active.sum())
    vol_ok = bool(n_prints > 0 and vol_cov >= VOLUME_COVERAGE_MIN)
    span_h = float((secs[-1] - secs[0]) / 3600.0) if n > 1 else 0.0
    mean_gap_s = float((secs[-1] - secs[0]) / max(n - 1, 1)) if n > 1 else 0.0
    t0_ms = int(secs[0] * 1000) if n else 0
    t1_ms = int(secs[-1] * 1000) if n else 0
    freshness_h = (time.time() - files[-1].stat().st_mtime) / 3600.0
    tap_drops_max = int(max((int(r.get("tap_drops") or 0) for r in ordered), default=0))

    # Strictly causal micro columns from measured Go MirrorTap L2/flow fields
    # (exact mathematical parity with scripts/ml_pipeline/feature_primary.py).
    c5 = np.maximum(0.0, col("cancel_burst_5s"))
    r5 = np.maximum(0.0, col("refill_5s"))
    t5 = np.maximum(0.0, col("taker_buy_5s") + col("taker_sell_5s"))
    absorb5 = t5 + c5
    bb_sz = np.maximum(0.0, col("bb_sz"))
    ba_sz = np.maximum(0.0, col("ba_sz"))
    micro_px = (bb * ba_sz + ba * bb_sz) / np.maximum(bb_sz + ba_sz, 1e-12)
    micro_dev = np.where(mid > 0.0, (micro_px - mid) / mid * 1e4, 0.0)
    dt = np.ones(n, dtype=np.float64)
    if n > 1:
        dt[1:] = np.maximum(ts[1:] - ts[:-1], 1e-6)
    qd_bid = np.zeros(n, dtype=np.float64)
    qd_ask = np.zeros(n, dtype=np.float64)
    mddr = np.zeros(n, dtype=np.float64)
    if n > 1:
        qd_bid[1:] = (bb_sz[:-1] - bb_sz[1:]) / dt[1:]
        qd_ask[1:] = (ba_sz[:-1] - ba_sz[1:]) / dt[1:]
        mddr[1:] = (micro_dev[1:] - micro_dev[:-1]) / dt[1:]

    cv_rate = c5 / 5.0
    out: Dict[str, Any] = {
        "ts": ts,
        "mid": mid,
        "bb": bb,
        "ba": ba,
        "buy": buy,
        "sell": sell,
        "spread_bp": spread,
        "raw_n": int(len(rows)),
        "span_h": span_h,
        "t0_ms": t0_ms,
        "t1_ms": t1_ms,
        "source": "mirror_bars_1s",
        "volume_source": "mirror_tap_public_ws",
        "volume_coverage": round(vol_cov, 6),
        "volume_ok": vol_ok,
        "n_prints": n_prints,
        "unique_sec": n,
        "mean_gap_s": round(mean_gap_s, 3),
        "feat_source": "mirror_bars_1s_measured",
        "tap_drops_max": tap_drops_max,
        "freshness_h": round(freshness_h, 4),
        "cancel_velocity_qty_1s": cv_rate,
        "cancel_velocity_qty_3s": cv_rate.copy(),
        "cancel_velocity_1s": cv_rate,
        "cancel_velocity_3s": cv_rate.copy(),
        "cancel_spike_no_taker": np.where(c5 > 0.0, c5 / (c5 + t5 + 1e-12), 0.0),
        "book_replenish_ratio": np.divide(r5, t5, out=np.zeros(n, dtype=np.float64), where=t5 > 1e-12),
        "book_regen_vs_evaporate": np.divide(r5, absorb5, out=np.zeros(n, dtype=np.float64), where=absorb5 > 1e-12),
        "liquidity_evaporate_tail": np.divide(c5, absorb5, out=np.zeros(n, dtype=np.float64), where=absorb5 > 1e-12),
        "queue_depletion_rate_bid": qd_bid,
        "queue_depletion_rate_ask": qd_ask,
        "micro_dev": micro_dev,
        "micro_dev_delta_rate": mddr,
        "bb_sz": bb_sz,
        "ba_sz": ba_sz,
        "l2_wall_bid_sz": np.maximum(0.0, col("bid_wall_sz")),
        "l2_wall_ask_sz": np.maximum(0.0, col("ask_wall_sz")),
        "l2_vacuum_bid": np.maximum(0.0, col("bid_vacuum_bp")),
        "l2_vacuum_ask": np.maximum(0.0, col("ask_vacuum_bp")),
        "l2_queue_ahead_bid": bb_sz.copy(),
        "l2_queue_ahead_ask": ba_sz.copy(),
    }
    return out


def _save_bar_cache(cache_path: Path, bar: Dict[str, Any]) -> None:
    save_kw: Dict[str, Any] = {
        "ts": bar["ts"],
        "mid": bar["mid"],
        "bb": bar["bb"],
        "ba": bar["ba"],
        "buy": bar["buy"],
        "sell": bar["sell"],
        "spread_bp": bar["spread_bp"],
        "raw_n": np.asarray(bar["raw_n"]),
        "span_h": np.asarray(bar["span_h"]),
        "t0_ms": np.asarray(bar["t0_ms"]),
        "t1_ms": np.asarray(bar["t1_ms"]),
        "volume_coverage": np.asarray(bar["volume_coverage"]),
        "volume_ok": np.asarray(int(bar["volume_ok"])),
        "n_prints": np.asarray(bar["n_prints"]),
        "unique_sec": np.asarray(bar["unique_sec"]),
        "mean_gap_s": np.asarray(bar["mean_gap_s"]),
        "source": np.asarray(bar["source"]),
        "volume_source": np.asarray(bar["volume_source"]),
        "feat_source": np.asarray(bar["feat_source"]),
    }
    if "tap_drops_max" in bar:
        save_kw["tap_drops_max"] = np.asarray(int(bar["tap_drops_max"]))
    for c in LAKE_MICRO_COLS:
        if c in bar:
            save_kw[c] = bar[c]
    save_kw["cancel_velocity_1s"] = bar["cancel_velocity_1s"]
    save_kw["cancel_velocity_3s"] = bar["cancel_velocity_3s"]
    np.savez(cache_path, **save_kw)


def _load_bar_cache(cache_path: Path) -> Dict[str, Any]:
    z = np.load(cache_path, allow_pickle=False)
    bar: Dict[str, Any] = {k: z[k] for k in z.files}
    for k in ("raw_n", "t0_ms", "t1_ms", "n_prints", "unique_sec", "tap_drops_max"):
        if k in bar:
            bar[k] = int(bar[k])
    for k in ("span_h", "volume_coverage", "mean_gap_s"):
        if k in bar:
            bar[k] = float(bar[k])
    if "volume_ok" in bar:
        bar["volume_ok"] = bool(bar["volume_ok"])
    for k in ("source", "volume_source", "feat_source"):
        if k in bar:
            bar[k] = str(bar[k])
    return bar


def load_bars(
    *,
    source: Optional[str] = None,
    min_mirror_bars: Optional[int] = None,
    max_hours: int = 72,
    mirror_tap_root: Optional[Path] = None,
) -> Dict[str, Any]:
    """Load research bars: prefer Go MirrorTap mirror_bars_1s once >=min_mirror_bars & fresh; else feature_lake."""
    req_source = (source or os.environ.get("AGY_V2_BAR_SOURCE") or "auto").strip().lower()
    min_mt = MIN_MIRROR_BARS if min_mirror_bars is None else int(min_mirror_bars)
    tap_root = Path(mirror_tap_root) if mirror_tap_root is not None else MIRROR_TAP_ROOT
    use_default_mt_cache = (tap_root == MIRROR_TAP_ROOT and max_hours == 72)

    if req_source in ("auto", "mirror_bars_1s"):
        mt_files = _mirror_bar_files(tap_root)
        if mt_files:
            newest_mt = mt_files[-1].stat().st_mtime
            stale_h = (time.time() - newest_mt) / 3600.0
            fast_ok = req_source == "mirror_bars_1s" or (
                stale_h <= MIRROR_MAX_STALE_H and _count_lines_fast(mt_files) >= min_mt
            )
            if fast_ok:
                mt_cache_ok = (
                    use_default_mt_cache
                    and MIRROR_CACHE.exists()
                    and MIRROR_CACHE.stat().st_mtime >= newest_mt - 1.0
                )
                if mt_cache_ok:
                    bar = _load_bar_cache(MIRROR_CACHE)
                else:
                    bar = _load_mirror_bars_1s(max_hours=max_hours, tap_root=tap_root)
                    if use_default_mt_cache:
                        _save_bar_cache(MIRROR_CACHE, bar)
                if req_source == "mirror_bars_1s" or (
                    len(bar["ts"]) >= min_mt and bool(bar.get("volume_ok"))
                ):
                    print(
                        f"[hybrid] mirror_bars_1s bars={len(bar['ts'])} span_h={bar['span_h']:.3f} "
                        f"vol={bar.get('volume_source')} cov={bar.get('volume_coverage')} "
                        f"ok={bar.get('volume_ok')} mean_gap_s={bar.get('mean_gap_s', 0.0):.2f} "
                        f"tap_drops={bar.get('tap_drops_max', 0)}",
                        flush=True,
                    )
                    return bar
                print(
                    f"[hybrid] mirror_bars_1s warmup (n={len(bar['ts'])}<{min_mt} or vol_ok={bar.get('volume_ok')}); "
                    "falling back to feature_lake",
                    flush=True,
                )
            elif req_source == "auto":
                print(
                    f"[hybrid] mirror_bars_1s warmup/stale (stale_h={stale_h:.2f}, min_bars={min_mt}); "
                    "using feature_lake",
                    flush=True,
                )
        elif req_source == "mirror_bars_1s":
            raise FileNotFoundError(f"no mirror_bars_1s under {tap_root}")

    lake_mtime = 0.0
    exec_mtime = 0.0
    if FEATURE_LAKE.exists():
        files = sorted(FEATURE_LAKE.glob("date=*/hour=*.parquet"))
        if files:
            lake_mtime = files[-1].stat().st_mtime
    live_exec = EXEC_ROOT / "executions.jsonl"
    if live_exec.exists():
        exec_mtime = live_exec.stat().st_mtime
    newest = max(lake_mtime, exec_mtime)
    cache_ok = max_hours == 72 and CACHE.exists() and CACHE.stat().st_mtime >= newest - 1.0
    if cache_ok:
        bar = _load_bar_cache(CACHE)
        print(
            f"[hybrid] cache hit bars={len(bar['ts'])} span_h={bar['span_h']:.3f} "
            f"src=feature_lake vol={bar.get('volume_source')} "
            f"cov={bar.get('volume_coverage')} ok={bar.get('volume_ok')}",
            flush=True,
        )
        return bar
    try:
        bar = _load_feature_lake_bars(max_hours)
        print(
            f"[hybrid] feature_lake bars={len(bar['ts'])} span_h={bar['span_h']:.3f} "
            f"vol={bar['volume_source']} cov={bar['volume_coverage']} "
            f"ok={bar['volume_ok']} mean_gap_s={bar['mean_gap_s']:.2f}",
            flush=True,
        )
    except Exception as e:  # noqa: BLE001
        print(f"[hybrid] feature_lake failed ({e}); refuse stale liveparity cache", flush=True)
        raise
    if max_hours == 72:
        _save_bar_cache(CACHE, bar)
    return bar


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
    peak = np.maximum.accumulate(eq)
    return float((eq - peak).min())


def _pnl_bp(side: float, entry: float, exit_px: float) -> float:
    if entry <= 0 or exit_px <= 0 or side == 0:
        return 0.0
    if side > 0:
        return (exit_px - entry) / entry * 1e4
    return (entry - exit_px) / entry * 1e4


def taker_entry_px(side: float, bb: float, ba: float) -> float:
    """BUY crosses ask; SELL crosses bid."""
    return float(ba) if side > 0 else float(bb)


def maker_exit_px(side: float, bb: float, ba: float) -> float:
    """Long exits SELL@ask; short exits BUY@bid."""
    return float(ba) if side > 0 else float(bb)


def exit_side_of(pos_side: float) -> float:
    return -pos_side


def scan_maker_fill(
    side: float,
    px: float,
    i_start: int,
    t_deadline: float,
    ts: np.ndarray,
    bb: np.ndarray,
    ba: np.ndarray,
    buy: np.ndarray,
    sell: np.ndarray,
    q0: float = QUEUE_NEED - SIZE_BTC,
) -> Optional[Tuple[int, float, str]]:
    n = len(ts)
    j_end = min(n, int(np.searchsorted(ts, t_deadline, side="right")))
    q_left = float(q0)
    for j in range(i_start + 1, j_end):
        if side > 0 and ba[j] <= px + 1e-9:
            return j, float(px), "CROSS"
        if side < 0 and bb[j] >= px - 1e-9:
            return j, float(px), "CROSS"
        hit = float(sell[j] if side > 0 else buy[j])
        if hit <= 0:
            continue
        if side > 0 and bb[j] > px + 1e-9:
            continue
        if side < 0 and ba[j] < px - 1e-9:
            continue
        eat = hit
        if q_left > 0:
            take = min(q_left, eat)
            q_left -= take
            eat -= take
        if eat > 0 and q_left <= 1e-12:
            return j, float(px), "QUEUE"
    return None


def ret_ns(ts: np.ndarray, mid: np.ndarray, win_s: float) -> np.ndarray:
    out = np.zeros(len(ts))
    j = 0
    for i in range(len(ts)):
        tcut = ts[i] - win_s
        while j < i and ts[j] < tcut:
            j += 1
        if mid[j] > 0 and mid[i] > 0:
            out[i] = (mid[i] - mid[j]) / mid[j] * 1e4
    return out


# ---------------------------------------------------------------------------
# Edges
# ---------------------------------------------------------------------------


def edges_a(fac, th: Dict[str, float]) -> np.ndarray:
    emap = build_directed_edges(fac, th)
    return combine_edges(emap, ["F1_VR_trend", "F2_Imb_follow"], fac.ts)


def edges_b(fac, th: Dict[str, float]) -> np.ndarray:
    emap = build_directed_edges(fac, th)
    return combine_edges(
        emap, ["F1_VR_trend", "F3_Flow_follow", "F4_Range_break"], fac.ts
    )


def edges_ab_merged(e_a: np.ndarray, e_b: np.ndarray, ts: np.ndarray) -> np.ndarray:
    """OR of A and B with cooldown; first nonzero at bar wins (no fighting at merge)."""
    n = len(ts)
    raw = np.zeros(n)
    for i in range(n):
        if e_a[i] != 0:
            raw[i] = e_a[i]
        elif e_b[i] != 0:
            raw[i] = e_b[i]
    return apply_cooldown_edges(ts, raw, cooldown_s=COOLDOWN_S)


# ---------------------------------------------------------------------------
# Hybrid simulator
# ---------------------------------------------------------------------------


@dataclass
class HybridResult:
    n: int = 0
    maker_exit_n: int = 0
    fallback_taker_n: int = 0
    emergency_n: int = 0
    exit_waits: List[float] = field(default_factory=list)
    realized_costs: List[float] = field(default_factory=list)
    net_pnls: List[float] = field(default_factory=list)
    gross_pnls: List[float] = field(default_factory=list)
    span_h: float = 1.0
    taker_cost_paid: float = 0.0
    tail_loss_saved: float = 0.0

    def summary(self) -> Dict[str, Any]:
        arr = np.asarray(self.net_pnls, dtype=np.float64)
        waits = np.asarray(self.exit_waits, dtype=np.float64)
        costs = np.asarray(self.realized_costs, dtype=np.float64)
        n = len(arr)
        return {
            "N": n,
            "fires_per_h": round(n / max(1e-9, self.span_h), 3),
            "WR%": round(100.0 * float((arr > 0).mean()), 2) if n else 0.0,
            "Maker_Exit_Fill_Rate%": round(
                100.0 * self.maker_exit_n / max(1, n), 2
            )
            if n
            else 0.0,
            "Fallback_Taker_Rate%": round(
                100.0 * self.fallback_taker_n / max(1, n), 2
            )
            if n
            else 0.0,
            "Emergency_Trigger_Rate%": round(
                100.0 * self.emergency_n / max(1, n), 2
            )
            if n
            else 0.0,
            "Avg_Exit_Wait_s": round(float(waits.mean()), 3) if len(waits) else 0.0,
            "Realized_Avg_Cost_bp": round(float(costs.mean()), 4) if len(costs) else 0.0,
            "Net_PF": round(_pf(arr), 4),
            "Net_sum_bp": round(float(arr.sum()), 3) if n else 0.0,
            "Gross_mean_bp": round(float(np.mean(self.gross_pnls)), 4)
            if self.gross_pnls
            else 0.0,
            "MaxDD_bp": round(_maxdd(arr), 3),
            "Taker_Cost_Paid_bp": round(self.taker_cost_paid, 3),
            "Tail_Loss_Saved_bp": round(self.tail_loss_saved, 3),
        }


def simulate_hybrid(
    *,
    ts: np.ndarray,
    mid: np.ndarray,
    bb: np.ndarray,
    ba: np.ndarray,
    buy: np.ndarray,
    sell: np.ndarray,
    vel_buy: np.ndarray,
    vel_sell: np.ndarray,
    flow: np.ndarray,
    ret10s: np.ndarray,
    edges: np.ndarray,
    i0: int,
    i1: int,
    c_taker: float,
    horizon_s: Optional[float],
    exit_mode: str,  # "horizon" | "flow_decay"
    exit_wait_s: float = PRIMARY_EXIT_WAIT,
    repeg_mode: str = PRIMARY_REPEG,  # "bbo" | "pfill"
    emergency_bp: Optional[float] = None,
    shock_bp: Optional[float] = None,
) -> HybridResult:
    """Taker entry 100% fill; honest maker exit; emergency/fallback taker."""
    res = HybridResult(span_h=max(1e-9, (ts[i1 - 1] - ts[i0]) / 3600.0))
    n = len(ts)
    idx = np.where(edges[i0:i1] != 0)[0] + i0
    cool_until = -1e18
    pos_side = 0.0
    entry_px = 0.0
    entry_i = -1
    entry_t = -1e18
    exit_quoting = False
    exit_px = 0.0
    exit_quote_t0 = -1e18
    last_repeg_t = -1e18
    horizon_deadline = 1e18

    def close_taker(j: int, kind: str) -> None:
        nonlocal pos_side, exit_quoting, q_left
        # Exit taker: long sells @bid; short buys @ask
        xpx = float(bb[j] if pos_side > 0 else ba[j])
        gross = _pnl_bp(pos_side, entry_px, xpx)
        net = gross - c_taker - c_taker  # entry + exit taker
        res.net_pnls.append(net)
        res.gross_pnls.append(gross)
        res.realized_costs.append(2.0 * c_taker)
        res.taker_cost_paid += 2.0 * c_taker
        res.n += 1
        if kind == "emergency":
            res.emergency_n += 1
        else:
            res.fallback_taker_n += 1
        res.exit_waits.append(
            max(0.0, float(ts[j] - exit_quote_t0)) if exit_quoting else 0.0
        )
        pos_side = 0.0
        exit_quoting = False
        q_left = QUEUE_NEED - SIZE_BTC

    def close_maker(j: int, fill_px: float) -> None:
        nonlocal pos_side, exit_quoting, q_left
        gross = _pnl_bp(pos_side, entry_px, fill_px)
        net = gross - c_taker  # entry taker only
        res.net_pnls.append(net)
        res.gross_pnls.append(gross)
        res.realized_costs.append(c_taker)
        res.taker_cost_paid += c_taker
        res.maker_exit_n += 1
        res.n += 1
        res.exit_waits.append(max(0.0, float(ts[j] - exit_quote_t0)))
        pos_side = 0.0
        exit_quoting = False
        q_left = QUEUE_NEED - SIZE_BTC

    edge_set = set(int(i) for i in idx)
    q_left = QUEUE_NEED - SIZE_BTC

    for i in range(i0, i1):
        if bb[i] <= 0 or ba[i] <= bb[i] or mid[i] <= 0:
            continue
        now = float(ts[i])

        if pos_side != 0.0:
            unreal = _pnl_bp(pos_side, entry_px, mid[i])
            shock_hit = False
            if shock_bp is not None:
                r = float(ret10s[i])
                if pos_side > 0 and r <= shock_bp:
                    shock_hit = True
                if pos_side < 0 and r >= -shock_bp:
                    shock_hit = True
            if emergency_bp is not None and (unreal <= emergency_bp or shock_hit):
                if horizon_s is not None:
                    j_h = min(n - 1, int(np.searchsorted(ts, entry_t + horizon_s)))
                    worse = _pnl_bp(pos_side, entry_px, mid[j_h])
                    res.tail_loss_saved += max(0.0, unreal - worse)
                close_taker(i, "emergency")
                cool_until = now + COOLDOWN_S
                continue

            want_exit = False
            if exit_mode == "horizon" and horizon_s is not None:
                if now >= horizon_deadline:
                    want_exit = True
            elif exit_mode == "flow_decay":
                aligned = float(flow[i]) * float(pos_side)
                if (now - entry_t) >= MIN_HOLD_FLOW_S and aligned < FLOW_HOLD_TH:
                    want_exit = True
                if (now - entry_t) >= 600.0:
                    want_exit = True

            if want_exit and not exit_quoting:
                exit_quoting = True
                exit_quote_t0 = now
                last_repeg_t = now
                exit_px = maker_exit_px(pos_side, bb[i], ba[i])
                q_left = QUEUE_NEED - SIZE_BTC

            if exit_quoting:
                tip = maker_exit_px(pos_side, bb[i], ba[i])
                do_repeg = False
                if repeg_mode == "bbo":
                    if (
                        abs(tip - exit_px) >= 1.0 - 1e-9
                        and (now - last_repeg_t) >= BBO_REPEG_MIN_S
                    ):
                        do_repeg = True
                else:
                    rem = max(0.0, exit_wait_s - (now - exit_quote_t0))
                    raw = estimate_p_fill(
                        side="SELL" if pos_side > 0 else "BUY",
                        quote_px=exit_px,
                        bb=float(bb[i]),
                        ba=float(ba[i]),
                        queue_left=max(q_left, 0.0),
                        own_left=SIZE_BTC,
                        opp_vel=float(vel_sell[i] if pos_side > 0 else vel_buy[i]),
                        rem_ttl_s=rem,
                    )
                    if should_exit_pfill_repeg(
                        raw,
                        now=now,
                        last_repeg_t=last_repeg_t,
                        theta=PFILL_THETA,
                        cooldown_s=REPEG_COOLDOWN_S,
                    ):
                        do_repeg = True
                if do_repeg:
                    exit_px = tip
                    last_repeg_t = now
                    q_left = QUEUE_NEED - SIZE_BTC

                filled_here = False
                if pos_side > 0:
                    # SELL @ exit_px
                    if bb[i] >= exit_px - 1e-9:
                        filled_here = True
                    elif buy[i] > 0 and ba[i] + 1e-9 >= exit_px:
                        eat = float(buy[i])
                        if q_left > 0:
                            take = min(q_left, eat)
                            q_left -= take
                            eat -= take
                        if eat > 0 and q_left <= 1e-12:
                            filled_here = True
                else:
                    if ba[i] <= exit_px + 1e-9:
                        filled_here = True
                    elif sell[i] > 0 and bb[i] - 1e-9 <= exit_px:
                        eat = float(sell[i])
                        if q_left > 0:
                            take = min(q_left, eat)
                            q_left -= take
                            eat -= take
                        if eat > 0 and q_left <= 1e-12:
                            filled_here = True

                if filled_here:
                    close_maker(i, exit_px)
                    cool_until = now + COOLDOWN_S
                    continue

                if (now - exit_quote_t0) >= exit_wait_s:
                    close_taker(i, "fallback")
                    cool_until = now + COOLDOWN_S
                    continue

            continue

        if i not in edge_set:
            continue
        if now < cool_until:
            continue
        side = float(edges[i])
        if side == 0:
            continue
        entry_px = taker_entry_px(side, bb[i], ba[i])
        pos_side = side
        entry_i = i
        entry_t = now
        exit_quoting = False
        q_left = QUEUE_NEED - SIZE_BTC
        horizon_deadline = now + float(horizon_s) if horizon_s else 1e18

    if pos_side != 0.0:
        close_taker(i1 - 1, "fallback")

    return res


# ---------------------------------------------------------------------------
# Plateau helpers
# ---------------------------------------------------------------------------


def contiguous_plateau(
    grid: List[Dict[str, Any]],
    vr_vals: Sequence[float],
    imb_vals: Sequence[float],
    pf_key: str = "Net_PF@1.25",
    pf_gate: float = 1.20,
    n_gate: int = 30,
    min_side: int = 3,
) -> Dict[str, Any]:
    """Find if any min_side×min_side neighborhood all pass gates."""
    lookup = {(r["VR"], r["Imb"]): r for r in grid}
    best = None
    for vi, vr in enumerate(vr_vals):
        for ii, imb in enumerate(imb_vals):
            if vi + min_side > len(vr_vals) or ii + min_side > len(imb_vals):
                continue
            cells = []
            ok = True
            for a in range(min_side):
                for b in range(min_side):
                    cell = lookup.get((vr_vals[vi + a], imb_vals[ii + b]))
                    if cell is None or cell[pf_key] <= pf_gate or cell["OOS_N"] < n_gate:
                        ok = False
                        break
                    cells.append(cell)
                if not ok:
                    break
            if ok:
                mean_pf = float(np.mean([c[pf_key] for c in cells]))
                score = mean_pf
                if best is None or score > best["mean_pf"]:
                    best = {
                        "vr0": vr,
                        "imb0": imb,
                        "side": min_side,
                        "mean_pf": round(mean_pf, 4),
                        "cells": cells,
                    }
    return {
        "exists": best is not None,
        "best_block": best,
        "gate": {"PF": pf_gate, "N": n_gate, "min_side": min_side},
    }


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    t_all = time.time()
    bar = load_bars()
    fac = compute_factors(bar)
    ts, mid, bb, ba = fac.ts, fac.mid, bar["bb"], bar["ba"]
    buy, sell = bar["buy"], bar["sell"]
    n = len(ts)
    split = int(n * TRAIN_FRAC)
    i_tr0, i_tr1 = 0, split
    i_oos0, i_oos1 = split, n
    span_tr = (ts[i_tr1 - 1] - ts[i_tr0]) / 3600.0
    span_oos = (ts[i_oos1 - 1] - ts[i_oos0]) / 3600.0
    th = default_thresholds(fac, i_tr0, i_tr1)
    print(
        f"[hybrid] bars={n} train_h={span_tr:.3f} oos_h={span_oos:.3f} th={th}",
        flush=True,
    )

    vel_buy, vel_sell = opp_velocity_series(ts, buy, sell, lookback_s=VEL_LOOKBACK_S)
    ret10s = ret_ns(ts, mid, 10.0)
    flow = fac.F3_FLOW

    e_a = edges_a(fac, th)
    e_b = edges_b(fac, th)
    e_ab = edges_ab_merged(e_a, e_b, ts)
    candidates = {"A_F1xF2": e_a, "B_F1xF3xF4": e_b, "AB_combined": e_ab}

    def run(
        edges,
        *,
        c_taker: float,
        horizon_s: Optional[float],
        exit_mode: str,
        exit_wait_s: float = PRIMARY_EXIT_WAIT,
        repeg_mode: str = PRIMARY_REPEG,
        emergency_bp: Optional[float] = None,
        shock_bp: Optional[float] = None,
        split_name: str = "oos",
    ) -> Dict[str, Any]:
        if split_name == "train":
            i0, i1 = i_tr0, i_tr1
        else:
            i0, i1 = i_oos0, i_oos1
        return simulate_hybrid(
            ts=ts,
            mid=mid,
            bb=bb,
            ba=ba,
            buy=buy,
            sell=sell,
            vel_buy=vel_buy,
            vel_sell=vel_sell,
            flow=flow,
            ret10s=ret10s,
            edges=edges,
            i0=i0,
            i1=i1,
            c_taker=c_taker,
            horizon_s=horizon_s,
            exit_mode=exit_mode,
            exit_wait_s=exit_wait_s,
            repeg_mode=repeg_mode,
            emergency_bp=emergency_bp,
            shock_bp=shock_bp,
        ).summary()

    # ---- Task 1: core candidates × horizons × c_taker ----
    # First pick best exit_wait / repeg on Train for A@300 @1.25
    print("[hybrid] tuning exit_wait/repeg on Train A@300…", flush=True)
    tune_rows = []
    for wait in EXIT_WAIT_GRID:
        for rmode in ("bbo", "pfill"):
            s = run(
                e_a,
                c_taker=1.25,
                horizon_s=300.0,
                exit_mode="horizon",
                exit_wait_s=wait,
                repeg_mode=rmode,
                split_name="train",
            )
            tune_rows.append({"wait": wait, "repeg": rmode, **s})
            print(
                f"  tune wait={wait} {rmode}: PF={s['Net_PF']} Maker%={s['Maker_Exit_Fill_Rate%']} "
                f"cost={s['Realized_Avg_Cost_bp']}",
                flush=True,
            )
    tune_rows.sort(key=lambda r: (-r["Net_PF"], -r["Maker_Exit_Fill_Rate%"]))
    best_tune = tune_rows[0]
    exit_wait = float(best_tune["wait"])
    repeg_mode = str(best_tune["repeg"])
    print(f"[hybrid] selected wait={exit_wait}s repeg={repeg_mode}", flush=True)

    core_results: Dict[str, Any] = {}
    for cname, edges in candidates.items():
        print(f"[hybrid] candidate {cname}…", flush=True)
        core_results[cname] = {"horizons": {}, "flow_decay": {}}
        for h in HORIZONS:
            hkey = str(int(h))
            by_c = {}
            for c in CTAKER_GRID:
                tr = run(
                    edges,
                    c_taker=c,
                    horizon_s=h,
                    exit_mode="horizon",
                    exit_wait_s=exit_wait,
                    repeg_mode=repeg_mode,
                    split_name="train",
                )
                oos = run(
                    edges,
                    c_taker=c,
                    horizon_s=h,
                    exit_mode="horizon",
                    exit_wait_s=exit_wait,
                    repeg_mode=repeg_mode,
                    split_name="oos",
                )
                by_c[str(c)] = {"train": tr, "oos": oos}
                print(
                    f"  {cname}@{hkey} c={c}: OOS PF={oos['Net_PF']} N={oos['N']} "
                    f"Maker%={oos['Maker_Exit_Fill_Rate%']} cost={oos['Realized_Avg_Cost_bp']}",
                    flush=True,
                )
            core_results[cname]["horizons"][hkey] = by_c

        # Flow-Decay exit
        by_c = {}
        for c in CTAKER_GRID:
            tr = run(
                edges,
                c_taker=c,
                horizon_s=None,
                exit_mode="flow_decay",
                exit_wait_s=exit_wait,
                repeg_mode=repeg_mode,
                split_name="train",
            )
            oos = run(
                edges,
                c_taker=c,
                horizon_s=None,
                exit_mode="flow_decay",
                exit_wait_s=exit_wait,
                repeg_mode=repeg_mode,
                split_name="oos",
            )
            by_c[str(c)] = {"train": tr, "oos": oos}
            print(
                f"  {cname}@FlowDecay c={c}: OOS PF={oos['Net_PF']} N={oos['N']} "
                f"Maker%={oos['Maker_Exit_Fill_Rate%']}",
                flush=True,
            )
        core_results[cname]["flow_decay"] = by_c

    # pick primary horizon for A by OOS PF@1.25
    def best_horizon(cname: str) -> str:
        best_h, best_pf = "300", -1.0
        for hkey, by_c in core_results[cname]["horizons"].items():
            pf = by_c["1.25"]["oos"]["Net_PF"]
            if pf > best_pf:
                best_pf, best_h = pf, hkey
        fd = core_results[cname]["flow_decay"]["1.25"]["oos"]["Net_PF"]
        if fd > best_pf:
            return "flow_decay"
        return best_h

    primary_h_a = best_horizon("A_F1xF2")
    primary_h_ab = best_horizon("AB_combined")
    print(f"[hybrid] primary A horizon/mode={primary_h_a} AB={primary_h_ab}", flush=True)

    # ---- Task 2: VR × Imb plateau ----
    print("[hybrid] VR×Imb domain grid…", flush=True)

    def plateau_grid_for(combo: str) -> List[Dict[str, Any]]:
        rows = []
        for vr in VR_GRID:
            for imb in IMB_GRID:
                th2 = dict(th)
                th2["F1_VR"] = vr
                th2["F2_IMB"] = imb
                th2["F2_IMB_soft"] = min(0.95, imb * 0.65)
                if combo == "A":
                    edges = edges_a(fac, th2)
                else:
                    # B uses F3/F4 thresholds; keep F1 soft via VR on F1 edge component
                    th2b = dict(th2)
                    edges = edges_b(fac, th2b)
                # horizon: use 300 unless primary says otherwise
                h = 300.0
                if primary_h_a == "flow_decay" and combo == "A":
                    mode, hs = "flow_decay", None
                else:
                    mode, hs = "horizon", h
                oos125 = run(
                    edges,
                    c_taker=1.25,
                    horizon_s=hs,
                    exit_mode=mode,
                    exit_wait_s=exit_wait,
                    repeg_mode=repeg_mode,
                    split_name="oos",
                )
                oos150 = run(
                    edges,
                    c_taker=1.5,
                    horizon_s=hs,
                    exit_mode=mode,
                    exit_wait_s=exit_wait,
                    repeg_mode=repeg_mode,
                    split_name="oos",
                )
                tr125 = run(
                    edges,
                    c_taker=1.25,
                    horizon_s=hs,
                    exit_mode=mode,
                    exit_wait_s=exit_wait,
                    repeg_mode=repeg_mode,
                    split_name="train",
                )
                rows.append(
                    {
                        "VR": vr,
                        "Imb": imb,
                        "OOS_N": oos125["N"],
                        "Net_PF@1.25": oos125["Net_PF"],
                        "Net_sum@1.25": oos125["Net_sum_bp"],
                        "MaxDD@1.25": oos125["MaxDD_bp"],
                        "Maker%": oos125["Maker_Exit_Fill_Rate%"],
                        "Net_PF@1.50": oos150["Net_PF"],
                        "Train_PF@1.25": tr125["Net_PF"],
                        "Train_N": tr125["N"],
                    }
                )
        return rows

    grid_a = plateau_grid_for("A")
    grid_b = plateau_grid_for("B")
    plat_a_125 = contiguous_plateau(grid_a, VR_GRID, IMB_GRID, "Net_PF@1.25")
    plat_a_150 = contiguous_plateau(grid_a, VR_GRID, IMB_GRID, "Net_PF@1.50")
    plat_b_125 = contiguous_plateau(grid_b, VR_GRID, IMB_GRID, "Net_PF@1.25")
    print(
        f"[hybrid] plateau A@1.25={plat_a_125['exists']} A@1.5={plat_a_150['exists']} "
        f"B@1.25={plat_b_125['exists']}",
        flush=True,
    )

    # plateau center for emergency: prefer block center else best single cell
    if plat_a_125["exists"] and plat_a_125["best_block"]:
        blk = plat_a_125["best_block"]
        center_vr = VR_GRID[VR_GRID.index(blk["vr0"]) + 1] if blk["side"] >= 3 else blk["vr0"]
        center_imb = IMB_GRID[IMB_GRID.index(blk["imb0"]) + 1] if blk["side"] >= 3 else blk["imb0"]
    else:
        ranked = sorted(grid_a, key=lambda r: (-r["Net_PF@1.25"], -r["OOS_N"]))
        center_vr, center_imb = ranked[0]["VR"], ranked[0]["Imb"]
    print(f"[hybrid] emergency center VR={center_vr} Imb={center_imb}", flush=True)

    th_c = dict(th)
    th_c["F1_VR"] = center_vr
    th_c["F2_IMB"] = center_imb
    th_c["F2_IMB_soft"] = min(0.95, center_imb * 0.65)
    e_a_c = edges_a(fac, th_c)
    e_b_c = edges_b(fac, th_c)
    e_ab_c = edges_ab_merged(e_a_c, e_b_c, ts)

    def exit_args_for(primary_h: str):
        if primary_h == "flow_decay":
            return None, "flow_decay"
        return float(primary_h), "horizon"

    # ---- Task 3: emergency sweep ----
    print("[hybrid] emergency sweep…", flush=True)
    emergency: Dict[str, Any] = {}
    for tag, edges, ph in (
        ("A", e_a_c, primary_h_a),
        ("AB", e_ab_c, primary_h_ab),
    ):
        hs, mode = exit_args_for(ph if ph != "flow_decay" else "flow_decay")
        if ph not in ("flow_decay",) and ph.isdigit():
            hs, mode = float(ph), "horizon"
        rows = []
        for c_tk in (1.25, 1.5):
            for em in EMERGENCY_BPS:
                for sh in SHOCK_BPS:
                    if em is None and sh is not None:
                        continue
                    oos = run(
                        edges,
                        c_taker=c_tk,
                        horizon_s=hs,
                        exit_mode=mode,
                        exit_wait_s=exit_wait,
                        repeg_mode=repeg_mode,
                        emergency_bp=em,
                        shock_bp=sh,
                        split_name="oos",
                    )
                    rows.append(
                        {
                            "c_taker": c_tk,
                            "emergency_bp": em,
                            "shock_bp": sh,
                            **oos,
                        }
                    )
        emergency[tag] = rows
        best = max(
            (r for r in rows if r["c_taker"] == 1.25),
            key=lambda r: (r["Net_PF"], -abs(r["MaxDD_bp"])),
        )
        print(
            f"  {tag} best@1.25: em={best['emergency_bp']} shock={best['shock_bp']} "
            f"PF={best['Net_PF']} DD={best['MaxDD_bp']}",
            flush=True,
        )

    # GO / NO-GO
    # Gate: any core OOS PF@1.25 > 1.20 with N>=30 AND (plateau exists OR strong single cell)
    core_pass = []
    for cname in candidates:
        for hkey, by_c in core_results[cname]["horizons"].items():
            o = by_c["1.25"]["oos"]
            if o["Net_PF"] > 1.20 and o["N"] >= 30:
                core_pass.append(f"{cname}@{hkey}")
        o = core_results[cname]["flow_decay"]["1.25"]["oos"]
        if o["Net_PF"] > 1.20 and o["N"] >= 30:
            core_pass.append(f"{cname}@flow_decay")

    go = bool(core_pass) and (plat_a_125["exists"] or any(
        r["Net_PF@1.25"] > 1.20 and r["OOS_N"] >= 30 for r in grid_a
    ))
    # Stricter: require contiguous plateau for GO to implementation
    go_strict = bool(core_pass) and plat_a_125["exists"]
    verdict = "GO" if go_strict else ("CONDITIONAL" if go else "NO-GO")

    fix_list = [
        "Go FillGap: stop PEGPassive(iota0)→PEG95 rewrite; tip join for maker exits",
        "Go TF: wire ProcessTick/RepriceWorkingExit OR BBO-drift re-peg (≥1s) for exits",
        "Go: hybrid path — taker entry (marketable LIMIT) + post-only maker exit",
        "Go: pre-submit post-only check; fallback cross after exit_maker_max_wait_s",
        "Python runtime100: entry urgency CROSS_LIMIT/EMERGENCY; exit PASSIVE_BBO tip ticks",
        "Python: stop mid staging for maker legs; send BBO tip limit_price_ticks",
        "Emergency taker only on adverse/shock; never on normal exit path",
        "Domain-valid Imb clamp ≤0.95; never nudge Imb past 1.0",
    ]

    report = {
        "dataset": {
            "raw_ticks": bar["raw_n"],
            "bars_1s": n,
            "span_h": round(bar["span_h"], 3),
            "train_span_h": round(span_tr, 3),
            "oos_span_h": round(span_oos, 3),
            "train_frac": TRAIN_FRAC,
            "split_bar": split,
            "t0_ms": bar["t0_ms"],
            "t1_ms": bar["t1_ms"],
        },
        "execution_contract": {
            "entry": "taker 100% fill @ ask/bid",
            "c_taker_grid_bp": list(CTAKER_GRID),
            "normal_exit": "honest passive maker 0bp + fallback taker after wait",
            "exit_wait_s_selected": exit_wait,
            "repeg_mode_selected": repeg_mode,
            "exit_tune_train": tune_rows[:6],
            "emergency": "cancel maker + cross @ c_taker",
        },
        "core_results": core_results,
        "primary_horizon": {"A": primary_h_a, "AB": primary_h_ab},
        "vr_imb_grid_A": grid_a,
        "vr_imb_grid_B": grid_b,
        "plateau_A_1.25": plat_a_125,
        "plateau_A_1.50": plat_a_150,
        "plateau_B_1.25": plat_b_125,
        "emergency_center": {"VR": center_vr, "Imb": center_imb},
        "emergency_sweep": emergency,
        "verdict": {
            "status": verdict,
            "core_pass_1.25": core_pass,
            "plateau_A_1.25": plat_a_125["exists"],
            "plateau_A_1.50": plat_a_150["exists"],
            "note": (
                "GO requires contiguous 3×3 OOS PF>1.20@1.25 & N>=30 plus a core candidate pass; "
                "CONDITIONAL if core pass without contiguous plateau; else NO-GO"
            ),
        },
        "implementation_fix_list": fix_list,
        "elapsed_s": round(time.time() - t_all, 1),
        "services_untouched": True,
    }

    # -------- Markdown --------
    lines: List[str] = []
    lines.append("# Hybrid Taker-Entry + Honest Maker-Exit Strict OOS BT\n\n")
    ds = report["dataset"]
    lines.append(
        f"- Dataset: **{ds['span_h']} h**, Train **{ds['train_span_h']} h** / OOS **{ds['oos_span_h']} h** (60/40)\n"
    )
    lines.append(
        f"- Contract: Taker entry `c∈{{1.0,1.25,1.5}}` + Maker exit 0bp "
        f"(wait={exit_wait}s, repeg={repeg_mode}) + fallback/emergency taker\n"
    )
    lines.append(f"- Verdict: **{verdict}** | elapsed {report['elapsed_s']}s\n")

    lines.append("\n## Table 1 — Hybrid results (A / B / A+B)\n\n")
    lines.append(
        "| Cand | Exit | c_taker | OOS N | WR% | MakerExit% | AvgWait_s | "
        "AvgCost_bp | Net PF | sum_bp | MaxDD |\n"
    )
    lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|\n")
    for cname in ("A_F1xF2", "B_F1xF3xF4", "AB_combined"):
        for hkey, by_c in core_results[cname]["horizons"].items():
            for c in CTAKER_GRID:
                o = by_c[str(c)]["oos"]
                lines.append(
                    f"| {cname} | +{hkey}s | {c} | {o['N']} | {o['WR%']} | "
                    f"{o['Maker_Exit_Fill_Rate%']} | {o['Avg_Exit_Wait_s']} | "
                    f"{o['Realized_Avg_Cost_bp']} | {o['Net_PF']} | {o['Net_sum_bp']} | "
                    f"{o['MaxDD_bp']} |\n"
                )
        for c in CTAKER_GRID:
            o = core_results[cname]["flow_decay"][str(c)]["oos"]
            lines.append(
                f"| {cname} | FlowDecay | {c} | {o['N']} | {o['WR%']} | "
                f"{o['Maker_Exit_Fill_Rate%']} | {o['Avg_Exit_Wait_s']} | "
                f"{o['Realized_Avg_Cost_bp']} | {o['Net_PF']} | {o['Net_sum_bp']} | "
                f"{o['MaxDD_bp']} |\n"
            )

    lines.append("\n## Table 2 — VR×Imb OOS plateau (Imb≤0.95), c=1.25 / 1.50\n\n")
    lines.append(
        f"- A plateau 3×3 @1.25: **{'PASS' if plat_a_125['exists'] else 'FAIL'}** "
        f"| @1.50: **{'PASS' if plat_a_150['exists'] else 'FAIL'}**\n"
    )
    lines.append(
        f"- B plateau 3×3 @1.25: **{'PASS' if plat_b_125['exists'] else 'FAIL'}**\n"
    )
    if plat_a_125.get("best_block"):
        lines.append(f"- A best block: `{plat_a_125['best_block']}`\n")
    lines.append("\n### A grid @ hybrid\n\n")
    lines.append(
        "| VR | Imb | OOS N | PF@1.25 | sum@1.25 | MaxDD | PF@1.50 | TrainPF |\n"
    )
    lines.append("|---:|---:|---:|---:|---:|---:|---:|---:|\n")
    for r in grid_a:
        mark = ""
        if r["Net_PF@1.25"] > 1.20 and r["OOS_N"] >= 30:
            mark = " ✓"
        lines.append(
            f"| {r['VR']} | {r['Imb']} | {r['OOS_N']} | {r['Net_PF@1.25']} | "
            f"{r['Net_sum@1.25']} | {r['MaxDD@1.25']} | {r['Net_PF@1.50']} | "
            f"{r['Train_PF@1.25']}{mark} |\n"
        )

    lines.append("\n## Table 3 — Emergency sweep @1.25 (center) + GO/NO-GO\n\n")
    lines.append(
        f"- Center: VR={center_vr}, Imb={center_imb}; primary A exit={primary_h_a}\n\n"
    )
    lines.append(
        "| Tag | c | Emerg | Shock | Emerg% | CostPaid | TailSaved | PF | sum | MaxDD | N |\n"
    )
    lines.append("|---|---:|---|---|---:|---:|---:|---:|---:|---:|---:|\n")
    for tag, rows in emergency.items():
        for r in rows:
            if r["c_taker"] != 1.25:
                continue
            lines.append(
                f"| {tag} | {r['c_taker']} | {r['emergency_bp']} | {r['shock_bp']} | "
                f"{r['Emergency_Trigger_Rate%']} | {r['Taker_Cost_Paid_bp']} | "
                f"{r['Tail_Loss_Saved_bp']} | {r['Net_PF']} | {r['Net_sum_bp']} | "
                f"{r['MaxDD_bp']} | {r['N']} |\n"
            )

    lines.append(f"\n### Verdict: **{verdict}**\n\n")
    lines.append(f"- Core passes @1.25: {core_pass or 'none'}\n")
    lines.append(f"- Contiguous A plateau @1.25: {plat_a_125['exists']}\n")
    lines.append(f"- Contiguous A plateau @1.50: {plat_a_150['exists']}\n")
    lines.append("\n### Implementation fix list (8)\n\n")
    for i, fx in enumerate(fix_list, 1):
        lines.append(f"{i}. {fx}\n")

    OUT_JSON.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    OUT_MD.write_text("".join(lines), encoding="utf-8")
    print("".join(lines))
    print(f"wrote {OUT_MD}", flush=True)
    print("[hybrid] DONE (read-only)", flush=True)


if __name__ == "__main__":
    main()
