#!/usr/bin/env python3
"""Replay determinism, DRYRUN convergence, SHADOW read-time parity, gate.

No LIVE actions. Does not migrate consumers. Network is not used here;
pass a raw jsonl that was already captured.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

AG = Path("/home/azureuser/antigravity")
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.m1_feeder import deterministic_replay, percentiles, replay_book_sequence

TOUCH = 0.1
OUT = AG / "data" / "m1" / "reports" / "m1e_convergence_gate.json"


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


def _load_dryrun(start_ms: int, end_ms: int) -> List[Dict[str, Any]]:
    import pandas as pd

    rows: List[Dict[str, Any]] = []
    root = AG / "data" / "parquet" / "orderbook_micro" / "date=2026-10-08"
    for path in sorted(root.glob("part_*.parquet")):
        try:
            stamp = int(path.stem.split("_", 1)[1])
        except Exception:
            continue
        if stamp < start_ms - 120_000 or stamp > end_ms + 120_000:
            continue
        frame = pd.read_parquet(
            path,
            columns=["timestamp", "best_bid", "best_ask", "bid_depth_1", "ask_depth_1"],
        )
        for record in frame.itertuples(index=False):
            wall = int(record.timestamp)
            if start_ms <= wall <= end_ms:
                rows.append(
                    {
                        "wall_ms": wall,
                        "best_bid": float(record.best_bid),
                        "best_ask": float(record.best_ask),
                        "bid_sz": float(record.bid_depth_1),
                        "ask_sz": float(record.ask_depth_1),
                    }
                )
    rows.sort(key=lambda row: row["wall_ms"])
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
                    rows.append(
                        {
                            "wall_ms": wall,
                            "best_bid": float(item.get("best_bid") or 0),
                            "best_ask": float(item.get("best_ask") or 0),
                            "bid_sz": float(item.get("bid_sz") or 0),
                            "ask_sz": float(item.get("ask_sz") or 0),
                        }
                    )
    rows.sort(key=lambda row: row["wall_ms"])
    return rows


def _nearest(tops: List[Dict[str, Any]], wall_ms: int) -> Optional[Dict[str, Any]]:
    if not tops:
        return None
    best_i = min(range(len(tops)), key=lambda i: abs(int(tops[i]["wall_ms"]) - wall_ms))
    chosen = dict(tops[best_i])
    chosen["index"] = best_i
    chosen["signed_dt_ms"] = int(chosen["wall_ms"]) - wall_ms
    chosen["abs_dt_ms"] = abs(chosen["signed_dt_ms"])
    return chosen


def _exact_at(tops: List[Dict[str, Any]], wall_ms: int, bid: float, ask: float, direction: int) -> Optional[Dict[str, Any]]:
    if direction < 0:
        indexes = range(len(tops) - 1, -1, -1)
    else:
        indexes = range(len(tops))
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


def _explain(row: Dict[str, Any], tops: List[Dict[str, Any]]) -> Dict[str, Any]:
    nearest = _nearest(tops, row["wall_ms"])
    prior = _exact_at(tops, row["wall_ms"], row["best_bid"], row["best_ask"], -1)
    nxt = _exact_at(tops, row["wall_ms"], row["best_bid"], row["best_ask"], 1)
    nearest_exact = bool(
        nearest
        and nearest["abs_dt_ms"] <= 1000
        and _same(nearest["best_bid"], row["best_bid"])
        and _same(nearest["best_ask"], row["best_ask"])
    )
    if nearest_exact:
        klass = "nearest_exact"
        convergence = 0
    elif prior is None and nxt is None:
        klass = "unexplained"
        convergence = None
    elif prior is None:
        klass = "replica_behind"
        convergence = nxt["signed_dt_ms"]
    elif nxt is None:
        klass = "replica_ahead"
        convergence = prior["signed_dt_ms"]
    elif prior["abs_dt_ms"] <= nxt["abs_dt_ms"]:
        klass = "replica_ahead"
        convergence = prior["signed_dt_ms"]
    else:
        klass = "replica_behind"
        convergence = nxt["signed_dt_ms"]
    window = [
        {
            "wall_ms": top["wall_ms"],
            "dt_ms": int(top["wall_ms"]) - row["wall_ms"],
            "best_bid": top["best_bid"],
            "best_ask": top["best_ask"],
            "bid_sz": top["bid_sz"],
            "ask_sz": top["ask_sz"],
        }
        for top in tops
        if abs(int(top["wall_ms"]) - row["wall_ms"]) <= 400
    ]
    return {
        "wall_ms": row["wall_ms"],
        "best_bid": row["best_bid"],
        "best_ask": row["best_ask"],
        "bid_sz": row["bid_sz"],
        "ask_sz": row["ask_sz"],
        "class": klass,
        "convergence_ms": convergence,
        "nearest": None
        if nearest is None
        else {
            "dt_ms": nearest["signed_dt_ms"],
            "best_bid": nearest["best_bid"],
            "best_ask": nearest["best_ask"],
            "bid_sz": nearest["bid_sz"],
            "ask_sz": nearest["ask_sz"],
            "bid_abs": abs(nearest["best_bid"] - row["best_bid"]),
            "ask_abs": abs(nearest["best_ask"] - row["best_ask"]),
        },
        "prior_exact_dt_ms": None if prior is None else prior["signed_dt_ms"],
        "next_exact_dt_ms": None if nxt is None else nxt["signed_dt_ms"],
        "timeline": window,
    }


def _strict(rows: List[Dict[str, Any]], tops: List[Dict[str, Any]]) -> Dict[str, Any]:
    compared = []
    for row in rows:
        nearest = _nearest(tops, row["wall_ms"])
        if nearest is None or nearest["abs_dt_ms"] > 250:
            continue
        exact = _same(nearest["best_bid"], row["best_bid"]) and _same(nearest["best_ask"], row["best_ask"])
        item = _explain(row, tops)
        item["nearest_exact"] = exact
        compared.append(item)
    exact_n = sum(1 for row in compared if row["nearest_exact"])
    unexplained = [row for row in compared if row["class"] == "unexplained"]
    delays = [row["convergence_ms"] for row in compared if row["convergence_ms"] is not None]
    rate = (exact_n / len(compared)) if compared else None
    passed = bool(compared) and rate is not None and rate >= 0.99 and not unexplained
    return {
        "rows_in_window": len(rows),
        "compared_250ms": len(compared),
        "nearest_exact": exact_n,
        "nearest_exact_rate": rate,
        "unexplained": len(unexplained),
        "pass": passed,
        "convergence_ms": percentiles([float(v) for v in delays]),
        "convergence_abs_ms": percentiles([abs(float(v)) for v in delays]),
        "misses": [
            {key: row[key] for key in row if key != "timeline"} | {"timeline": row["timeline"]}
            for row in compared
            if not row["nearest_exact"]
        ],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="M1-E convergence and gate")
    parser.add_argument("--raw", type=Path, required=True)
    parser.add_argument("--start-ms", type=int, required=True)
    parser.add_argument("--end-ms", type=int, required=True)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()
    replay = deterministic_replay(args.raw)
    sequence = replay_book_sequence(args.raw) if replay["identical"] else []
    tops = _tops(sequence)
    dry = _strict(_load_dryrun(args.start_ms, args.end_ms), tops)
    shadow = _strict(_load_reads(args.start_ms, args.end_ms), tops)
    migrate = bool(replay["identical"] and dry["pass"] and shadow["pass"])
    report = {
        "phase": "M1-E",
        "network": False,
        "live": "untouched",
        "shadow_migrated": False,
        "raw": str(args.raw),
        "window_ms": [args.start_ms, args.end_ms],
        "replay": replay,
        "dryrun_strict": {key: value for key, value in dry.items() if key != "misses"},
        "dryrun_misses": dry["misses"],
        "shadow_read_strict": {key: value for key, value in shadow.items() if key != "misses"},
        "shadow_misses": shadow["misses"],
        "migration_gate": {
            "action": "open" if migrate else "closed",
            "shadow_transfer": "allowed" if migrate else "not_allowed",
            "rules": {
                "replay": "Two replays of the same raw jsonl produce the same book sequence.",
                "dryrun": "Nearest replica top within 250ms matches both sides within 0.1 JPY on >=99%, and every row has a time-axis convergence.",
                "shadow": "Same rule against SHADOW book_reads read_wall_ms. Bar-end quotes are not used.",
                "live": "Out of scope.",
            },
        },
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "out": str(args.out),
        "replay_identical": replay["identical"],
        "dryrun_rate": dry["nearest_exact_rate"],
        "dryrun_compared": dry["compared_250ms"],
        "dryrun_unexplained": dry["unexplained"],
        "shadow_rate": shadow["nearest_exact_rate"],
        "shadow_compared": shadow["compared_250ms"],
        "gate": report["migration_gate"]["action"],
        "transfer": report["migration_gate"]["shadow_transfer"],
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
