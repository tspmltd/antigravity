#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Feature Lake Builder (Raw TICK + Executions -> Parquet Feature Store).

Processes raw market feed and synchronized taker executions into a high-performance
columnar Parquet dataset for ML/Deep Learning research and self-improving training.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

import pandas as pd

AG = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(AG))

JST = timezone(timedelta(hours=9))


def binary_search_file_start(file_path: Path, target_wall_ms: int) -> int:
    """Find byte offset in jsonl where wall_ms is approximately target_wall_ms."""
    size = file_path.stat().st_size
    with file_path.open("rb") as f:
        low, high = 0, size
        best_pos = 0
        while high - low > 65536:
            mid = (low + high) // 2
            f.seek(mid)
            f.readline()
            pos = f.tell()
            line = f.readline().decode("utf-8", errors="replace")
            if not line:
                high = mid
                continue
            try:
                o = json.loads(line)
                w = int(o.get("wall_ms") or 0)
                if w < target_wall_ms:
                    low = pos
                    best_pos = pos
                else:
                    high = mid
            except Exception:
                low = mid
        return best_pos


def build_feature_parquet(date_str: str, out_dir: Path) -> Path:
    raw_file = AG / "data" / "market_feeder" / "raw" / f"date={date_str}" / "raw.jsonl"
    exec_file = AG / "data" / "market_feeder" / "executions.jsonl"

    if not raw_file.exists():
        raise FileNotFoundError(f"Raw tick file not found: {raw_file}")

    out_dir.mkdir(parents=True, exist_ok=True)
    out_parquet = out_dir / f"features_date={date_str}.parquet"

    print(f"[1/4] Scanning timestamp bounds for date={date_str}...", flush=True)
    first_ms, last_ms = 0, 0
    with raw_file.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if line.strip():
                try:
                    o = json.loads(line)
                    first_ms = int(o.get("recv_wall_ms") or 0)
                    if first_ms > 0:
                        break
                except Exception:
                    pass
        f.seek(0, 2)
        pos = f.tell()
        f.seek(max(0, pos - 100000))
        for line in reversed(f.readlines()):
            if line.strip():
                try:
                    o = json.loads(line)
                    last_ms = int(o.get("recv_wall_ms") or 0)
                    if last_ms > 0:
                        break
                except Exception:
                    pass

    print(f" -> Time window: {datetime.fromtimestamp(first_ms/1000, tz=JST)} to {datetime.fromtimestamp(last_ms/1000, tz=JST)}", flush=True)

    print(f"[2/4] Pre-loading taker executions in window...", flush=True)
    exec_q: Deque[Tuple[int, str, float]] = deque()
    if exec_file.exists():
        start_offset = binary_search_file_start(exec_file, first_ms - 5000)
        with exec_file.open("r", encoding="utf-8", errors="replace") as f:
            f.seek(start_offset)
            for line in f:
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                w = int(o.get("wall_ms") or 0)
                if w < first_ms - 2000:
                    continue
                if w > last_ms + 2000:
                    break
                for r in o.get("rows") or []:
                    s = str(r.get("side") or "").upper()
                    sz = float(r.get("size") or 0.0)
                    if s in ("BUY", "SELL") and sz > 0:
                        exec_q.append((w, s, sz))
    print(f" -> Loaded {len(exec_q):,} matching executions.", flush=True)

    print(f"[3/4] Streaming ticks and computing multi-horizon features...", flush=True)
    bids: Dict[float, float] = {}
    asks: Dict[float, float] = {}
    prev_bids: Optional[Dict[float, float]] = None
    prev_bb, prev_ba = 0.0, 0.0
    prev_bb_sz, prev_ba_sz = 0.0, 0.0
    last_bid_refill_t = 0.0

    recent_execs: Deque[Tuple[float, str, float]] = deque()

    records: List[Dict[str, Any]] = []
    line_count = 0

    with raw_file.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line_count += 1
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            wall_ms = int(o.get("recv_wall_ms") or 0)
            if wall_ms <= 0:
                continue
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
                    if s <= 0: bids.pop(p, None)
                    else: bids[p] = s
            for lv in pl.get("asks") or []:
                p, s = float(lv.get("price") or 0), float(lv.get("size") or 0)
                if p > 0:
                    if s <= 0: asks.pop(p, None)
                    else: asks[p] = s

            if not bids or not asks:
                continue
            bb = max(bids.keys())
            ba = min(asks.keys())
            if bb <= 0 or ba <= bb:
                continue

            now_sec = wall_ms / 1000.0

            # Drain executions
            while exec_q and exec_q[0][0] <= wall_ms:
                _w, s, sz = exec_q.popleft()
                recent_execs.append((now_sec, s, sz))
            while recent_execs and now_sec - recent_execs[0][0] > 5.0:
                recent_execs.popleft()

            # Refill tracking
            if prev_bids:
                if any(p not in prev_bids or bids[p] > prev_bids[p] for p in bids):
                    last_bid_refill_t = now_sec
            prev_bids = dict(bids)

            mid = 0.5 * (bb + ba)
            spread_bp = (ba - bb) / mid * 1e4
            bb_sz = bids[bb]
            ba_sz = asks[ba]

            micro_px = (bb * ba_sz + ba * bb_sz) / (bb_sz + ba_sz + 1e-12)
            micro_skew_bp = (micro_px - mid) / mid * 1e4
            l1_ratio = bb_sz / (bb_sz + ba_sz + 1e-12)

            # 1-Tick OFI
            tick_ofi = 0.0
            if prev_bb > 0 and prev_ba > 0:
                delta_bid_term = (bb_sz if bb >= prev_bb else 0.0) - (prev_bb_sz if bb <= prev_bb else 0.0)
                delta_ask_term = (ba_sz if ba <= prev_ba else 0.0) - (prev_ba_sz if ba >= prev_ba else 0.0)
                tick_ofi = delta_bid_term - delta_ask_term
            prev_bb, prev_ba, prev_bb_sz, prev_ba_sz = bb, ba, bb_sz, ba_sz

            # Taker aggregates
            ta_200ms = sum(sz for t, s, sz in recent_execs if now_sec - t <= 0.20 and s == "SELL")
            tb_200ms = sum(sz for t, s, sz in recent_execs if now_sec - t <= 0.20 and s == "BUY")
            td_200ms = tb_200ms - ta_200ms

            ta_1s = sum(sz for t, s, sz in recent_execs if now_sec - t <= 1.0 and s == "SELL")
            tb_1s = sum(sz for t, s, sz in recent_execs if now_sec - t <= 1.0 and s == "BUY")
            td_1s = tb_1s - ta_1s

            last_5 = [s for t, s, sz in list(recent_execs)[-5:]]
            sell_streak = sum(1 for s in reversed(last_5) if s == "SELL")
            buy_streak = sum(1 for s in reversed(last_5) if s == "BUY")

            freeze_ms = (now_sec - last_bid_refill_t) * 1000.0 if last_bid_refill_t > 0 else 999.0

            # Micro-structure interaction terms
            skew_x_l1 = micro_skew_bp * (1.0 - l1_ratio)
            flow_pressure = td_200ms * abs(micro_skew_bp)
            thin_spread = spread_bp / (bb_sz + ba_sz + 1e-6)

            records.append({
                "wall_ms": wall_ms,
                "t_sec": now_sec,
                "mid": mid,
                "bb": bb,
                "ba": ba,
                "spread_bp": round(spread_bp, 3),
                "bb_sz": round(bb_sz, 4),
                "ba_sz": round(ba_sz, 4),
                "micro_skew_bp": round(micro_skew_bp, 4),
                "l1_ratio": round(l1_ratio, 4),
                "tick_ofi": round(tick_ofi, 4),
                "freeze_ms": round(freeze_ms, 1),
                "ta_200ms": round(ta_200ms, 4),
                "tb_200ms": round(tb_200ms, 4),
                "td_200ms": round(td_200ms, 4),
                "ta_1s": round(ta_1s, 4),
                "tb_1s": round(tb_1s, 4),
                "td_1s": round(td_1s, 4),
                "sell_streak": sell_streak,
                "buy_streak": buy_streak,
                "skew_x_l1": round(skew_x_l1, 4),
                "flow_pressure": round(flow_pressure, 4),
                "thin_spread": round(thin_spread, 3),
            })

    print(f" -> Processed {len(records):,} valid feature ticks.", flush=True)

    print(f"[4/4] Generating forward target labels (2.0s future horizons)...", flush=True)
    n = len(records)
    j_start = 0
    j_end = 0

    for i in range(n):
        rec = records[i]
        t_cur = rec["t_sec"]
        p_cur = rec["mid"]

        while j_start < n and records[j_start]["t_sec"] < t_cur + 0.05:
            j_start += 1
        while j_end < n and records[j_end]["t_sec"] <= t_cur + 2.0:
            j_end += 1

        if j_start >= j_end:
            rec["max_drop_bp_2s"] = 0.0
            rec["max_rise_bp_2s"] = 0.0
            rec["target_adverse_drop_3bp"] = 0
            rec["target_profit_rise_1_5bp"] = 0
            continue

        future_mids = [records[k]["mid"] for k in range(j_start, j_end)]
        min_m = min(future_mids)
        max_m = max(future_mids)

        max_drop = (p_cur - min_m) / p_cur * 1e4
        max_rise = (max_m - p_cur) / p_cur * 1e4

        rec["max_drop_bp_2s"] = round(max_drop, 2)
        rec["max_rise_bp_2s"] = round(max_rise, 2)
        rec["target_adverse_drop_3bp"] = 1 if (max_drop >= 2.5 and max_drop > max_rise) else 0
        rec["target_profit_rise_1_5bp"] = 1 if max_rise >= 1.5 else 0

    df = pd.DataFrame(records)
    df.to_parquet(out_parquet, index=False, engine="pyarrow")
    file_size_mb = out_parquet.stat().st_size / (1024 * 1024)

    print(f" -> Successfully wrote Parquet Feature Store: {out_parquet}")
    print(f" -> Total Rows: {len(df):,} | Columns: {len(df.columns)} | File Size: {file_size_mb:.2f} MB")
    print(f" -> Target Adverse Drop (+): {df['target_adverse_drop_3bp'].sum():,} ({df['target_adverse_drop_3bp'].mean()*100:.2f}%)")
    print(f" -> Target Profit Rise (+):  {df['target_profit_rise_1_5bp'].sum():,} ({df['target_profit_rise_1_5bp'].mean()*100:.2f}%)")

    return out_parquet


def main() -> int:
    ap = argparse.ArgumentParser(description="Feature Lake Parquet Builder")
    ap.add_argument("--date", default="2026-11-11", help="Target date YYYY-MM-DD")
    ap.add_argument("--out-dir", default=str(AG / "data" / "ml_spine" / "feature_lake"), help="Output directory")
    args = ap.parse_args()

    out_p = build_feature_parquet(args.date, Path(args.out_dir))
    return 0 if out_p.exists() else 1


if __name__ == "__main__":
    raise SystemExit(main())
