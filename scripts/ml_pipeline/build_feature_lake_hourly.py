#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Hourly Feature Lake builder → data/feature_lake/date=YYYY-MM-DD/hour=HH.parquet

Adds primary features: cancel_velocity*, book_replenish_ratio, queue_depletion_rate*,
cancel_spike_no_taker. Rolling window default = last 72 hours of partitions.

Governance lock hard-coded. Run under: nice -n 19 ionice -c 3
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

import pandas as pd

AG = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(AG))

from scripts.ml_pipeline.feature_primary import (  # noqa: E402
    compute_book_replenish_ratio,
    compute_cancel_velocity_features,
    compute_l2_structure_features,
    compute_queue_depletion_rate,
    infer_cancel_and_refill,
    safe_div,
)

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

JST = timezone(timedelta(hours=9))
RAW_ROOT = AG / "data" / "market_feeder" / "raw"
EXEC_FILE = AG / "data" / "market_feeder" / "executions.jsonl"
OUT_ROOT = AG / "data" / "feature_lake"
SAMPLE_EVERY_N = 25  # tick subsample for 2vCPU


def _parse_hour_bounds(hour_jst: datetime) -> Tuple[int, int, str, str]:
    """Return (start_ms, end_ms, date_str, hour_str) for [H, H+1) JST."""
    start = hour_jst.replace(minute=0, second=0, microsecond=0)
    end = start + timedelta(hours=1)
    return (
        int(start.timestamp() * 1000),
        int(end.timestamp() * 1000),
        start.strftime("%Y-%m-%d"),
        start.strftime("%H"),
    )


def _binary_seek_wall(file_path: Path, target_ms: int) -> int:
    """Approximate byte offset where wall_ms >= target_ms."""
    size = file_path.stat().st_size
    if size <= 0:
        return 0
    with file_path.open("rb") as f:
        low, high = 0, size
        best = 0
        while high - low > 65536:
            mid = (low + high) // 2
            f.seek(mid)
            f.readline()
            pos = f.tell()
            line = f.readline()
            if not line:
                high = mid
                continue
            try:
                o = json.loads(line.decode("utf-8", errors="replace"))
                w = int(o.get("recv_wall_ms") or o.get("wall_ms") or 0)
            except Exception:
                low = pos
                continue
            if w < target_ms:
                low = pos
                best = pos
            else:
                high = mid
        return best


def _load_execs_window(start_ms: int, end_ms: int) -> Deque[Tuple[int, str, float]]:
    q: Deque[Tuple[int, str, float]] = deque()
    if not EXEC_FILE.exists():
        return q
    start_off = _binary_seek_wall(EXEC_FILE, start_ms - 5000)
    with EXEC_FILE.open("r", encoding="utf-8", errors="replace") as f:
        f.seek(start_off)
        for line in f:
            try:
                o = json.loads(line)
            except Exception:
                continue
            w = int(o.get("wall_ms") or 0)
            if w < start_ms - 2000:
                continue
            if w > end_ms + 2000:
                break
            for r in o.get("rows") or []:
                s = str(r.get("side") or "").upper()
                sz = float(r.get("size") or 0.0)
                if s in ("BUY", "SELL") and sz > 0:
                    q.append((w, s, sz))
    return q


