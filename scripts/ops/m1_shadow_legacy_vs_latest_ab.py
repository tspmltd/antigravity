#!/usr/bin/env python3
"""Replay A/B: SHADOW Legacy 1s cadence vs Replica latest-state path.

Offline only. No sockets. No DRYRUN / SHADOW / LIVE changes.

On a single raw stream, the book at wall T is unique. So this A/B is not
"two different books at T". It asks:

  A — Legacy 1s cadence: sample the replica only once per second
  B — Latest-state: every board snapshot/delta

If SHADOW keeps a 1s research cadence on top of a Shared Feeder that stores
latest-state, how much touch/mid path does it miss between polls?

Feeder itself should always be latest-state. The decision is only whether
SHADOW's consumer should stay on 1s subsampling or switch to event-driven reads.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

AG = Path("/home/azureuser/antigravity")
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.m1_feeder import OrderBookReplica, RawEvent, percentiles

TOUCH = 0.1
OUT = AG / "data" / "m1" / "reports" / "m1_shadow_legacy_vs_latest_ab.json"


def _load_events(path: Path) -> List[RawEvent]:
    events: List[RawEvent] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            events.append(
                RawEvent(
                    seq=int(row.get("seq") or len(events) + 1),
                    kind=str(row.get("kind") or ""),
                    recv_mono_ns=int(row.get("recv_mono_ns") or 0),
                    recv_wall_ms=int(row.get("recv_wall_ms") or 0),
                    payload=row.get("payload"),
                    channel=str(row.get("channel") or ""),
                )
            )
    return events


def _row(wall_ms: int, top: Dict[str, Any], board_ts_ms: int, kind: str) -> Dict[str, Any]:
    return {
        "wall_ms": wall_ms,
        "board_ts_ms": board_ts_ms,
        "board_age_ms": wall_ms - board_ts_ms,
        "kind": kind,
        "best_bid": float(top["best_bid"] or 0.0),
        "best_ask": float(top["best_ask"] or 0.0),
        "mid": float(top["mid"] or 0.0),
        "bid_sz": float(top.get("best_bid_size") or 0.0),
        "ask_sz": float(top.get("best_ask_size") or 0.0),
    }


def replay_paths(events: List[RawEvent], poll_ms: int = 1000) -> Dict[str, Any]:
    replica = OrderBookReplica()
    latest: List[Dict[str, Any]] = []
    legacy: List[Dict[str, Any]] = []
    board_ts_ms: Optional[int] = None
    last_top: Optional[Dict[str, Any]] = None
    next_poll_ms: Optional[int] = None
    first_wall: Optional[int] = None

    for event in events:
        wall = int(event.recv_wall_ms)
        if first_wall is None:
            first_wall = wall
            next_poll_ms = ((wall // poll_ms) + 1) * poll_ms

        while (
            next_poll_ms is not None
            and last_top is not None
            and board_ts_ms is not None
            and next_poll_ms < wall
        ):
            legacy.append(_row(next_poll_ms, last_top, board_ts_ms, "legacy_1s"))
            next_poll_ms += poll_ms

        replica.apply(event)
        top = replica.top()
        if event.kind == "ws_close":
            board_ts_ms = None
            last_top = None
        elif event.kind in ("snapshot", "delta") and not top.get("stale"):
            board_ts_ms = wall
            last_top = dict(top)
            latest.append(_row(wall, top, board_ts_ms, event.kind))

        while (
            next_poll_ms is not None
            and last_top is not None
            and board_ts_ms is not None
            and next_poll_ms <= wall
        ):
            legacy.append(_row(next_poll_ms, last_top, board_ts_ms, "legacy_1s"))
            next_poll_ms += poll_ms

    return {
        "latest": latest,
        "legacy": legacy,
        "events": len(events),
        "first_wall_ms": first_wall,
        "last_wall_ms": None if not events else int(events[-1].recv_wall_ms),
        "poll_ms": poll_ms,
    }


def _bp(delta: float, mid: float) -> Optional[float]:
    if mid <= 0:
        return None
    return (delta / mid) * 10_000.0


def interval_missed_path(legacy: List[Dict[str, Any]], latest: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Between consecutive Legacy samples, what did Latest-state do?"""
    if len(legacy) < 2 or not latest:
        return {"intervals": 0}
    li = 0
    updates: List[float] = []
    touch_changes: List[float] = []
    mid_range_bp: List[float] = []
    end_gap_bp: List[float] = []
    max_dev_from_start_bp: List[float] = []
    examples: List[Dict[str, Any]] = []

    for i in range(len(legacy) - 1):
        a0 = legacy[i]
        a1 = legacy[i + 1]
        t0 = int(a0["wall_ms"])
        t1 = int(a1["wall_ms"])
        while li < len(latest) and int(latest[li]["wall_ms"]) <= t0:
            li += 1
        j = li
        path: List[Dict[str, Any]] = []
        while j < len(latest) and int(latest[j]["wall_ms"]) < t1:
            path.append(latest[j])
            j += 1
        updates.append(float(len(path)))
        if not path:
            touch_changes.append(0.0)
            mid_range_bp.append(0.0)
            end_gap_bp.append(0.0)
            max_dev_from_start_bp.append(0.0)
            continue
        changes = 0
        prev = a0
        for row in path:
            if abs(row["best_bid"] - prev["best_bid"]) > TOUCH or abs(row["best_ask"] - prev["best_ask"]) > TOUCH:
                changes += 1
            prev = row
        touch_changes.append(float(changes))
        mids = [float(a0["mid"])] + [float(row["mid"]) for row in path]
        lo, hi = min(mids), max(mids)
        rng = _bp(hi - lo, float(a0["mid"]) or hi)
        if rng is not None:
            mid_range_bp.append(rng)
        last = path[-1]
        gap = _bp(abs(float(last["mid"]) - float(a1["mid"])), float(a1["mid"]) or float(last["mid"]))
        # end_gap vs next legacy is usually ~0 by construction; keep vs start instead
        gap_start = _bp(abs(float(last["mid"]) - float(a0["mid"])), float(a0["mid"]) or float(last["mid"]))
        if gap_start is not None:
            end_gap_bp.append(gap_start)
        devs = []
        for row in path:
            d = _bp(abs(float(row["mid"]) - float(a0["mid"])), float(a0["mid"]) or float(row["mid"]))
            if d is not None:
                devs.append(d)
        max_dev = max(devs) if devs else 0.0
        max_dev_from_start_bp.append(max_dev)
        if max_dev >= 0.5 or changes >= 5:
            examples.append(
                {
                    "t0_ms": t0,
                    "t1_ms": t1,
                    "updates": len(path),
                    "touch_changes": changes,
                    "mid_range_bp": rng,
                    "max_dev_from_legacy_start_bp": max_dev,
                    "legacy_start_mid": a0["mid"],
                    "latest_last_mid_before_next_poll": last["mid"],
                    "legacy_next_mid": a1["mid"],
                }
            )

    return {
        "intervals": len(legacy) - 1,
        "updates_between_polls": percentiles(updates),
        "touch_changes_between_polls": percentiles(touch_changes),
        "mid_range_bp_between_polls": percentiles(mid_range_bp),
        "max_dev_from_legacy_start_bp": percentiles(max_dev_from_start_bp),
        "end_of_interval_mid_move_from_start_bp": percentiles(end_gap_bp),
        "intervals_with_any_touch_change": sum(1 for x in touch_changes if x > 0),
        "intervals_with_touch_change_rate": (
            sum(1 for x in touch_changes if x > 0) / max(1, len(touch_changes))
        ),
        "intervals_max_dev_ge_0_5bp": sum(1 for x in max_dev_from_start_bp if x >= 0.5),
        "intervals_max_dev_ge_1_0bp": sum(1 for x in max_dev_from_start_bp if x >= 1.0),
        "intervals_max_dev_ge_2_0bp": sum(1 for x in max_dev_from_start_bp if x >= 2.0),
        "examples": examples[:25],
    }


