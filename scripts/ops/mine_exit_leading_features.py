#!/usr/bin/env python3
"""Mine bidirectional EXIT leading features (LONG adverse=DOWN, SHORT adverse=UP).

Economic_PASS=NO · observe-only mining · no LIVE wiring.
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import sys
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

AG = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(AG))

LEAD_MS = 200.0
FPR_CAP = 0.05
MIN_RECALL = 0.15
COOLDOWN_S = 5.0
HORIZON_S = 1.0


@dataclass(slots=True)
class Tick:
    t: float
    mid: float
    # LONG-adverse scores (higher => DOWN risk)
    score_cancel_asym: float
    score_taker_sell: float
    score_neg_ofi: float
    score_neg_ema_ofi: float
    score_neg_micro: float
    score_neg_d_micro: float
    score_neg_d_bid: float
    score_bid_freeze: float
    score_d_spread: float
    score_neg_imb3: float
    score_neg_d_imb3: float
    score_t01_skew: float
    score_t02_l1_thin: float
    score_t04_neg_ofi: float
    # SHORT-adverse scores (higher => UP risk)
    score_cancel_asym_up: float
    score_taker_buy: float
    score_pos_ofi: float
    score_pos_ema_ofi: float
    score_pos_micro: float
    score_pos_d_micro: float
    score_neg_d_ask: float
    score_ask_freeze: float
    score_pos_imb3: float
    score_pos_d_imb3: float
    score_t01_skew_up: float
    score_t02_l1_thick: float
    score_t04_pos_ofi: float


@dataclass
class Event:
    t: float
    direction: str
    move_bp: float
    cls: str


def _book_apply(book: Dict[float, float], levels: List[Dict[str, Any]]) -> None:
    for lv in levels or []:
        px = float(lv.get("price") or 0.0)
        sz = float(lv.get("size") or 0.0)
        if px <= 0:
            continue
        if sz <= 0:
            book.pop(px, None)
        else:
            book[px] = sz


def _side_flow(prev: Dict[float, float], curr: Dict[float, float]) -> Tuple[float, float]:
    cancel = refill = 0.0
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


def _top_n(book: Dict[float, float], side: str, n: int = 3) -> List[Tuple[float, float]]:
    if not book:
        return []
    keys = sorted(book.keys(), reverse=(side == "bid"))[:n]
    return [(k, book[k]) for k in keys]


def _auc(pos: List[float], neg: List[float]) -> float:
    if not pos or not neg:
        return 0.5
    pairs = [(x, 1) for x in pos] + [(x, 0) for x in neg]
    pairs.sort(key=lambda z: z[0])
    n1, n0 = len(pos), len(neg)
    rank_sum = 0.0
    i = 0
    while i < len(pairs):
        j = i
        while j < len(pairs) and pairs[j][0] == pairs[i][0]:
            j += 1
        avg_rank = (i + 1 + j) / 2.0
        for k in range(i, j):
            if pairs[k][1] == 1:
                rank_sum += avg_rank
        i = j
    return float((rank_sum - n1 * (n1 + 1) / 2.0) / (n1 * n0))


def _pct(xs: List[float], q: float) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    k = (len(s) - 1) * q
    f, c = math.floor(k), math.ceil(k)
    if f == c:
        return s[int(k)]
    return s[f] * (c - k) + s[c] * (k - f)


def _best_threshold(pos: List[float], neg: List[float], fpr_cap: float = FPR_CAP) -> Dict[str, Any]:
    """Max recall with FPR<=cap. Fire when score >= thr."""
    n0, n1 = len(neg), len(pos)
    if n0 == 0 or n1 == 0:
        return {"threshold": None, "recall": 0.0, "fpr": 0.0, "n_pos": n1, "n_neg": n0}
    neg_s = sorted(neg)
    max_fp = int(fpr_cap * n0 + 1e-12)
    thr = neg_s[-1] + 1e-12 if max_fp <= 0 else neg_s[n0 - max_fp]
    for _ in range(40):
        fp = sum(1 for x in neg if x >= thr)
        if fp <= max_fp:
            break
        higher = [x for x in neg if x > thr]
        if not higher:
            thr = thr + 1e-9
            break
        thr = min(higher)
    fp = sum(1 for x in neg if x >= thr)
    tp = sum(1 for x in pos if x >= thr)
    best = {
        "threshold": thr,
        "recall": tp / n1,
        "fpr": fp / n0,
        "n_pos": n1,
        "n_neg": n0,
    }
    for c in sorted({x for x in pos if x >= thr}, reverse=True)[:300]:
        fp2 = sum(1 for x in neg if x >= c)
        if fp2 / n0 > fpr_cap + 1e-12:
            continue
        recall2 = sum(1 for x in pos if x >= c) / n1
        if recall2 > best["recall"] + 1e-15:
            best = {"threshold": c, "recall": recall2, "fpr": fp2 / n0, "n_pos": n1, "n_neg": n0}
    return best


LONG_KEYS = [
    "score_cancel_asym",
    "score_taker_sell",
    "score_neg_ofi",
    "score_neg_ema_ofi",
    "score_neg_micro",
    "score_neg_d_micro",
    "score_neg_d_bid",
    "score_bid_freeze",
    "score_d_spread",
    "score_neg_imb3",
    "score_neg_d_imb3",
    "score_t01_skew",
    "score_t02_l1_thin",
    "score_t04_neg_ofi",
]

SHORT_KEYS = [
    "score_cancel_asym_up",
    "score_taker_buy",
    "score_pos_ofi",
    "score_pos_ema_ofi",
    "score_pos_micro",
    "score_pos_d_micro",
    "score_neg_d_ask",
    "score_ask_freeze",
    "score_d_spread",
    "score_pos_imb3",
    "score_pos_d_imb3",
    "score_t01_skew_up",
    "score_t02_l1_thick",
    "score_t04_pos_ofi",
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--dates",
        default="2026-11-03,2026-11-04,2026-11-05,2026-11-06,2026-11-07,2026-11-08,2026-11-09,2026-11-10,2026-11-11",
    )
    ap.add_argument(
        "--out",
        default=str(AG / "data/mm_research/ms1_wobi_live/exit_leading_features.json"),
    )
    ap.add_argument("--min-dt-ms", type=int, default=100)
    args = ap.parse_args()
    dates = [d.strip() for d in args.dates.split(",") if d.strip()]
    raw_root = AG / "data" / "market_feeder" / "raw"

    t0 = int(datetime.fromisoformat(f"{dates[0]}T00:00:00+09:00").timestamp() * 1000)
    t1 = int(
        (datetime.fromisoformat(f"{dates[-1]}T00:00:00+09:00") + timedelta(days=1)).timestamp()
        * 1000
    )
    exec_q: Deque[Tuple[int, str, float]] = deque()
    exec_path = AG / "data" / "market_feeder" / "executions.jsonl"
    if exec_path.exists():
        print(f"LOAD execs [{t0},{t1})", flush=True)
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
                    s = str(r.get("side") or "").upper()
                    sz = float(r.get("size") or 0.0)
                    if s in ("BUY", "SELL") and sz > 0:
                        exec_q.append((w, s, sz))
        print(f"exec_events={len(exec_q)}", flush=True)

    ticks: List[Tick] = []
    events: List[Event] = []

    bids: Dict[float, float] = {}
    asks: Dict[float, float] = {}
    prev_bids: Optional[Dict[float, float]] = None
    prev_asks: Optional[Dict[float, float]] = None
    prev_bb = prev_ba = prev_bb_sz = prev_ba_sz = 0.0
    last_bid_refill_t = 0.0
    last_ask_refill_t = 0.0
    last_sample_ms = 0
    ema_ofi = 0.0

    cancel_bid_roll: Deque[Tuple[float, float]] = deque()
    cancel_ask_roll: Deque[Tuple[float, float]] = deque()
    taker_sell_roll: Deque[Tuple[float, float]] = deque()
    taker_buy_roll: Deque[Tuple[float, float]] = deque()
    depth_hist: Deque[Tuple[float, float, float, float, float, float]] = deque()

    def roll_sum(q: Deque[Tuple[float, float]], now: float, win: float) -> float:
        while q and now - q[0][0] > win:
            q.popleft()
        return sum(v for _, v in q)

    def drain_exec(wall_ms: int, now: float) -> None:
        while exec_q and exec_q[0][0] <= wall_ms:
            _w, side, sz = exec_q.popleft()
            if side == "SELL":
                taker_sell_roll.append((now, sz))
            else:
                taker_buy_roll.append((now, sz))

    print("BUILD tick stream...", flush=True)
    for date in dates:
        path = raw_root / f"date={date}" / "raw.jsonl"
        if not path.exists():
            print(f"MISS {path}", file=sys.stderr)
            continue
        print(f"READ {path}", flush=True)
        bids.clear()
        asks.clear()
        prev_bids = prev_asks = None
        prev_bb = prev_ba = prev_bb_sz = prev_ba_sz = 0.0
        last_sample_ms = 0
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
                pl = o.get("payload")
                if not isinstance(pl, dict):
                    continue
                kind = str(o.get("kind") or "")
                if kind == "snapshot":
                    bids = {}
                    asks = {}
                _book_apply(bids, pl.get("bids") or [])
                _book_apply(asks, pl.get("asks") or [])
                if not bids or not asks:
                    continue
                bb, ba = max(bids.keys()), min(asks.keys())
                if bb <= 0 or ba <= bb:
                    continue
                if last_sample_ms and wall_ms - last_sample_ms < args.min_dt_ms:
                    continue
                last_sample_ms = wall_ms
                now = wall_ms / 1000.0
                drain_exec(wall_ms, now)

                bb_sz, ba_sz = bids[bb], asks[ba]
                mid = 0.5 * (bb + ba)
                spread_bp = (ba - bb) / bb * 1e4
                micro = (bb * ba_sz + ba * bb_sz) / (bb_sz + ba_sz + 1e-12)
                micro_skew = (micro - mid) / mid * 1e4
                l1_ratio = bb_sz / (bb_sz + ba_sz + 1e-12)

                tick_ofi = 0.0
                if prev_bb > 0:
                    d_bid = (bb_sz if bb >= prev_bb else 0.0) - (
                        prev_bb_sz if bb <= prev_bb else 0.0
                    )
                    d_ask = (ba_sz if ba <= prev_ba else 0.0) - (
                        prev_ba_sz if ba >= prev_ba else 0.0
                    )
                    tick_ofi = d_bid - d_ask
                ema_ofi = 0.7 * ema_ofi + 0.3 * tick_ofi
                prev_bb, prev_ba, prev_bb_sz, prev_ba_sz = bb, ba, bb_sz, ba_sz

                c_bid = c_ask = r_bid = r_ask = 0.0
                if prev_bids is not None and prev_asks is not None:
                    c_bid, r_bid = _side_flow(prev_bids, bids)
                    c_ask, r_ask = _side_flow(prev_asks, asks)
                    if r_bid > 0:
                        last_bid_refill_t = now
                    if r_ask > 0:
                        last_ask_refill_t = now
                prev_bids, prev_asks = dict(bids), dict(asks)
                if c_bid > 0:
                    cancel_bid_roll.append((now, c_bid))
                if c_ask > 0:
                    cancel_ask_roll.append((now, c_ask))

                top_b = _top_n(bids, "bid", 3)
                top_a = _top_n(asks, "ask", 3)
                bid_depth = sum(sz for _, sz in top_b)
                ask_depth = sum(sz for _, sz in top_a)
                imb3 = bid_depth / (bid_depth + ask_depth + 1e-12)

                depth_hist.append((now, bid_depth, ask_depth, micro_skew, spread_bp, imb3))
                while depth_hist and now - depth_hist[0][0] > 0.35:
                    depth_hist.popleft()

                def at_ago(ago: float) -> Optional[Tuple[float, float, float, float, float, float]]:
                    target = now - ago
                    best = None
                    best_d = 1e9
                    for row in depth_hist:
                        d = abs(row[0] - target)
                        if d < best_d:
                            best_d = d
                            best = row
                    if best is None or best_d > 0.08:
                        return None
                    return best

                row100 = at_ago(0.10)
                row50 = at_ago(0.05)
                d_bid = d_ask = d_micro = d_spread = d_imb = 0.0
                if row100:
                    d_bid = bid_depth - row100[1]
                    d_ask = ask_depth - row100[2]
                    d_spread = spread_bp - row100[4]
                    d_imb = imb3 - row100[5]
                if row50:
                    d_micro = micro_skew - row50[3]

                cb100 = roll_sum(cancel_bid_roll, now, 0.10)
                ca100 = roll_sum(cancel_ask_roll, now, 0.10)
                ts100 = roll_sum(taker_sell_roll, now, 0.10)
                tb100 = roll_sum(taker_buy_roll, now, 0.10)
                while taker_sell_roll and now - taker_sell_roll[0][0] > 0.25:
                    taker_sell_roll.popleft()
                while taker_buy_roll and now - taker_buy_roll[0][0] > 0.25:
                    taker_buy_roll.popleft()
                while cancel_bid_roll and now - cancel_bid_roll[0][0] > 0.25:
                    cancel_bid_roll.popleft()
                while cancel_ask_roll and now - cancel_ask_roll[0][0] > 0.25:
                    cancel_ask_roll.popleft()

                bid_freeze = (now - last_bid_refill_t) * 1000.0 if last_bid_refill_t > 0 else 0.0
                ask_freeze = (now - last_ask_refill_t) * 1000.0 if last_ask_refill_t > 0 else 0.0

                ticks.append(
                    Tick(
                        t=now,
                        mid=mid,
                        score_cancel_asym=cb100 - ca100,
                        score_taker_sell=ts100,
                        score_neg_ofi=-tick_ofi,
                        score_neg_ema_ofi=-ema_ofi,
                        score_neg_micro=-micro_skew,
                        score_neg_d_micro=-d_micro,
                        score_neg_d_bid=-d_bid,
                        score_bid_freeze=bid_freeze,
                        score_d_spread=d_spread,
                        score_neg_imb3=-imb3,
                        score_neg_d_imb3=-d_imb,
                        score_t01_skew=-micro_skew,
                        score_t02_l1_thin=1.0 - l1_ratio,
                        score_t04_neg_ofi=-tick_ofi,
                        score_cancel_asym_up=ca100 - cb100,
                        score_taker_buy=tb100,
                        score_pos_ofi=tick_ofi,
                        score_pos_ema_ofi=ema_ofi,
                        score_pos_micro=micro_skew,
                        score_pos_d_micro=d_micro,
                        score_neg_d_ask=-d_ask,
                        score_ask_freeze=ask_freeze,
                        score_pos_imb3=imb3,
                        score_pos_d_imb3=d_imb,
                        score_t01_skew_up=micro_skew,
                        score_t02_l1_thick=l1_ratio,
                        score_t04_pos_ofi=tick_ofi,
                    )
                )

    print(f"ticks={len(ticks)}", flush=True)
    if len(ticks) < 1000:
        print("too few ticks", file=sys.stderr)
        return 1

    print("EXTRACT events...", flush=True)
    times = [tk.t for tk in ticks]
    cool_d = cool_u = 0.0
    j = 0
    for i, tk in enumerate(ticks):
        while j < len(ticks) and ticks[j].t <= tk.t + HORIZON_S:
            j += 1
        if j <= i + 1:
            continue
        mn = mx = ticks[i + 1].mid
        for k in range(i + 2, j):
            m = ticks[k].mid
            if m < mn:
                mn = m
            if m > mx:
                mx = m
        drop = (tk.mid - mn) / tk.mid * 1e4
        rise = (mx - tk.mid) / tk.mid * 1e4
        if drop >= 3.0 and tk.t > cool_d:
            events.append(Event(tk.t, "DOWN", drop, "5bp" if drop >= 5.0 else "3bp"))
            cool_d = tk.t + COOLDOWN_S
        if rise >= 3.0 and tk.t > cool_u:
            events.append(Event(tk.t, "UP", rise, "5bp" if rise >= 5.0 else "3bp"))
            cool_u = tk.t + COOLDOWN_S

    n_down = sum(1 for e in events if e.direction == "DOWN")
    n_up = sum(1 for e in events if e.direction == "UP")
    print(f"events={len(events)} DOWN={n_down} UP={n_up}", flush=True)
    event_ts = [e.t for e in events]

    def near_event(t: float) -> bool:
        i = bisect.bisect_left(event_ts, t)
        for jj in (i - 1, i, i + 1):
            if 0 <= jj < len(event_ts) and abs(event_ts[jj] - t) < 6.0:
                return True
        return False

    step = max(1, len(ticks) // 12000)
    baseline_idx = [i for i in range(0, len(ticks), step) if not near_event(ticks[i].t)]
    print(f"baseline_n={len(baseline_idx)}", flush=True)

    def tick_at_lead(t_event: float) -> Optional[Tick]:
        t_pre = t_event - LEAD_MS / 1000.0
        i = bisect.bisect_left(times, t_pre)
        if i >= len(ticks):
            i = len(ticks) - 1
        if i < 0:
            return None
        cands = [ticks[i]]
        if i > 0:
            cands.append(ticks[i - 1])
        return min(cands, key=lambda z: abs(z.t - t_pre))

    def gather(direction: str, score_attr: str) -> Tuple[List[float], List[float]]:
        pos: List[float] = []
        for e in events:
            if e.direction != direction:
                continue
            tk = tick_at_lead(e.t)
            if tk is None:
                continue
            pos.append(float(getattr(tk, score_attr)))
        neg = [float(getattr(ticks[i], score_attr)) for i in baseline_idx]
        return pos, neg

    def help_after(direction: str, score_attr: str, thr: float) -> Optional[float]:
        helps: List[float] = []
        for e in events:
            if e.direction != direction:
                continue
            tk = tick_at_lead(e.t)
            if tk is None or float(getattr(tk, score_attr)) < thr:
                continue
            ie = bisect.bisect_left(times, e.t)
            jj = bisect.bisect_left(times, e.t + 1.0)
            if ie >= len(ticks) or jj >= len(ticks):
                continue
            m0, m1 = ticks[ie].mid, ticks[jj].mid
            if m0 <= 0:
                continue
            mk = (m1 - m0) / m0 * 1e4
            helps.append((-mk) if direction == "DOWN" else mk)
        if len(helps) < 5:
            return None
        return sum(helps) / len(helps)

    def score_side(direction: str, keys: List[str], side_name: str) -> Dict[str, Any]:
        rows = []
        for k in keys:
            pos, neg = gather(direction, k)
            auc = _auc(pos, neg)
            best = _best_threshold(pos, neg, FPR_CAP)
            thr = best["threshold"]
            help1 = help_after(direction, k, float(thr)) if thr is not None else None
            rec = float(best["recall"])
            fpr = float(best["fpr"])
            passed = rec >= MIN_RECALL and fpr <= FPR_CAP + 1e-6
            rows.append(
                {
                    "feature": k,
                    "auc": round(auc, 4),
                    "threshold": None if thr is None else round(float(thr), 6),
                    "recall_at_fpr5": round(rec, 4),
                    "fpr": round(fpr, 4),
                    "n_pos": best["n_pos"],
                    "n_neg": best["n_neg"],
                    "exit_help_1s": None if help1 is None else round(help1, 4),
                    "pass": bool(passed),
                }
            )
        rows.sort(key=lambda r: (r["pass"], r["recall_at_fpr5"], r["auc"]), reverse=True)

        pool = [
            r
            for r in rows
            if r["threshold"] is not None
            and r["fpr"] <= FPR_CAP + 1e-6
            and abs(float(r["threshold"])) > 1e-12
        ]
        pool.sort(key=lambda r: (r["pass"], r["recall_at_fpr5"], r["auc"]), reverse=True)
        if len(pool) < 2:
            pool = [r for r in rows if r["fpr"] <= FPR_CAP + 1e-6 and r["threshold"] is not None][
                :3
            ]

        composite = None
        if len(pool) >= 2:
            f1, f2 = pool[0], pool[1]

            def fire(tk: Tick) -> bool:
                return float(getattr(tk, f1["feature"])) >= float(f1["threshold"]) and float(
                    getattr(tk, f2["feature"])
                ) >= float(f2["threshold"])

            tp = fp = n_pos = n_neg = 0
            helps: List[float] = []
            for e in events:
                if e.direction != direction:
                    continue
                n_pos += 1
                tk = tick_at_lead(e.t)
                if tk is None:
                    continue
                if fire(tk):
                    tp += 1
                    ie = bisect.bisect_left(times, e.t)
                    jj = bisect.bisect_left(times, e.t + 1.0)
                    if ie < len(ticks) and jj < len(ticks) and ticks[ie].mid > 0:
                        mk = (ticks[jj].mid - ticks[ie].mid) / ticks[ie].mid * 1e4
                        helps.append((-mk) if direction == "DOWN" else mk)
            for i in baseline_idx:
                n_neg += 1
                if fire(ticks[i]):
                    fp += 1
            composite = {
                "name": f"EXIT_LEAD_{side_name}_AND2",
                "features": [f1["feature"], f2["feature"]],
                "thresholds": [f1["threshold"], f2["threshold"]],
                "recall": round(tp / n_pos, 4) if n_pos else 0.0,
                "fpr": round(fp / n_neg, 4) if n_neg else 0.0,
                "n_pos": n_pos,
                "exit_help_1s": round(sum(helps) / len(helps), 4) if len(helps) >= 5 else None,
                "pass": (tp / n_pos >= MIN_RECALL if n_pos else False)
                and (fp / n_neg <= FPR_CAP if n_neg else False),
            }

        vote = None
        if len(pool) >= 3:
            trio = pool[:3]

            def fire3(tk: Tick) -> bool:
                hits = sum(
                    1
                    for r in trio
                    if float(getattr(tk, r["feature"])) >= float(r["threshold"])
                )
                return hits >= 2

            tp = fp = n_pos = n_neg = 0
            helps = []
            for e in events:
                if e.direction != direction:
                    continue
                n_pos += 1
                tk = tick_at_lead(e.t)
                if tk is None:
                    continue
                if fire3(tk):
                    tp += 1
                    ie = bisect.bisect_left(times, e.t)
                    jj = bisect.bisect_left(times, e.t + 1.0)
                    if ie < len(ticks) and jj < len(ticks) and ticks[ie].mid > 0:
                        mk = (ticks[jj].mid - ticks[ie].mid) / ticks[ie].mid * 1e4
                        helps.append((-mk) if direction == "DOWN" else mk)
            for i in baseline_idx:
                n_neg += 1
                if fire3(ticks[i]):
                    fp += 1
            vote = {
                "name": f"EXIT_LEAD_{side_name}_V2O3",
                "features": [r["feature"] for r in trio],
                "thresholds": [r["threshold"] for r in trio],
                "recall": round(tp / n_pos, 4) if n_pos else 0.0,
                "fpr": round(fp / n_neg, 4) if n_neg else 0.0,
                "exit_help_1s": round(sum(helps) / len(helps), 4) if len(helps) >= 5 else None,
                "pass": (tp / n_pos >= MIN_RECALL if n_pos else False)
                and (fp / n_neg <= FPR_CAP if n_neg else False),
            }

        winners = [r for r in rows if r["pass"]]
        verdict = "NONE"
        note = "no feature passed Recall@FPR5%>=15%"
        if composite and composite.get("pass"):
            verdict = "AND2"
            note = (
                f"{composite['name']} recall={composite['recall']} "
                f"fpr={composite['fpr']} help={composite['exit_help_1s']}"
            )
        elif vote and vote.get("pass"):
            verdict = "V2O3"
            note = f"{vote['name']} recall={vote['recall']} fpr={vote['fpr']}"
        elif winners:
            w = winners[0]
            verdict = "SINGLE"
            note = (
                f"{w['feature']} recall={w['recall_at_fpr5']} "
                f"auc={w['auc']} help={w['exit_help_1s']}"
            )
        return {
            "direction": direction,
            "n_events": sum(1 for e in events if e.direction == direction),
            "features": rows,
            "composite_and2": composite,
            "composite_v2o3": vote,
            "verdict": verdict,
            "verdict_note": note,
        }

    print("SCORE LONG (DOWN)...", flush=True)
    long_rep = score_side("DOWN", LONG_KEYS, "LONG")
    print("SCORE SHORT (UP)...", flush=True)
    short_rep = score_side("UP", SHORT_KEYS, "SHORT")

    out = {
        "dates": dates,
        "min_dt_ms": args.min_dt_ms,
        "lead_ms": LEAD_MS,
        "horizon_s": HORIZON_S,
        "fpr_cap": FPR_CAP,
        "min_recall": MIN_RECALL,
        "ticks": len(ticks),
        "baseline_n": len(baseline_idx),
        "economic_pass": False,
        "long_adverse": long_rep,
        "short_adverse": short_rep,
    }
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    Path(args.out).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        json.dumps(
            {
                "long": {
                    "verdict": long_rep["verdict"],
                    "note": long_rep["verdict_note"],
                    "top3": long_rep["features"][:3],
                    "and2": long_rep["composite_and2"],
                    "v2o3": long_rep["composite_v2o3"],
                },
                "short": {
                    "verdict": short_rep["verdict"],
                    "note": short_rep["verdict_note"],
                    "top3": short_rep["features"][:3],
                    "and2": short_rep["composite_and2"],
                    "v2o3": short_rep["composite_v2o3"],
                },
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    print(f"WROTE {args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