def build_hour_parquet(hour_jst: datetime, out_root: Path = OUT_ROOT) -> Optional[Path]:
    """Build one hour partition from raw board stream."""
    assert LIVE == "OFF" and WIRE == "NO" and AUTO_APPLY_LIVE is False
    start_ms, end_ms, date_str, hour_str = _parse_hour_bounds(hour_jst)

    # Prefer most recent raw partition that covers wall_ms (UTC-dated folders).
    candidates: List[Path] = []
    if RAW_ROOT.exists():
        for d in sorted(RAW_ROOT.glob("date=*"), reverse=True)[:3]:
            p = d / "raw.jsonl"
            if p.exists():
                candidates.append(p)
    if not candidates:
        print(f"[feature_lake] NO_RAW hour={date_str}T{hour_str}", flush=True)
        return None

    exec_q = _load_execs_window(start_ms, end_ms)
    bids: Dict[float, float] = {}
    asks: Dict[float, float] = {}
    prev_bids: Dict[float, float] = {}
    prev_asks: Dict[float, float] = {}
    tip_bid_sz_prev = 0.0
    tip_ask_sz_prev = 0.0
    micro_dev_prev = 0.0
    prev_t = 0.0

    cancel_events: Deque[Tuple[float, float]] = deque()
    taker_events: Deque[Tuple[float, float]] = deque()
    refill_events: Deque[Tuple[float, float]] = deque()
    trade_events: Deque[Tuple[float, float]] = deque()

    records: List[Dict[str, Any]] = []
    line_i = 0
    kept = 0
    done = False

    for raw_file in candidates:
        if done:
            break
        seek = _binary_seek_wall(raw_file, start_ms - 1000)
        with raw_file.open("r", encoding="utf-8", errors="replace") as f:
            f.seek(seek)
            for line in f:
                line_i += 1
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                wall_ms = int(o.get("recv_wall_ms") or o.get("wall_ms") or 0)
                if wall_ms <= 0:
                    continue
                if wall_ms < start_ms:
                    continue
                if wall_ms >= end_ms:
                    done = True
                    break
                pl = o.get("payload")
                if not isinstance(pl, dict):
                    continue
                kind = str(o.get("kind") or "")
                if kind == "snapshot":
                    bids = {}
                    asks = {}
                for lv in pl.get("bids") or []:
                    p, s = float(lv.get("price") or 0), float(lv.get("size") or 0)
                    if p > 0:
                        if s <= 0:
                            bids.pop(p, None)
                        else:
                            bids[p] = s
                for lv in pl.get("asks") or []:
                    p, s = float(lv.get("price") or 0), float(lv.get("size") or 0)
                    if p > 0:
                        if s <= 0:
                            asks.pop(p, None)
                        else:
                            asks[p] = s
                if not bids or not asks:
                    continue
                bb = max(bids)
                ba = min(asks)
                if bb <= 0 or ba <= bb:
                    continue

                now_sec = wall_ms / 1000.0
                # Drain executions up to now
                exec_buy = 0.0
                exec_sell = 0.0
                while exec_q and exec_q[0][0] <= wall_ms:
                    _w, side, sz = exec_q.popleft()
                    taker_events.append((now_sec, sz))
                    trade_events.append((now_sec, sz))
                    if side == "BUY":
                        exec_buy += sz
                    else:
                        exec_sell += sz

                # Infer cancel/refill vs previous book (near tip bands)
                tip_b = {p: s for p, s in bids.items() if p >= bb * (1 - 5 / 1e4)}
                tip_a = {p: s for p, s in asks.items() if p <= ba * (1 + 5 / 1e4)}
                prev_tip_b = {p: s for p, s in prev_bids.items() if prev_bids and p >= (max(prev_bids) if prev_bids else 0) * (1 - 5 / 1e4)} if prev_bids else {}
                prev_tip_a = {p: s for p, s in prev_asks.items() if prev_asks and p <= (min(prev_asks) if prev_asks else 0) * (1 + 5 / 1e4)} if prev_asks else {}

                c_bid, r_bid, t_bid = infer_cancel_and_refill(prev_tip_b, tip_b, exec_sell)
                c_ask, r_ask, t_ask = infer_cancel_and_refill(prev_tip_a, tip_a, exec_buy)
                cancel_qty = c_bid + c_ask
                refill_qty = r_bid + r_ask
                traded_qty = t_bid + t_ask
                if cancel_qty > 0:
                    cancel_events.append((now_sec, cancel_qty))
                if refill_qty > 0:
                    refill_events.append((now_sec, refill_qty))

                while cancel_events and now_sec - cancel_events[0][0] > 12.0:
                    cancel_events.popleft()
                while taker_events and now_sec - taker_events[0][0] > 12.0:
                    taker_events.popleft()
                while refill_events and now_sec - refill_events[0][0] > 12.0:
                    refill_events.popleft()
                while trade_events and now_sec - trade_events[0][0] > 12.0:
                    trade_events.popleft()

                mid = 0.5 * (bb + ba)
                bb_sz = float(bids[bb])
                ba_sz = float(asks[ba])
                micro_px = (bb * ba_sz + ba * bb_sz) / (bb_sz + ba_sz + 1e-12)
                micro_dev = (micro_px - mid) / mid * 1e4
                dt = max(now_sec - prev_t, 1e-3) if prev_t > 0 else 1.0

                cv = compute_cancel_velocity_features(list(cancel_events), list(taker_events), now_sec)
                br = compute_book_replenish_ratio(
                    refill_qty=sum(sz for t, sz in refill_events if now_sec - t <= 1.0),
                    traded_qty=sum(sz for t, sz in trade_events if now_sec - t <= 1.0),
                    cancel_qty=sum(sz for t, sz in cancel_events if now_sec - t <= 1.0),
                )
                qd = compute_queue_depletion_rate(
                    tip_bid_prev=tip_bid_sz_prev,
                    tip_bid_curr=bb_sz,
                    tip_ask_prev=tip_ask_sz_prev,
                    tip_ask_curr=ba_sz,
                    dt_s=dt,
                    micro_dev_prev=micro_dev_prev,
                    micro_dev_curr=micro_dev,
                )
                l2 = compute_l2_structure_features(bids, asks, tick_jpy=1.0, band_ticks=40)

                prev_bids = dict(bids)
                prev_asks = dict(asks)
                tip_bid_sz_prev = bb_sz
                tip_ask_sz_prev = ba_sz
                micro_dev_prev = micro_dev
                prev_t = now_sec

                if line_i % SAMPLE_EVERY_N != 0:
                    continue

                rec = {
                    "wall_ms": wall_ms,
                    "t_sec": now_sec,
                    "timestamp": wall_ms,
                    "mid": mid,
                    "bb": bb,
                    "ba": ba,
                    "spread_bp": round((ba - bb) / mid * 1e4, 4),
                    "bb_sz": round(bb_sz, 6),
                    "ba_sz": round(ba_sz, 6),
                    "micro_dev": round(micro_dev, 4),
                    "l1_ratio": round(safe_div(bb_sz, bb_sz + ba_sz, 0.5), 4),
                    **{k: round(float(v), 6) for k, v in cv.items()},
                    **{k: round(float(v), 6) for k, v in br.items()},
                    **{k: round(float(v), 6) for k, v in qd.items()},
                    **{k: float(v) for k, v in l2.items()},
                }
                records.append(rec)
                kept += 1

    out_dir = out_root / f"date={date_str}"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"hour={hour_str}.parquet"
    if not records:
        print(
            f"[feature_lake] EMPTY hour={date_str}T{hour_str} rows=0 path={out_path}",
            flush=True,
        )
        # still write empty schema for idempotency
        df = pd.DataFrame(
            columns=[
                "wall_ms",
                "t_sec",
                "timestamp",
                "mid",
                "bb",
                "ba",
                "spread_bp",
                "bb_sz",
                "ba_sz",
                "micro_dev",
                "l1_ratio",
                "cancel_velocity_qty_1s",
                "cancel_velocity_cnt_1s",
                "cancel_velocity_qty_3s",
                "cancel_velocity_cnt_3s",
                "cancel_velocity_qty_10s",
                "cancel_velocity_cnt_10s",
                "cancel_spike_no_taker",
                "book_replenish_ratio",
                "book_regen_vs_evaporate",
                "liquidity_evaporate_tail",
                "queue_depletion_rate_bid",
                "queue_depletion_rate_ask",
                "micro_dev_delta_rate",
                "l2_wall_bid_sz",
                "l2_wall_ask_sz",
                "l2_wall_bid_ticks_off",
                "l2_wall_ask_ticks_off",
                "l2_vacuum_bid",
                "l2_vacuum_ask",
                "l2_depth_slope_bid",
                "l2_depth_slope_ask",
                "l2_queue_ahead_bid",
                "l2_queue_ahead_ask",
                "l2_front_of_wall_bid_px",
                "l2_front_of_wall_ask_px",
            ]
        )
        df.to_parquet(out_path, index=False)
        return out_path

    df = pd.DataFrame(records)
    # Forward 2s labels for ReservationSkew / hazard (not used as X features)
    n = len(df)
    mids = df["mid"].tolist()
    ts = df["t_sec"].tolist()
    max_drop = []
    max_rise = []
    j = 0
    for i in range(n):
        t0 = ts[i]
        while j < n and ts[j] < t0 + 0.05:
            j += 1
        k = j
        while k < n and ts[k] <= t0 + 2.0:
            k += 1
        if j >= k:
            max_drop.append(0.0)
            max_rise.append(0.0)
            continue
        window = mids[j:k]
        p0 = mids[i]
        mn = min(window)
        mx = max(window)
        max_drop.append(round((p0 - mn) / p0 * 1e4, 4))
        max_rise.append(round((mx - p0) / p0 * 1e4, 4))
    df["fwd_max_drop_bp_2s"] = max_drop
    df["fwd_max_rise_bp_2s"] = max_rise
    df["label_hardstop_proxy"] = (
        (df["fwd_max_drop_bp_2s"] >= 3.5) & (df["fwd_max_drop_bp_2s"] > df["fwd_max_rise_bp_2s"])
    ).astype(int)
    df["label_mu_1s_bp"] = df["fwd_max_rise_bp_2s"] - df["fwd_max_drop_bp_2s"]
    df["label_m_adv_bp"] = df["fwd_max_drop_bp_2s"]
    df["label_offset_adjust_bp"] = (
        0.25 * df["label_mu_1s_bp"] - 0.35 * df["label_m_adv_bp"]
    ).clip(-2.0, 2.0)

    tmp = out_path.with_suffix(".parquet.tmp")
    df.to_parquet(tmp, index=False)
    os.replace(tmp, out_path)
    print(
        f"[feature_lake] OK hour={date_str}T{hour_str} rows={len(df)} "
        f"bytes={out_path.stat().st_size} path={out_path}",
        flush=True,
    )
    return out_path


