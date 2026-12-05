#!/usr/bin/env python3
"""M1-E SHADOW board age / read-path trace.

Uses SHADOW book_reads (with board_age_ms) and an M1 raw capture already on disk.
Does not open sockets. Does not touch DRYRUN or LIVE.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional

AG = Path("/home/azureuser/antigravity")
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.m1_feeder import percentiles, replay_book_sequence

TOUCH = 0.1
OUT = AG / "data" / "m1" / "reports" / "m1e_shadow_board_age.json"


def _same(a: float, b: float) -> bool:
    return abs(float(a) - float(b)) <= TOUCH


def _tops(sequence: List[tuple]) -> List[Dict[str, Any]]:
    rows = []
    for item in sequence:
        kind, stale = item[1], item[9]
        if kind in ("snapshot", "delta") and not stale:
            rows.append(
                {
                    "seq": item[0],
                    "wall_ms": item[2],
                    "best_bid": item[3],
                    "best_ask": item[4],
                    "bid_sz": item[7],
                    "ask_sz": item[8],
                }
            )
    return rows


def _load_reads(start_ms: int, end_ms: int) -> List[Dict[str, Any]]:
    root = AG / "data" / "tf2bp_shadow" / "book_reads"
    rows: List[Dict[str, Any]] = []
    if not root.exists():
        return rows
    for path in sorted(root.glob("date=*/book_reads.jsonl")):
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                item = json.loads(line)
                wall = int(item.get("read_wall_ms") or 0)
                if start_ms <= wall <= end_ms and item.get("source") == "websocket":
                    rows.append(item)
    rows.sort(key=lambda row: int(row["read_wall_ms"]))
    return rows


def _nearest(tops: List[Dict[str, Any]], wall_ms: int) -> Optional[Dict[str, Any]]:
    if not tops:
        return None
    best = min(tops, key=lambda row: abs(int(row["wall_ms"]) - wall_ms))
    chosen = dict(best)
    chosen["signed_dt_ms"] = int(chosen["wall_ms"]) - wall_ms
    chosen["abs_dt_ms"] = abs(chosen["signed_dt_ms"])
    return chosen


def _exact_at(tops: List[Dict[str, Any]], wall_ms: int, bid: float, ask: float, direction: int) -> Optional[Dict[str, Any]]:
    indexes = range(len(tops) - 1, -1, -1) if direction < 0 else range(len(tops))
    for index in indexes:
        top = tops[index]
        wall = int(top["wall_ms"])
        if direction < 0 and wall > wall_ms:
            continue
        if direction > 0 and wall < wall_ms:
            continue
        if _same(top["best_bid"], bid) and _same(top["best_ask"], ask):
            found = dict(top)
            found["signed_dt_ms"] = wall - wall_ms
            found["abs_dt_ms"] = abs(found["signed_dt_ms"])
            return found
    return None


def _match_at_board_ts(tops: List[Dict[str, Any]], board_ts_ms: Optional[int], bid: float, ask: float) -> Dict[str, Any]:
    if board_ts_ms is None:
        return {"compared": False}
    nearest = _nearest(tops, int(board_ts_ms))
    if nearest is None or nearest["abs_dt_ms"] > 250:
        return {"compared": False}
    exact = _same(nearest["best_bid"], bid) and _same(nearest["best_ask"], ask)
    return {
        "compared": True,
        "exact": exact,
        "dt_ms": nearest["signed_dt_ms"],
        "bid_abs": abs(nearest["best_bid"] - bid),
        "ask_abs": abs(nearest["best_ask"] - ask),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="SHADOW board age trace")
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--start-ms", type=int, required=True)
    parser.add_argument("--end-ms", type=int, required=True)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()

    tops = _tops(replay_book_sequence(args.raw))
    reads = _load_reads(args.start_ms, args.end_ms)
    ages = [float(r["board_age_ms"]) for r in reads if r.get("board_age_ms") is not None]
    updates = [int(r["board_updates_since_last_read"]) for r in reads if r.get("board_updates_since_last_read") is not None]

    by_read: List[Dict[str, Any]] = []
    by_board: List[Dict[str, Any]] = []
    miss_rows: List[Dict[str, Any]] = []
    for row in reads:
        read_ms = int(row["read_wall_ms"])
        board_ms = int(row["board_ts_ms"]) if row.get("board_ts_ms") else None
        bid = float(row["best_bid"])
        ask = float(row["best_ask"])
        nearest = _nearest(tops, read_ms)
        if nearest is None or nearest["abs_dt_ms"] > 250:
            continue
        exact_read = _same(nearest["best_bid"], bid) and _same(nearest["best_ask"], ask)
        prior = _exact_at(tops, read_ms, bid, ask, -1)
        nxt = _exact_at(tops, read_ms, bid, ask, 1)
        if exact_read:
            klass = "nearest_exact"
            conv = 0
        elif prior is None and nxt is None:
            klass = "unexplained"
            conv = None
        elif prior is not None and (nxt is None or prior["abs_dt_ms"] <= nxt["abs_dt_ms"]):
            klass = "replica_ahead"
            conv = prior["signed_dt_ms"]
        else:
            klass = "replica_behind"
            conv = None if nxt is None else nxt["signed_dt_ms"]
        item = {
            "read_wall_ms": read_ms,
            "board_ts_ms": board_ms,
            "board_age_ms": row.get("board_age_ms"),
            "updates_since": row.get("board_updates_since_last_read"),
            "poll_sleep_sec": row.get("poll_sleep_sec"),
            "class": klass,
            "convergence_ms": conv,
            "nearest_dt_ms": nearest["signed_dt_ms"],
            "nearest_bid_abs": abs(nearest["best_bid"] - bid),
            "nearest_ask_abs": abs(nearest["best_ask"] - ask),
            "board_ts_match": _match_at_board_ts(tops, board_ms, bid, ask),
        }
        by_read.append(item)
        if item["board_ts_match"].get("compared"):
            by_board.append(item)
        if not exact_read:
            miss_rows.append(item)

    exact_read_n = sum(1 for row in by_read if row["class"] == "nearest_exact")
    exact_board_n = sum(1 for row in by_board if row["board_ts_match"].get("exact"))
    unexplained = sum(1 for row in by_read if row["class"] == "unexplained")
    age_bins = Counter()
    for age in ages:
        if age < 10:
            age_bins["0-10ms"] += 1
        elif age < 50:
            age_bins["10-50ms"] += 1
        elif age < 100:
            age_bins["50-100ms"] += 1
        elif age < 250:
            age_bins["100-250ms"] += 1
        elif age < 1000:
            age_bins["250-1000ms"] += 1
        else:
            age_bins[">=1000ms"] += 1

    # Correlation: among misses, is board_age close to |convergence|?
    miss_ages = [float(row["board_age_ms"]) for row in miss_rows if row.get("board_age_ms") is not None]
    miss_convs = [abs(float(row["convergence_ms"])) for row in miss_rows if row.get("convergence_ms") is not None]
    age_explains = 0
    for row in miss_rows:
        age = row.get("board_age_ms")
        conv = row.get("convergence_ms")
        if age is None or conv is None:
            continue
        # SHADOW held a quote that last changed `age` ms ago; replica saw that quote
        # `|conv|` ms before the read. If age ≈ |conv|, SHADOW simply had not received
        # a newer board update yet — structural wait, not a wrong book.
        if abs(float(age) - abs(float(conv))) <= 50 or float(age) + 20 >= abs(float(conv)):
            age_explains += 1

    read_rate = (exact_read_n / len(by_read)) if by_read else None
    board_rate = (exact_board_n / len(by_board)) if by_board else None
    gate_open = bool(
        by_read
        and read_rate is not None
        and read_rate >= 0.99
        and unexplained == 0
    )

    report = {
        "phase": "M1-E-shadow-board-age",
        "network": False,
        "dryrun_touched": False,
        "live_touched": False,
        "shadow_migrated": False,
        "window_ms": [args.start_ms, args.end_ms],
        "reads": len(reads),
        "board_age_ms": percentiles(ages),
        "board_age_bins": dict(age_bins),
        "board_updates_since_last_read": percentiles([float(x) for x in updates]),
        "parity_at_read_wall": {
            "compared_250ms": len(by_read),
            "nearest_exact": exact_read_n,
            "nearest_exact_rate": read_rate,
            "unexplained": unexplained,
            "miss_class": dict(Counter(row["class"] for row in miss_rows)),
        },
        "parity_at_board_ts": {
            "note": "Compare SHADOW touch to M1 nearest top at SHADOW board_ts, not read_wall.",
            "compared_250ms": len(by_board),
            "nearest_exact": exact_board_n,
            "nearest_exact_rate": board_rate,
        },
        "miss_age_vs_convergence": {
            "misses": len(miss_rows),
            "age_explains_or_covers": age_explains,
            "miss_board_age_ms": percentiles(miss_ages),
            "miss_abs_convergence_ms": percentiles(miss_convs),
        },
        "structure": {
            "poll_sleep_sec_observed": sorted({float(r.get("poll_sleep_sec") or 0) for r in reads if r.get("poll_sleep_sec") is not None}),
            "read_path": [
                "WS thread applies snapshot/delta and stamps board_ts",
                "main loop sleeps ~1s then copies board under lock",
                "board_age_ms = read_wall - board_ts",
                "executions do not refresh board_ts",
            ],
        },
        "migration_gate": {
            "action": "open" if gate_open else "closed",
            "shadow_transfer": "allowed" if gate_open else "not_allowed",
            "basis": "parity_at_read_wall >= 99% with zero unexplained; DRYRUN remains frozen PASS; LIVE out of scope",
            "if_closed_next": (
                "Do not force SHADOW onto shared feeder. Design an adapter that either "
                "reads at board_ts freshness, or accepts intentional ~1s sampling of an "
                "aging book, after board_age explains the miss class."
            ),
        },
        "miss_samples": miss_rows[:20],
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "out": str(args.out),
        "reads": len(reads),
        "age_p50": report["board_age_ms"]["p50"],
        "age_p99": report["board_age_ms"]["p99"],
        "age_max": report["board_age_ms"]["max"],
        "read_rate": read_rate,
        "board_ts_rate": board_rate,
        "age_explains": age_explains,
        "misses": len(miss_rows),
        "gate": report["migration_gate"]["action"],
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