def stale_view_at_each_latest(legacy: List[Dict[str, Any]], latest: List[Dict[str, Any]]) -> Dict[str, Any]:
    """At every latest update, how far is the previous Legacy sample?"""
    if not legacy or not latest:
        return {"compared": 0}
    ai = 0
    age_ms: List[float] = []
    mid_gap_bp: List[float] = []
    touch_diff = 0
    compared = 0
    for row in latest:
        t = int(row["wall_ms"])
        while ai + 1 < len(legacy) and int(legacy[ai + 1]["wall_ms"]) <= t:
            ai += 1
        if int(legacy[ai]["wall_ms"]) > t:
            continue
        sample = legacy[ai]
        compared += 1
        age_ms.append(float(t - int(sample["wall_ms"])))
        if abs(sample["best_bid"] - row["best_bid"]) > TOUCH or abs(sample["best_ask"] - row["best_ask"]) > TOUCH:
            touch_diff += 1
        gap = _bp(abs(float(sample["mid"]) - float(row["mid"])), float(row["mid"]) or float(sample["mid"]))
        if gap is not None:
            mid_gap_bp.append(gap)
    return {
        "compared": compared,
        "legacy_sample_age_ms": percentiles(age_ms),
        "touch_differs_from_prev_legacy": touch_diff,
        "touch_differs_rate": (touch_diff / compared) if compared else None,
        "mid_gap_bp": percentiles(mid_gap_bp),
    }