def prune_older_than(out_root: Path, hours: int = 72) -> int:
    """Delete feature_lake partitions older than rolling window."""
    cutoff = datetime.now(JST) - timedelta(hours=hours)
    removed = 0
    if not out_root.exists():
        return 0
    for date_dir in sorted(out_root.glob("date=*")):
        for hour_file in sorted(date_dir.glob("hour=*.parquet")):
            try:
                d = date_dir.name.split("=", 1)[1]
                h = hour_file.stem.split("=", 1)[1]
                ts = datetime.strptime(f"{d} {h}", "%Y-%m-%d %H").replace(tzinfo=JST)
            except Exception:
                continue
            if ts < cutoff:
                hour_file.unlink(missing_ok=True)
                removed += 1
        if date_dir.exists() and not any(date_dir.iterdir()):
            date_dir.rmdir()
    return removed


def build_recent_hours(n_hours: int = 1, out_root: Path = OUT_ROOT) -> List[Path]:
    now = datetime.now(JST)
    paths: List[Path] = []
    for i in range(1, n_hours + 1):
        hour = now - timedelta(hours=i)
        p = build_hour_parquet(hour, out_root=out_root)
        if p is not None:
            paths.append(p)
    pruned = prune_older_than(out_root, hours=72)
    print(f"[feature_lake] pruned={pruned} keep_window_h=72", flush=True)
    return paths


def main() -> int:
    ap = argparse.ArgumentParser(description="Hourly Feature Lake builder")
    ap.add_argument("--hours", type=int, default=1, help="How many past hours to rebuild")
    ap.add_argument("--hour-jst", type=str, default="", help="Specific hour YYYY-MM-DDTHH")
    ap.add_argument("--out-dir", type=str, default=str(OUT_ROOT))
    args = ap.parse_args()
    print(
        f"[GOVERNANCE] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )
    out_root = Path(args.out_dir)
    if args.hour_jst:
        hour = datetime.strptime(args.hour_jst, "%Y-%m-%dT%H").replace(tzinfo=JST)
        p = build_hour_parquet(hour, out_root=out_root)
        prune_older_than(out_root, 72)
        return 0 if p is not None else 1
    paths = build_recent_hours(n_hours=max(1, args.hours), out_root=out_root)
    return 0 if paths else 1


if __name__ == "__main__":
    raise SystemExit(main())
