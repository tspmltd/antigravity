#!/usr/bin/env python3
"""MS1 entry 9-cell BT (D×S) — observe only · Economic_PASS=NO.

Data: local market_feeder raw.jsonl (+ optional executions for taker).
Yardstick: mk1s after virtual maker touch (BUY@bid / SELL@ask).
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

AG = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.run_dryrun_tf2b_wobi3 import (  # noqa: E402
    WOBIDirectionalEngine3,
)

REFILL_MIN = 0.10
CANCEL_MAX = 0.55
MK_HORIZONS = (0.5, 1.0, 3.0)


@dataclass
class Pending:
    side: str
    set_id: str
    dir_id: str
    t0: float
    entry: float
    mid0: float


@dataclass
class Cell:
    n: int = 0
    sum_mk05: float = 0.0
    sum_mk1: float = 0.0
    sum_mk3: float = 0.0
    wins_mk1: int = 0


def _book_apply(book: Dict[float, float], levels: List[Dict[str, Any]], side: str) -> None:
    for lv in levels or []:
        px = float(lv.get("price") or 0.0)
        sz = float(lv.get("size") or 0.0)
        if px <= 0:
            continue
        if sz <= 0:
            book.pop(px, None)
        else:
            book[px] = sz


def _top(book: Dict[float, float], side: str, n: int = 8) -> List[Dict[str, float]]:
    if not book:
        return []
    keys = sorted(book.keys(), reverse=(side == "bid"))[:n]
    return [{"price": k, "size": book[k]} for k in keys]


def _side_flow(prev: Dict[float, float], curr: Dict[float, float]) -> Tuple[float, float]:
    """Return (cancel_qty, refill_qty) coarse."""
    cancel = 0.0
    refill = 0.0
    for p, pv in prev.items():
        cv = curr.get(p, 0.0)
        if cv < pv:
            cancel += pv - cv
        elif cv > pv:
            refill += cv - pv
    for p, cv in curr.items():
        if p not in prev:
            refill += cv
    return cancel, refill


def fire_s1(ofi: float, side: str) -> bool:
    return (ofi > 0.0) if side == "BUY" else (ofi < 0.0)


def fire_s2(ofi: float, wobi: float, side: str) -> bool:
    if not fire_s1(ofi, side):
        return False
    return (wobi >= 0.20) if side == "BUY" else (wobi <= -0.20)


def fire_s3(
    ofi: float,
    wobi: float,
    side: str,
    taker_delta: float,
    cancel_rate: float,
    refill_rate: float,
) -> bool:
    if not fire_s1(ofi, side):
        return False
    if side == "BUY" and taker_delta <= 0:
        return False
    if side == "SELL" and taker_delta >= 0:
        return False
    if refill_rate < REFILL_MIN:
        return False
    if cancel_rate > CANCEL_MAX:
        return False
    return True


def allowed_sides(dir_id: str) -> List[str]:
    if dir_id == "D1":
        return ["BUY"]
    if dir_id == "D3":
        return ["SELL"]
    return ["BUY", "SELL"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--dates",
        default="2026-11-10,2026-11-11",
        help="comma dates under data/market_feeder/raw/date=",
    )
    ap.add_argument("--min-dt-ms", type=int, default=200, help="sample board every N ms")
    ap.add_argument(
        "--out",
        default=str(AG / "data/mm_research/ms1_wobi_live/entry_9cell_bt.json"),
    )
    args = ap.parse_args()
    dates = [d.strip() for d in args.dates.split(",") if d.strip()]
    raw_root = AG / "data" / "market_feeder" / "raw"

    # Preload public executions in date window (wall_ms JST midnights).
    from datetime import datetime, timezone, timedelta

    JST = timezone(timedelta(hours=9))
    t0 = int(datetime.fromisoformat(f"{dates[0]}T00:00:00+09:00").timestamp() * 1000)
    t1 = int(
        (
            datetime.fromisoformat(f"{dates[-1]}T00:00:00+09:00") + timedelta(days=1)
        ).timestamp()
        * 1000
    )
    exec_q: Deque[Tuple[int, str, float]] = deque()
    exec_path = AG / "data" / "market_feeder" / "executions.jsonl"
    if exec_path.exists():
        print(f"LOAD execs {exec_path} window=[{t0},{t1})", flush=True)
        with exec_path.open("r", encoding="utf-8", errors="replace") as ef:
            for line in ef:
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                w = int(o.get("wall_ms") or 0)
                if w < t0:
                    continue
                if w >= t1:
                    break
                for r in o.get("rows") or []:
                    side = str(r.get("side") or "").upper()
                    sz = float(r.get("size") or 0.0)
                    if side in ("BUY", "SELL") and sz > 0:
                        exec_q.append((w, side, sz))
        print(f"exec_events={len(exec_q)}", flush=True)

    engine = WOBIDirectionalEngine3(depth_k=6, lambda_decay=0.5, alpha=1.0, beta=0.5, gamma=0.3)
    bids: Dict[float, float] = {}
    asks: Dict[float, float] = {}
    prev_bids: Optional[Dict[float, float]] = None
    prev_asks: Optional[Dict[float, float]] = None
    last_sample_ms = 0
    mid_hist: Deque[Tuple[float, float]] = deque()  # (t_sec, mid)
    pending: List[Pending] = []
    cells: Dict[str, Cell] = defaultdict(Cell)
    taker_bid = 0.0
    taker_ask = 0.0
    snaps = 0
    fires = 0
    last_decay_t = 0.0

    def drain_execs(wall_ms: int) -> None:
        nonlocal taker_bid, taker_ask
        while exec_q and exec_q[0][0] <= wall_ms:
            _w, side, sz = exec_q.popleft()
            if side == "BUY":
                taker_bid += sz
            else:
                taker_ask += sz

    def decay_taker(now: float) -> None:
        nonlocal taker_bid, taker_ask, last_decay_t
        if last_decay_t > 0:
            dt = max(0.0, now - last_decay_t)
            # ~2s e-fold: keep flow local to recent seconds
            f = math.exp(-dt / 2.0)
            taker_bid *= f
            taker_ask *= f
        last_decay_t = now

    def settle(now: float) -> None:
        nonlocal pending
        keep: List[Pending] = []
        for p in pending:
            age = now - p.t0
            if age < MK_HORIZONS[-1]:
                # need mid at horizons; keep until 3s
                if age < 3.0:
                    keep.append(p)
                    continue
            # find mids
            def mid_at(dt: float) -> Optional[float]:
                target = p.t0 + dt
                best = None
                best_d = 1e9
                for t, m in mid_hist:
                    d = abs(t - target)
                    if d < best_d:
                        best_d = d
                        best = m
                if best is None or best_d > 0.35:
                    return None
                return best

            m05 = mid_at(0.5)
            m1 = mid_at(1.0)
            m3 = mid_at(3.0)
            if m1 is None:
                continue  # drop incomplete
            sign = 1.0 if p.side == "BUY" else -1.0
            mk05 = sign * (m05 - p.entry) / p.entry * 1e4 if m05 else 0.0
            mk1 = sign * (m1 - p.entry) / p.entry * 1e4
            mk3 = sign * (m3 - p.entry) / p.entry * 1e4 if m3 else 0.0
            key = f"{p.dir_id}x{p.set_id}"
            c = cells[key]
            c.n += 1
            c.sum_mk05 += mk05
            c.sum_mk1 += mk1
            c.sum_mk3 += mk3
            if mk1 > 0:
                c.wins_mk1 += 1
        pending = keep

    for date in dates:
        path = raw_root / f"date={date}" / "raw.jsonl"
        if not path.exists():
            print(f"MISS {path}", file=sys.stderr)
            continue
        print(f"READ {path}", flush=True)
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                wall_ms = int(o.get("recv_wall_ms") or 0)
                if wall_ms <= 0:
                    continue
                payload = o.get("payload")
                if not isinstance(payload, dict):
                    continue
                kind = str(o.get("kind") or "")
                pl_bids = payload.get("bids") or []
                pl_asks = payload.get("asks") or []
                if not pl_bids and not pl_asks and kind != "snapshot":
                    continue
                if kind == "snapshot":
                    bids = {}
                    asks = {}
                _book_apply(bids, pl_bids, "bid")
                _book_apply(asks, pl_asks, "ask")

                if last_sample_ms and wall_ms - last_sample_ms < args.min_dt_ms:
                    continue
                last_sample_ms = wall_ms
                now = wall_ms / 1000.0
                drain_execs(wall_ms)

                tb = _top(bids, "bid")
                ta = _top(asks, "ask")
                if not tb or not ta:
                    continue
                bb, ba = float(tb[0]["price"]), float(ta[0]["price"])
                if bb <= 0 or ba <= 0 or ba <= bb:
                    continue
                mid = 0.5 * (bb + ba)
                mid_hist.append((now, mid))
                while mid_hist and now - mid_hist[0][0] > 8.0:
                    mid_hist.popleft()

                eng = engine.update_and_evaluate(tb, ta, bb, ba, now=now) or {}
                ofi = float(eng.get("recent_ofi") or 0.0)
                wobi = float(eng.get("wobi") or 0.0)

                # cancel/refill rates from book maps
                curr_b = {float(x["price"]): float(x["size"]) for x in tb}
                curr_a = {float(x["price"]): float(x["size"]) for x in ta}
                if prev_bids is None or prev_asks is None:
                    cancel_rate = refill_rate = 0.0
                else:
                    c1, r1 = _side_flow(prev_bids, curr_b)
                    c2, r2 = _side_flow(prev_asks, curr_a)
                    denom = c1 + c2 + r1 + r2 + 1e-12
                    cancel_rate = (c1 + c2) / denom
                    refill_rate = (r1 + r2) / denom
                prev_bids, prev_asks = curr_b, curr_a

                # decay taker window each sample (~200ms)
                taker_bid *= 0.85
                taker_ask *= 0.85
                taker_delta = taker_bid - taker_ask

                snaps += 1
                settle(now)

                for dir_id in ("D1", "D2", "D3"):
                    for side in allowed_sides(dir_id):
                        for set_id, ok in (
                            ("S1", fire_s1(ofi, side)),
                            ("S2", fire_s2(ofi, wobi, side)),
                            ("S3", fire_s3(ofi, wobi, side, taker_delta, cancel_rate, refill_rate)),
                        ):
                            if not ok:
                                continue
                            # one pending per cell per side cooldown: skip if recent pending same key
                            key = f"{dir_id}x{set_id}"
                            if any(
                                p.dir_id == dir_id and p.set_id == set_id and p.side == side and now - p.t0 < 1.0
                                for p in pending
                            ):
                                continue
                            entry = bb if side == "BUY" else ba
                            pending.append(
                                Pending(
                                    side=side,
                                    set_id=set_id,
                                    dir_id=dir_id,
                                    t0=now,
                                    entry=entry,
                                    mid0=mid,
                                )
                            )
                            fires += 1

        # end of day flush time forward settle
        if mid_hist:
            settle(mid_hist[-1][0] + 4.0)

    rows = []
    for dir_id in ("D1", "D2", "D3"):
        for set_id in ("S1", "S2", "S3"):
            key = f"{dir_id}x{set_id}"
            c = cells[key]
            n = c.n
            row = {
                "cell": key,
                "dir": dir_id,
                "set": set_id,
                "n": n,
                "ev_mk05": round(c.sum_mk05 / n, 4) if n else None,
                "ev_mk1s": round(c.sum_mk1 / n, 4) if n else None,
                "ev_mk3s": round(c.sum_mk3 / n, 4) if n else None,
                "wr_mk1s": round(100.0 * c.wins_mk1 / n, 2) if n else None,
                "judge": "UNJUDGED" if n < 20 else "OK",
            }
            rows.append(row)

    ranked = sorted(
        [r for r in rows if r["judge"] == "OK" and r["ev_mk1s"] is not None],
        key=lambda r: float(r["ev_mk1s"]),
        reverse=True,
    )
    out = {
        "dates": dates,
        "min_dt_ms": args.min_dt_ms,
        "snaps": snaps,
        "fires": fires,
        "refill_min": REFILL_MIN,
        "cancel_max": CANCEL_MAX,
        "signal_inventory": "docs/ops/ms1_entry_signal_inventory.md",
        "cells": rows,
        "top3": ranked[:3],
        "economic_pass": False,
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=2))
    print(f"WROTE {out_path}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