def forward_abs(samples: List[Dict[str, Any]], latest: List[Dict[str, Any]], horizon_ms: int = 1000) -> Dict[str, Any]:
    if not samples or not latest:
        return {}
    moves: List[float] = []
    li = 0
    for sample in samples:
        t0 = int(sample["wall_ms"])
        mid0 = float(sample["mid"])
        if mid0 <= 0:
            continue
        target = t0 + horizon_ms
        while li + 1 < len(latest) and int(latest[li + 1]["wall_ms"]) <= target:
            li += 1
        j = li
        while j > 0 and int(latest[j]["wall_ms"]) > target:
            j -= 1
        if int(latest[j]["wall_ms"]) < t0:
            continue
        bp = _bp(float(latest[j]["mid"]) - mid0, mid0)
        if bp is not None:
            moves.append(abs(bp))
    return {"n": len(moves), "abs_mid_move_bp": percentiles(moves)}


def validate_shadow_reads(legacy: List[Dict[str, Any]], start_ms: int, end_ms: int) -> Dict[str, Any]:
    path = AG / "data" / "tf2bp_shadow" / "book_reads" / "date=2026-10-08" / "book_reads.jsonl"
    if not path.exists():
        return {"available": False}
    reads = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            item = json.loads(line)
            wall = int(item.get("read_wall_ms") or 0)
            if start_ms <= wall <= end_ms and item.get("source") == "websocket" and item.get("board_age_ms") is not None:
                reads.append(item)
    if not reads or not legacy:
        return {"available": True, "reads": len(reads), "compared": 0}
    # Align by nearest board_ts rather than poll phase
    by_ts = {int(row["board_ts_ms"]): row for row in legacy if row.get("board_ts_ms") is not None}
    compared = 0
    exact = 0
    age_err = []
    for read in reads:
        bts = int(read.get("board_ts_ms") or 0)
        hit = by_ts.get(bts)
        if hit is None:
            # nearest legacy board_ts
            hit = min(legacy, key=lambda row: abs(int(row["board_ts_ms"]) - bts))
            if abs(int(hit["board_ts_ms"]) - bts) > 5:
                continue
        compared += 1
        if abs(hit["best_bid"] - float(read["best_bid"])) <= TOUCH and abs(hit["best_ask"] - float(read["best_ask"])) <= TOUCH:
            exact += 1
        if read.get("board_age_ms") is not None:
            age_err.append(abs(float(hit["board_age_ms"]) - float(read["board_age_ms"])))
    return {
        "available": True,
        "reads": len(reads),
        "compared_by_board_ts": compared,
        "touch_exact_rate": (exact / compared) if compared else None,
        "board_age_abs_err_ms": percentiles(age_err),
        "note": "Aligned on board_ts, not synthetic poll phase.",
    }


