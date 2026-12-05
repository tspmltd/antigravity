#!/usr/bin/env python3
"""M1-D outlier analysis, SHADOW direct parity, migration gate.

Reads the M1-C raw jsonl and local DRYRUN/SHADOW files only.
Does not open a socket and does not restart any worker.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

AG = Path("/home/azureuser/antigravity")
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.m1_feeder import OrderBookReplica, RawEvent, percentiles

RAW = AG / "data" / "m1" / "raw" / "m1c_20261008T095149.jsonl"
M1C = AG / "data" / "m1" / "reports" / "m1c_20261008T095149.json"
OUT = AG / "data" / "m1" / "reports" / "m1d_outlier_gate.json"
TOUCH = 0.1


def _second(book: Dict[float, float], best: float, side: str) -> Optional[float]:
    if not book or best <= 0:
        return None
    rest = [px for px in book if px != best]
    if not rest:
        return None
    return max(rest) if side == "bid" else min(rest)


def replay_tops(path: Path) -> Dict[str, Any]:
    replica = OrderBookReplica()
    tops: List[Dict[str, Any]] = []
    first_snapshot_ms = None
    ignored = 0
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            event = RawEvent(
                seq=int(row.get("seq") or 0),
                kind=str(row.get("kind") or ""),
                recv_mono_ns=int(row.get("recv_mono_ns") or 0),
                recv_wall_ms=int(row.get("recv_wall_ms") or 0),
                payload=row.get("payload"),
                channel=str(row.get("channel") or ""),
            )
            before_ignored = replica.ignored_deltas
            replica.apply(event)
            if replica.ignored_deltas > before_ignored:
                ignored += 1
            if event.kind == "snapshot" and first_snapshot_ms is None:
                first_snapshot_ms = event.recv_wall_ms
            if event.kind in ("snapshot", "delta") and not replica.stale:
                top = replica.top()
                tops.append(
                    {
                        "wall_ms": event.recv_wall_ms,
                        "seq": event.seq,
                        "kind": event.kind,
                        "best_bid": top["best_bid"],
                        "best_ask": top["best_ask"],
                        "mid": top["mid"],
                        "bid_sz": top["best_bid_size"],
                        "ask_sz": top["best_ask_size"],
                        "second_bid": _second(replica.bids, top["best_bid"], "bid"),
                        "second_ask": _second(replica.asks, top["best_ask"], "ask"),
                    }
                )
    return {"tops": tops, "first_snapshot_ms": first_snapshot_ms, "ignored_deltas": ignored}


def _nearest(tops: List[Dict[str, Any]], wall_ms: int) -> Optional[Dict[str, Any]]:
    if not tops:
        return None
    best = min(tops, key=lambda row: abs(int(row["wall_ms"]) - wall_ms))
    chosen = dict(best)
    chosen["abs_dt_ms"] = abs(int(chosen["wall_ms"]) - wall_ms)
    return chosen


def _load_dryrun(start_ms: int, end_ms: int) -> List[Dict[str, Any]]:
    import pandas as pd

    rows: List[Dict[str, Any]] = []
    root = AG / "data" / "parquet" / "orderbook_micro" / "date=2026-10-08"
    for path in sorted(root.glob("part_*.parquet")):
        try:
            stamp = int(path.stem.split("_", 1)[1])
        except Exception:
            continue
        if stamp < start_ms - 60_000 or stamp > end_ms + 60_000:
            continue
        frame = pd.read_parquet(path, columns=["timestamp", "best_bid", "best_ask", "mid_price", "bid_depth_1", "ask_depth_1"])
        for record in frame.itertuples(index=False):
            wall = int(record.timestamp)
            if start_ms <= wall <= end_ms:
                rows.append(
                    {
                        "wall_ms": wall,
                        "best_bid": float(record.best_bid),
                        "best_ask": float(record.best_ask),
                        "mid": float(record.mid_price),
                        "bid_sz": float(record.bid_depth_1),
                        "ask_sz": float(record.ask_depth_1),
                    }
                )
    rows.sort(key=lambda row: row["wall_ms"])
    return rows


def _load_shadow(start_ms: int, end_ms: int) -> List[Dict[str, Any]]:
    path = AG / "data" / "tf2bp_shadow" / "observations" / "date=2026-10-08" / "observations.jsonl"
    rows: List[Dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            item = json.loads(line)
            bar_ms = int(item.get("bar_start_ms") or 0)
            if bar_ms + 10_000 < start_ms or bar_ms > end_ms:
                continue
            rows.append(
                {
                    "bar_start_ms": bar_ms,
                    "bar_end_ms": bar_ms + 10_000,
                    "best_bid": float(item.get("best_bid") or 0),
                    "best_ask": float(item.get("best_ask") or 0),
                    "mid": float(item.get("mid") or 0),
                    "bid_sz": float(item.get("best_bid_size") or 0),
                    "ask_sz": float(item.get("best_ask_size") or 0),
                }
            )
    return rows


def _classify_dry(row: Dict[str, Any], hit: Dict[str, Any], tops: List[Dict[str, Any]], first_snapshot_ms: Optional[int]) -> str:
    bid_d = abs(hit["best_bid"] - row["best_bid"])
    ask_d = abs(hit["best_ask"] - row["best_ask"])
    if first_snapshot_ms and row["wall_ms"] < first_snapshot_ms:
        return "before_snapshot"
    tighter = [
        top for top in tops
        if abs(int(top["wall_ms"]) - row["wall_ms"]) <= 250
        and abs(top["best_bid"] - row["best_bid"]) <= TOUCH
        and abs(top["best_ask"] - row["best_ask"]) <= TOUCH
    ]
    if tighter:
        return "clock_align"
    for side, diff, second_key in (
        ("bid", bid_d, "second_bid"),
        ("ask", ask_d, "second_ask"),
    ):
        second = hit.get(second_key)
        if second is None or diff <= TOUCH:
            continue
        if abs(float(second) - float(row[f"best_{side}"])) <= TOUCH:
            return "next_level"
    return "touch_disagreement"


def main() -> None:
    meta = json.loads(M1C.read_text(encoding="utf-8"))
    start_ms = int(meta["start_ms"])
    end_ms = int(meta["end_ms"])
    played = replay_tops(RAW)
    tops = played["tops"]
    dry_rows = _load_dryrun(start_ms, end_ms)
    compared = []
    for row in dry_rows:
        hit = _nearest(tops, row["wall_ms"])
        if hit is None or hit["abs_dt_ms"] > 1000:
            continue
        bid_d = abs(hit["best_bid"] - row["best_bid"])
        ask_d = abs(hit["best_ask"] - row["best_ask"])
        kind = "match" if bid_d <= TOUCH and ask_d <= TOUCH else _classify_dry(row, hit, tops, played["first_snapshot_ms"])
        compared.append(
            {
                "wall_ms": row["wall_ms"],
                "dt_ms": hit["abs_dt_ms"],
                "dry_bid": row["best_bid"],
                "dry_ask": row["best_ask"],
                "dry_bid_sz": row["bid_sz"],
                "dry_ask_sz": row["ask_sz"],
                "m1_bid": hit["best_bid"],
                "m1_ask": hit["best_ask"],
                "m1_bid_sz": hit["bid_sz"],
                "m1_ask_sz": hit["ask_sz"],
                "m1_second_bid": hit["second_bid"],
                "m1_second_ask": hit["second_ask"],
                "bid_abs": bid_d,
                "ask_abs": ask_d,
                "class": kind,
            }
        )
    misses = [row for row in compared if row["class"] != "match"]
    by_class: Dict[str, int] = {}
    for row in misses:
        by_class[row["class"]] = by_class.get(row["class"], 0) + 1

    shadow_rows = _load_shadow(start_ms, end_ms)
    shadow_direct = []
    for row in shadow_rows:
        inside = [top for top in tops if row["bar_start_ms"] <= int(top["wall_ms"]) < row["bar_end_ms"]]
        last = inside[-1] if inside else None
        best_bid_gap = None
        best_ask_gap = None
        if inside:
            best_bid_gap = min(abs(top["best_bid"] - row["best_bid"]) for top in inside)
            best_ask_gap = min(abs(top["best_ask"] - row["best_ask"]) for top in inside)
        end_hit = _nearest(tops, row["bar_end_ms"])
        last_bid = None if last is None else abs(last["best_bid"] - row["best_bid"])
        last_ask = None if last is None else abs(last["best_ask"] - row["best_ask"])
        if not inside:
            klass = "no_replica_in_bar"
        elif best_bid_gap <= TOUCH and best_ask_gap <= TOUCH and last_bid is not None and last_bid <= TOUCH and last_ask <= TOUCH:
            klass = "last_poll_match"
        elif best_bid_gap <= TOUCH and best_ask_gap <= TOUCH:
            klass = "seen_in_bar_not_at_end"
        else:
            klass = "absent_from_bar"
        shadow_direct.append(
            {
                "bar_start_ms": row["bar_start_ms"],
                "shadow_bid": row["best_bid"],
                "shadow_ask": row["best_ask"],
                "shadow_bid_sz": row["bid_sz"],
                "shadow_ask_sz": row["ask_sz"],
                "replica_samples_in_bar": len(inside),
                "min_bid_abs_in_bar": best_bid_gap,
                "min_ask_abs_in_bar": best_ask_gap,
                "last_in_bar_bid_abs": last_bid,
                "last_in_bar_ask_abs": last_ask,
                "last_in_bar_bid": None if last is None else last["best_bid"],
                "last_in_bar_ask": None if last is None else last["best_ask"],
                "clock_end_bid_abs": None if end_hit is None else abs(end_hit["best_bid"] - row["best_bid"]),
                "clock_end_ask_abs": None if end_hit is None else abs(end_hit["best_ask"] - row["best_ask"]),
                "class": klass,
            }
        )

    exact = sum(1 for row in compared if row["class"] == "match")
    tight = [row for row in compared if row["dt_ms"] <= 250 and row["class"] == "match"]
    tight_rows = [row for row in compared if row["dt_ms"] <= 250]
    tight_n = len(tight_rows)
    present_250 = sum(1 for row in tight_rows if row["class"] in ("match", "clock_align"))
    unexplained = [row for row in misses if row["class"] == "touch_disagreement"]
    shadow_classes: Dict[str, int] = {}
    for row in shadow_direct:
        shadow_classes[row["class"]] = shadow_classes.get(row["class"], 0) + 1
    covered = [row for row in shadow_direct if row["class"] != "no_replica_in_bar"]
    present_in_bar = sum(
        1 for row in covered
        if row["min_bid_abs_in_bar"] == 0 and row["min_ask_abs_in_bar"] == 0
    )
    shadow_pass = bool(covered) and all(row["class"] == "last_poll_match" for row in covered)
    dry_pass = tight_n > 0 and (len(tight) / tight_n) >= 0.99 and not unexplained

    report = {
        "phase": "M1-D",
        "network": False,
        "workers_restarted": False,
        "consumers_migrated": False,
        "window_ms": [start_ms, end_ms],
        "first_snapshot_ms": played["first_snapshot_ms"],
        "ignored_deltas_before_snapshot": played["ignored_deltas"],
        "replica_tops": len(tops),
        "dryrun": {
            "rows": len(dry_rows),
            "compared_1000ms": len(compared),
            "exact_0_1jpy": exact,
            "misses": len(misses),
            "miss_class": by_class,
            "within_250ms": tight_n,
            "within_250ms_exact": len(tight),
            "within_250ms_exact_rate": (len(tight) / tight_n) if tight_n else None,
            "within_250ms_quote_present": present_250,
            "bid_abs_jpy": percentiles([row["bid_abs"] for row in compared]),
            "ask_abs_jpy": percentiles([row["ask_abs"] for row in compared]),
            "outliers": misses,
        },
        "shadow_direct": {
            "note": "SHADOW persists best bid/ask only as the last poll of each 10s bar. Poll-level timestamps are not on disk. Direct parity searches the replica inside that same bar.",
            "bars": len(shadow_direct),
            "bars_with_replica": len(covered),
            "quote_present_in_bar": present_in_bar,
            "last_in_bar_exact": sum(1 for row in covered if row["class"] == "last_poll_match"),
            "class": shadow_classes,
            "rows": shadow_direct,
        },
        "migration_gate": {
            "action": "closed",
            "live": "out_of_scope",
            "dryrun_read_switch": "pass" if dry_pass else "fail",
            "shadow_read_switch": "pass" if shadow_pass else "fail",
            "rules": {
                "dryrun": "Among rows with |dt|<=250ms, >=99% within 0.1 JPY on both sides, and zero touch_disagreement.",
                "shadow": "Every overlapping 10s bar's persisted touch equals the replica's last top inside that bar, within 0.1 JPY.",
                "live": "Not evaluated. No LIVE path in this gate.",
            },
        },
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "out": str(OUT),
        "dryrun_exact": exact,
        "dryrun_compared": len(compared),
        "miss_class": by_class,
        "unexplained": len(unexplained),
        "shadow_class": shadow_classes,
        "dryrun_gate": report["migration_gate"]["dryrun_read_switch"],
        "shadow_gate": report["migration_gate"]["shadow_read_switch"],
        "gate": report["migration_gate"]["action"],
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
