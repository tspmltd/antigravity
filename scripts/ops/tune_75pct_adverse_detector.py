#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Tune and discover TICK leading indicators achieving >= 75% Precision for Adverse Movements.

Objective:
  Target: Sudden Adverse Move (Drop >= 3.0 bp within 2.0s)
  Metric: Precision = True Positives / (True Positives + False Positives) >= 75%
  Lead Time: Triggered 100ms - 400ms BEFORE the price drop completes.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

AG = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(AG))

JST = timezone(timedelta(hours=9))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default="2026-11-11")
    ap.add_argument("--out", default=str(AG / "data/mm_research/ms1_wobi_live/tuned_75pct_adverse_signal.json"))
    args = ap.parse_args()

    raw_file = AG / "data" / "market_feeder" / "raw" / f"date={args.date}" / "raw.jsonl"
    exec_file = AG / "data" / "market_feeder" / "executions.jsonl"

    print(f"LOADING raw ticks from {raw_file}...", flush=True)

    # 1. Preload executions
    t0 = int(datetime.fromisoformat(f"{args.date}T00:00:00+09:00").timestamp() * 1000)
    t1 = t0 + 86400 * 1000
    exec_q: Deque[Tuple[int, str, float]] = deque()
    if exec_file.exists():
        with exec_file.open("r", encoding="utf-8", errors="replace") as ef:
            for line in ef:
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                w = int(o.get("wall_ms") or 0)
                if w < t0: continue
                if w >= t1: break
                for r in o.get("rows") or []:
                    s = str(r.get("side") or "").upper()
                    sz = float(r.get("size") or 0.0)
                    if s in ("BUY", "SELL") and sz > 0:
                        exec_q.append((w, s, sz))

    bids: Dict[float, float] = {}
    asks: Dict[float, float] = {}
    prev_bb, prev_ba = 0.0, 0.0

    samples: List[Dict[str, Any]] = []
    recent_execs: Deque[Tuple[float, str, float]] = deque()
    last_bid_refill_t = 0.0
    prev_bids = None

    sample_step = 2
    line_idx = 0

    with raw_file.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line_idx += 1
            if line_idx % sample_step != 0:
                continue
            line = line.strip()
            if not line: continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            wall_ms = int(o.get("recv_wall_ms") or 0)
            if wall_ms <= 0: continue
            pl = o.get("payload")
            if not isinstance(pl, dict): continue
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

            if not bids or not asks: continue
            bb = max(bids.keys())
            ba = min(asks.keys())
            if bb <= 0 or ba <= bb: continue

            now_sec = wall_ms / 1000.0

            # Drain execs up to now
            while exec_q and exec_q[0][0] <= wall_ms:
                _w, s, sz = exec_q.popleft()
                recent_execs.append((now_sec, s, sz))
            while recent_execs and now_sec - recent_execs[0][0] > 4.0:
                recent_execs.popleft()

            # Refill tracking
            if prev_bids:
                if any(p not in prev_bids or bids[p] > prev_bids[p] for p in bids):
                    last_bid_refill_t = now_sec
            prev_bids = dict(bids)

            mid = 0.5 * (bb + ba)
            bb_sz = bids[bb]
            ba_sz = asks[ba]
            micro_px = (bb * ba_sz + ba * bb_sz) / (bb_sz + ba_sz + 1e-12)
            micro_skew_bp = (micro_px - mid) / mid * 1e4
            l1_ratio = bb_sz / (bb_sz + ba_sz + 1e-12)

            # Taker aggregates
            tb_200ms = sum(sz for t, s, sz in recent_execs if now_sec - t <= 0.20 and s == "BUY")
            ta_200ms = sum(sz for t, s, sz in recent_execs if now_sec - t <= 0.20 and s == "SELL")
            td_200ms = tb_200ms - ta_200ms

            tb_1s = sum(sz for t, s, sz in recent_execs if now_sec - t <= 1.0 and s == "BUY")
            ta_1s = sum(sz for t, s, sz in recent_execs if now_sec - t <= 1.0 and s == "SELL")

            # Consecutive sells in last 5 execs
            last_5 = [s for t, s, sz in list(recent_execs)[-5:]]
            sell_streak = sum(1 for s in reversed(last_5) if s == "SELL")

            # Refill freeze duration ms
            freeze_ms = (now_sec - last_bid_refill_t) * 1000.0 if last_bid_refill_t > 0 else 999.0

            samples.append({
                "t": now_sec,
                "mid": mid,
                "bb": bb,
                "ba": ba,
                "micro_skew": micro_skew_bp,
                "l1_ratio": l1_ratio,
                "ta_200ms": ta_200ms,
                "td_200ms": td_200ms,
                "ta_1s": ta_1s,
                "sell_streak": sell_streak,
                "freeze_ms": freeze_ms,
            })

    print(f"Collected {len(samples)} samples. Labeling future drops >= 3.0bp within 2.0s...", flush=True)

    # 2. Label future adverse drops
    n_s = len(samples)
    j = 0
    ground_truth_adverse = [False] * n_s

    for i in range(n_s):
        t_cur = samples[i]["t"]
        mid_cur = samples[i]["mid"]
        while j < n_s and samples[j]["t"] <= t_cur + 2.0:
            j += 1
        if j <= i + 1: continue

        min_future_mid = min(samples[k]["mid"] for k in range(i + 1, min(j, n_s)))
        drop_bp = (mid_cur - min_future_mid) / mid_cur * 1e4
        if drop_bp >= 3.0:
            ground_truth_adverse[i] = True

    total_adverse_points = sum(1 for x in ground_truth_adverse if x)
    print(f"Total Adverse Points (Drop >= 3bp in 2s): {total_adverse_points} / {n_s} ({100*total_adverse_points/n_s:.2f}%)", flush=True)

    # 3. Grid Search for Candidate Rules targeting Precision >= 75%
    candidate_rules = [
        # (Rule Name, Filter Lambda)
        (
            "Rule 1: Strict Micro-Skew + Taker Burst",
            lambda s: s["micro_skew"] <= -0.55 and s["ta_200ms"] >= 0.015,
        ),
        (
            "Rule 2: L1 Extreme Depletion + Sell Streak >= 3",
            lambda s: s["l1_ratio"] <= 0.10 and s["sell_streak"] >= 3,
        ),
        (
            "Rule 3: Triple Confluence (Micro-Skew <= -0.45 ∧ L1 <= 0.15 ∧ Taker Sell >= 0.01)",
            lambda s: s["micro_skew"] <= -0.45 and s["l1_ratio"] <= 0.15 and s["ta_200ms"] >= 0.01,
        ),
        (
            "Rule 4: Refill Freeze (>=350ms) + Taker Burst (ta_200ms >= 0.02) + Skew <= -0.40",
            lambda s: s["freeze_ms"] >= 350.0 and s["ta_200ms"] >= 0.02 and s["micro_skew"] <= -0.40,
        ),
        (
            "Rule 5: Quad Lock (L1 <= 0.12 ∧ Micro-Skew <= -0.50 ∧ Taker Sell >= 0.015 ∧ Sell Streak >= 2)",
            lambda s: s["l1_ratio"] <= 0.12 and s["micro_skew"] <= -0.50 and s["ta_200ms"] >= 0.015 and s["sell_streak"] >= 2,
        ),
        (
            "Rule 6: High-Velocity CVD Collapse (td_200ms <= -0.02 ∧ ta_1s >= 0.05 ∧ Micro-Skew <= -0.40)",
            lambda s: s["td_200ms"] <= -0.02 and s["ta_1s"] >= 0.05 and s["micro_skew"] <= -0.40,
        ),
    ]

    results = []
    print("\nEVALUATING CANDIDATE RULES (Target: Precision >= 75%):", flush=True)

    for name, rule_fn in candidate_rules:
        tp = 0
        fp = 0
        fn = 0
        fired_indices = []

        # Enforce 2.0s cooldown between trigger alerts
        cooldown_until = 0.0
        for i in range(n_s):
            s = samples[i]
            if s["t"] < cooldown_until:
                continue
            if rule_fn(s):
                cooldown_until = s["t"] + 2.0
                fired_indices.append(i)
                if ground_truth_adverse[i]:
                    tp += 1
                else:
                    fp += 1

        total_fired = tp + fp
        precision = (100.0 * tp / total_fired) if total_fired > 0 else 0.0
        recall = (100.0 * tp / total_adverse_points) if total_adverse_points > 0 else 0.0

        results.append({
            "name": name,
            "fired_count": total_fired,
            "true_positives": tp,
            "false_positives": fp,
            "precision_pct": round(precision, 2),
            "recall_pct": round(recall, 2),
            "meets_75pct_target": precision >= 75.0,
        })

        print(f"[{name}]")
        print(f"    Fired: {total_fired} | TP: {tp} | FP: {fp} | Precision: {precision:.1f}% (Target >= 75%) | Recall: {recall:.1f}%\n")

    out_data = {
        "date": args.date,
        "total_samples": n_s,
        "adverse_events_ground_truth": total_adverse_points,
        "candidate_rules": results,
    }

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out_data, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"WROTE tuned rules to {out_path}", flush=True)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