def decide(missed: Dict[str, Any], stale: Dict[str, Any]) -> Dict[str, Any]:
    """Choose SHADOW consumer posture relative to a latest-state Shared Feeder."""
    rate = missed.get("intervals_with_touch_change_rate")
    p95_dev = (missed.get("max_dev_from_legacy_start_bp") or {}).get("p95")
    p95_range = (missed.get("mid_range_bp_between_polls") or {}).get("p95")
    ge1 = missed.get("intervals_max_dev_ge_1_0bp")
    intervals = missed.get("intervals") or 0
    ge1_rate = (ge1 / intervals) if intervals else None
    stale_touch = stale.get("touch_differs_rate")

    # Shared Feeder is always latest-state. The fork is SHADOW's read cadence.
    if rate is not None and rate <= 0.05 and (p95_dev is None or p95_dev < 0.2):
        choice = "shadow_may_keep_1s_subsample"
        rationale = (
            "Between 1s polls the latest-state path rarely changes touch and mid "
            "excursions are small vs research noise. Shared Feeder stays latest-state; "
            "SHADOW may keep a 1s subsample without much path loss."
        )
    elif (
        rate is not None
        and rate >= 0.4
        and p95_dev is not None
        and p95_dev >= 0.5
        and ge1_rate is not None
        and ge1_rate >= 0.1
    ):
        choice = "shadow_should_consume_latest_state"
        rationale = (
            "A 1s cadence misses many touch changes and mid moves of >=0.5–1bp inside "
            "the poll interval. Shared Feeder must stay latest-state, and SHADOW should "
            "read that latest-state (event-driven or high-frequency), not freeze a 1s view."
        )
    else:
        choice = "adapter_dual_view"
        rationale = (
            "Shared Feeder exposes latest-state. SHADOW keeps 1s bars for existing "
            "research continuity, plus an optional latest-state observer for features "
            "that need the missed intra-second path."
        )

    return {
        "choice": choice,
        "rationale": rationale,
        "feeder_posture": "latest_state_always",
        "inputs": {
            "intervals_with_touch_change_rate": rate,
            "max_dev_from_legacy_start_bp_p95": p95_dev,
            "mid_range_bp_between_polls_p95": p95_range,
            "intervals_max_dev_ge_1bp_rate": ge1_rate,
            "latest_events_touch_differs_from_prev_legacy_rate": stale_touch,
        },
        "live": "out_of_scope",
        "dryrun": "frozen_pass_untouched",
        "shadow_migrated": False,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Legacy 1s vs Latest-State path A/B")
    parser.add_argument("--raw", type=Path, nargs="+", required=True)
    parser.add_argument("--poll-ms", type=int, default=1000)
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()

    windows = []
    for raw in args.raw:
        events = _load_events(raw)
        paths = replay_paths(events, poll_ms=args.poll_ms)
        legacy = paths["legacy"]
        latest = paths["latest"]
        missed = interval_missed_path(legacy, latest)
        stale = stale_view_at_each_latest(legacy, latest)
        fwd_a = forward_abs(legacy, latest, 1000)
        # Latest samples denser: evaluate forward from every 1s-aligned latest top
        latest_on_grid = []
        li = 0
        for sample in legacy:
            t = int(sample["wall_ms"])
            while li + 1 < len(latest) and int(latest[li + 1]["wall_ms"]) <= t:
                li += 1
            if latest and int(latest[li]["wall_ms"]) <= t:
                row = dict(latest[li])
                row["wall_ms"] = t
                latest_on_grid.append(row)
        fwd_b = forward_abs(latest_on_grid, latest, 1000)
        start_ms = paths["first_wall_ms"] or 0
        end_ms = paths["last_wall_ms"] or 0
        decision = decide(missed, stale)
        windows.append(
            {
                "raw": str(raw),
                "events": paths["events"],
                "window_ms": [start_ms, end_ms],
                "duration_sec": (end_ms - start_ms) / 1000.0 if end_ms and start_ms else None,
                "poll_ms": args.poll_ms,
                "n_latest": len(latest),
                "n_legacy": len(legacy),
                "latest_per_legacy": (len(latest) / len(legacy)) if legacy else None,
                "legacy_board_age_ms": percentiles([float(r["board_age_ms"]) for r in legacy]),
                "missed_path_between_1s_polls": missed,
                "stale_legacy_view_at_each_latest_event": stale,
                "forward_abs_1s_from_legacy": fwd_a,
                "forward_abs_1s_from_latest_at_same_walls": fwd_b,
                "shadow_read_validation": validate_shadow_reads(legacy, start_ms, end_ms),
                "decision": decision,
            }
        )

    headline = max(windows, key=lambda row: float(row.get("duration_sec") or 0.0))
    report = {
        "phase": "SHADOW-Legacy-1s-vs-Replica-Latest-State",
        "network": False,
        "dryrun_touched": False,
        "live_touched": False,
        "shadow_migrated": False,
        "method_note": (
            "Single-stream replay. Book at wall T is unique, so A/B measures cadence "
            "path loss (what 1s sampling misses between polls), not two concurrent books."
        ),
        "headline": {
            "raw": headline["raw"],
            "decision": headline["decision"],
            "latest_per_legacy": headline["latest_per_legacy"],
            "legacy_board_age_ms": headline["legacy_board_age_ms"],
            "missed_path": {
                k: headline["missed_path_between_1s_polls"][k]
                for k in (
                    "intervals",
                    "updates_between_polls",
                    "touch_changes_between_polls",
                    "mid_range_bp_between_polls",
                    "max_dev_from_legacy_start_bp",
                    "intervals_with_touch_change_rate",
                    "intervals_max_dev_ge_0_5bp",
                    "intervals_max_dev_ge_1_0bp",
                    "intervals_max_dev_ge_2_0bp",
                )
            },
            "stale_view": headline["stale_legacy_view_at_each_latest_event"],
        },
        "windows": windows,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    m = headline["missed_path_between_1s_polls"]
    print(json.dumps({
        "out": str(args.out),
        "choice": headline["decision"]["choice"],
        "latest_per_legacy": headline["latest_per_legacy"],
        "touch_change_rate": m.get("intervals_with_touch_change_rate"),
        "max_dev_p95_bp": (m.get("max_dev_from_legacy_start_bp") or {}).get("p95"),
        "mid_range_p95_bp": (m.get("mid_range_bp_between_polls") or {}).get("p95"),
        "ge_1bp": m.get("intervals_max_dev_ge_1_0bp"),
        "intervals": m.get("intervals"),
        "windows": len(windows),
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
