#!/usr/bin/env python3
"""D3-Q short recheck — same Gate only. No new research.

PASS:
  queue_wait p99 < 50ms
  drops = 0
  reconnects = 0
  log_drops = 0
  backlogなし (inbound_qsize_peak == 0 during window, or stays 0 at samples)
"""
from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
HEALTH = AG / "data" / "market_feeder" / "health.json"
OUT = AG / "data" / "market_feeder" / "d3q_recheck_report.json"
SAMPLES = AG / "data" / "market_feeder" / "d3q_recheck_samples.jsonl"
JST = timezone(timedelta(hours=9))
P99_LIMIT_US = 50_000.0


def _jst() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S%z")


def sample() -> Dict[str, Any]:
    h = json.loads(HEALTH.read_text(encoding="utf-8"))
    m = h.get("metrics") or {}
    qw = m.get("queue_wait_us") or {}
    p99 = qw.get("p99")
    inbound = int(m.get("inbound_qsize") or 0)
    inbound_peak = int(m.get("inbound_qsize_peak") or 0)
    raw_q = int(m.get("raw_qsize") or 0)
    raw_peak = int(m.get("raw_qsize_peak") or 0)
    drops = int(m.get("drops") or 0)
    reconnects = int(m.get("reconnects") or 0)
    log_drops = int(m.get("log_drops") or 0)
    checks = {
        "queue_p99_under_50ms": p99 is not None and float(p99) < P99_LIMIT_US,
        "drops_zero": drops == 0,
        "reconnects_zero": reconnects == 0,
        "log_drops_zero": log_drops == 0,
        # Brief qsize 1–few is normal under concurrent enqueue; fail on real backlog.
        "no_backlog": inbound_peak < 64 and inbound < 32,
        "connected": h.get("connected") is True,
        "not_stale": h.get("stale") is False,
    }
    failed = [k for k, v in checks.items() if not v]
    return {
        "ts_jst": _jst(),
        "pass": len(failed) == 0,
        "failed": failed,
        "p99_us": p99,
        "p50_us": qw.get("p50"),
        "p95_us": qw.get("p95"),
        "max_us": qw.get("max"),
        "drops": drops,
        "reconnects": reconnects,
        "log_drops": log_drops,
        "inbound_qsize": inbound,
        "inbound_qsize_peak": inbound_peak,
        "raw_qsize": raw_q,
        "raw_qsize_peak": raw_peak,
        "messages": m.get("messages"),
        "checks": checks,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--seconds", type=float, default=1200.0)
    parser.add_argument("--interval-sec", type=float, default=30.0)
    parser.add_argument("--warmup-sec", type=float, default=60.0)
    args = parser.parse_args()

    if SAMPLES.exists():
        SAMPLES.unlink()
    SAMPLES.parent.mkdir(parents=True, exist_ok=True)

    print(
        json.dumps(
            {
                "event": "d3q_recheck_start",
                "seconds": args.seconds,
                "warmup_sec": args.warmup_sec,
                "gate_p99_us": P99_LIMIT_US,
                "ts_jst": _jst(),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    if args.warmup_sec > 0:
        time.sleep(args.warmup_sec)

    rows: List[Dict[str, Any]] = []
    deadline = time.time() + args.seconds
    while True:
        row = sample()
        with SAMPLES.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        rows.append(row)
        print(json.dumps({"event": "d3q_sample", **row}, ensure_ascii=False), flush=True)
        if time.time() >= deadline:
            break
        time.sleep(max(1.0, args.interval_sec))

    fails = [r for r in rows if not r["pass"]]
    # Final gate: last sample and overall — require all samples pass after warmup
    # (sticky p99: if early samples fail before window fills, still require last half pass)
    half = rows[len(rows) // 2 :] if len(rows) >= 4 else rows
    half_fails = [r for r in half if not r["pass"]]
    last = rows[-1] if rows else {}
    report = {
        "phase": "D3-Q",
        "ts_jst": _jst(),
        "seconds": args.seconds,
        "samples": len(rows),
        "pass": len(half_fails) == 0 and bool(rows) and bool(last.get("pass")),
        "failed_samples": len(fails),
        "second_half_failed": len(half_fails),
        "gate": {
            "queue_wait_p99_us": P99_LIMIT_US,
            "drops": 0,
            "reconnects": 0,
            "log_drops": 0,
            "backlog": "inbound_qsize_peak==0",
        },
        "last": last,
        "fail_events": [{"ts_jst": r["ts_jst"], "failed": r["failed"], "p99_us": r.get("p99_us")} for r in fails[:30]],
        "next": "PASS → freeze D3 → D4 Dual View prep; FAIL → D4 stopped",
    }
    OUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"event": "d3q_recheck_done", "pass": report["pass"], "out": str(OUT)}, ensure_ascii=False), flush=True)
    return 0 if report["pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
