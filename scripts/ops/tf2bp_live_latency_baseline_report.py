#!/usr/bin/env python3
"""Offline report for TF2BP LIVE latency baseline JSONL (Phase 0)."""
from __future__ import annotations

import argparse
import json
import math
import statistics
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

JST = timezone(timedelta(hours=9))
AG = Path("/home/azureuser/antigravity")
DEFAULT_LAT = AG / "data" / "mm_research" / "tf2bp_live_latency_baseline.jsonl"
DEFAULT_SYS = AG / "data" / "mm_research" / "tf2bp_live_sys_metrics.jsonl"
METRICS = [
    "feed_decode_ms",
    "book_update_ms",
    "feature_compute_ms",
    "live_handoff_ms",
    "strategy_compute_ms",
    "fusion_risk_ms",
    "execution_handoff_ms",
    "exchange_response_ms",
    "decision_latency_ms",
    "internal_execution_latency_ms",
    "exchange_roundtrip_ms",
    "total_observed_latency_ms",
    "market_age_ms",
]


def _pct(xs: List[float], p: float) -> Optional[float]:
    if not xs:
        return None
    ys = sorted(xs)
    if len(ys) == 1:
        return ys[0]
    k = (len(ys) - 1) * (p / 100.0)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return ys[int(k)]
    return ys[f] * (c - k) + ys[c] * (k - f)


def summarize(xs: List[float]) -> Dict[str, Any]:
    if not xs:
        return {"count": 0}
    return {
        "count": len(xs),
        "min": round(min(xs), 4),
        "mean": round(statistics.fmean(xs), 4),
        "p50": round(_pct(xs, 50) or 0.0, 4),
        "p95": round(_pct(xs, 95) or 0.0, 4),
        "p99": round(_pct(xs, 99) or 0.0, 4),
        "p99_9": round(_pct(xs, 99.9) or 0.0, 4),
        "max": round(max(xs), 4),
    }


def load_jsonl(path: Path) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if not path.exists():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def nearest_sys(sys_rows: List[Dict[str, Any]], wall: Optional[int]) -> Optional[Dict[str, Any]]:
    if wall is None or not sys_rows:
        return None
    best = None
    best_d = None
    for s in sys_rows:
        sw = s.get("wall_ns")
        if sw is None:
            continue
        d = abs(int(sw) - int(wall))
        if best_d is None or d < best_d:
            best_d = d
            best = s
    return best


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lat", type=Path, default=DEFAULT_LAT)
    ap.add_argument("--sys", type=Path, default=DEFAULT_SYS)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--spike-ms", type=float, default=200.0)
    args = ap.parse_args()

    lat_rows = [r for r in load_jsonl(args.lat) if r.get("record_type") == "loop"]
    sys_rows = [r for r in load_jsonl(args.sys) if r.get("record_type") == "sys"]

    by_kind: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in lat_rows:
        by_kind[str(r.get("loop_kind") or "unknown")].append(r)

    stats: Dict[str, Any] = {}
    for metric in METRICS:
        vals = [float(r[metric]) for r in lat_rows if r.get(metric) is not None]
        stats[metric] = summarize(vals)

    kind_stats: Dict[str, Any] = {}
    for kind, rows in by_kind.items():
        kind_stats[kind] = {
            "count": len(rows),
            "decision_latency_ms": summarize(
                [float(r["decision_latency_ms"]) for r in rows if r.get("decision_latency_ms") is not None]
            ),
            "internal_execution_latency_ms": summarize(
                [
                    float(r["internal_execution_latency_ms"])
                    for r in rows
                    if r.get("internal_execution_latency_ms") is not None
                ]
            ),
            "market_age_ms": summarize(
                [float(r["market_age_ms"]) for r in rows if r.get("market_age_ms") is not None]
            ),
        }

    spikes = []
    for r in lat_rows:
        d = r.get("decision_latency_ms")
        ie = r.get("internal_execution_latency_ms")
        tot = r.get("total_observed_latency_ms")
        score = max([x for x in (d, ie, tot) if x is not None] or [0.0])
        if score >= args.spike_ms:
            sys_n = nearest_sys(sys_rows, r.get("wall_ns") or r.get("receive_wall_ns"))
            spikes.append(
                {
                    "ts_jst": r.get("ts_jst"),
                    "event_id": r.get("event_id"),
                    "loop_kind": r.get("loop_kind"),
                    "decision_latency_ms": d,
                    "internal_execution_latency_ms": ie,
                    "total_observed_latency_ms": tot,
                    "market_age_ms": r.get("market_age_ms"),
                    "sys": {
                        k: (sys_n or {}).get(k)
                        for k in (
                            "cpu_pct",
                            "load1",
                            "mem_available_mb",
                            "shadow_alive",
                            "dryrun_alive",
                            "hourly_reporter_alive",
                        )
                    },
                }
            )
    spikes.sort(key=lambda x: float(x.get("decision_latency_ms") or 0), reverse=True)

    integrity = {
        "duplicate_board": sum(1 for r in lat_rows if (r.get("integrity") or {}).get("duplicate_board")),
        "mid_reversal_or_jump": sum(
            1 for r in lat_rows if (r.get("integrity") or {}).get("mid_reversal")
        ),
        "http_429": sum(1 for r in lat_rows if r.get("http_429")),
        "fetch_error": sum(1 for r in lat_rows if r.get("fetch_error")),
        "note": "REST feed has no exchange sequence; sequence-gap N/A",
    }

    sys_summary = {
        "count": len(sys_rows),
        "cpu_pct": summarize([float(r["cpu_pct"]) for r in sys_rows if r.get("cpu_pct") is not None]),
        "load1": summarize([float(r["load1"]) for r in sys_rows if r.get("load1") is not None]),
        "mem_available_mb": summarize(
            [float(r["mem_available_mb"]) for r in sys_rows if r.get("mem_available_mb") is not None]
        ),
        "shadow_alive_frac": (
            sum(1 for r in sys_rows if r.get("shadow_alive")) / len(sys_rows) if sys_rows else None
        ),
        "dryrun_alive_frac": (
            sum(1 for r in sys_rows if r.get("dryrun_alive")) / len(sys_rows) if sys_rows else None
        ),
    }

    report = {
        "title": "TF2BP LIVE latency baseline Phase 0",
        "ts_jst": datetime.now(JST).isoformat(timespec="seconds"),
        "lat_path": str(args.lat),
        "sys_path": str(args.sys),
        "n_loop_records": len(lat_rows),
        "loop_kind_counts": {k: len(v) for k, v in by_kind.items()},
        "latency_stats": stats,
        "by_loop_kind": kind_stats,
        "integrity": integrity,
        "sys_summary": sys_summary,
        "spikes_ge_ms": args.spike_ms,
        "spikes_top": spikes[:50],
        "feed_kind": "REST_POLL",
        "fusion_present": False,
        "evaluation_note": (
            "Measurement only. No optimization applied. "
            "Focus p99/p99.9/max of decision_latency, internal_execution_latency, market_age."
        ),
    }

    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    out = args.out or (
        AG
        / "data"
        / "mm_research"
        / "daily"
        / f"{datetime.now(JST).strftime('%Y-%m-%d')}_tf2bp_live_latency_baseline_report.json"
    )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text + "\n", encoding="utf-8")
    print(f"\nwrote {out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
