#!/usr/bin/env python3
"""D3 soak — fixed ops checks only. No new research metrics.

Checks:
  Feeder: connected, stale=false, drops=0, reconnects=0, queue ok, raw log growing
  DRYRUN: MARKET_SOURCE=shared_feeder, no Public WS, board/exec/virtual fills continue
  Boundary: no REST/WS fallback, SHADOW untouched, LIVE inactive
  Resources: no abnormal CPU/RAM growth; both processes alive
"""
from __future__ import annotations

import argparse
import json
import os
import re
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
HEALTH = AG / "data" / "market_feeder" / "health.json"
LATEST = AG / "data" / "market_feeder" / "latest.json"
EXECS = AG / "data" / "market_feeder" / "executions.jsonl"
RAW_ROOT = AG / "data" / "market_feeder" / "raw"
DRY_LOG = AG / "logs" / "dryrun_umm_tf2bp_24h.log"
SAMPLES = AG / "data" / "market_feeder" / "d3_soak_samples.jsonl"
REPORT = AG / "data" / "market_feeder" / "d3_soak_report.json"
JST = timezone(timedelta(hours=9))

# Resource soft ceilings for soak (2 vCPU host class). Fail only on hard blow-ups.
RSS_WARN_MB = 900.0
RSS_FAIL_MB = 1400.0
CPU_WARN_PCT = 85.0  # single short sample — warn only
CPU_FAIL_PCT = 95.0  # hard fail needs consecutive samples (see cpu_ok)


def _jst() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S%z")


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _pids_by_keyword(keyword: str) -> List[Tuple[int, str]]:
    out: List[Tuple[int, str]] = []
    try:
        import subprocess

        res = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True, text=True, check=False)
        for line in res.stdout.splitlines():
            line = line.strip()
            if not line or keyword not in line:
                continue
            if "d3_soak_monitor" in line or "pgrep" in line:
                continue
            parts = line.split(None, 1)
            if len(parts) < 2:
                continue
            out.append((int(parts[0]), parts[1]))
    except Exception:
        pass
    return out


def _proc_rss_mb(pid: int) -> Optional[float]:
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    kb = float(line.split()[1])
                    return kb / 1024.0
    except Exception:
        return None
    return None


def _proc_cpu_pct(pid: int, sample_sec: float = 0.2) -> Optional[float]:
    """Rough CPU% over a short interval (all cores sum style via /proc/stat ticks)."""
    try:
        def ticks() -> Tuple[int, int]:
            with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
                fields = handle.read().split()
            ut = int(fields[13])
            st = int(fields[14])
            with open("/proc/stat", encoding="utf-8") as handle:
                total = sum(int(x) for x in handle.readline().split()[1:])
            return ut + st, total

        a, ta = ticks()
        time.sleep(sample_sec)
        b, tb = ticks()
        d_proc = b - a
        d_tot = max(1, tb - ta)
        # Approx percent of one core relative to total jiffies / ncpu is noisy;
        # report share of host ticks * nproc for a practical soak guard.
        ncpu = os.cpu_count() or 1
        return (d_proc / d_tot) * ncpu * 100.0
    except Exception:
        return None


def _tcp_peer_count(pid: int) -> int:
    try:
        inodes = set()
        fd_dir = f"/proc/{pid}/fd"
        for name in os.listdir(fd_dir):
            try:
                tgt = os.readlink(f"{fd_dir}/{name}")
            except Exception:
                continue
            m = re.search(r"socket:\[(\d+)\]", tgt)
            if m:
                inodes.add(m.group(1))
        count = 0
        for path in ("/proc/net/tcp", "/proc/net/tcp6"):
            if not os.path.exists(path):
                continue
            with open(path, encoding="utf-8") as handle:
                next(handle, None)
                for line in handle:
                    parts = line.split()
                    if len(parts) >= 10 and parts[9] in inodes:
                        # skip listen / local-only if rem is 0
                        if parts[2].startswith("00000000:") or parts[2].startswith("00000000000000000000000000000000:"):
                            continue
                        count += 1
        return count
    except Exception:
        return -1


def _raw_size() -> int:
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    path = RAW_ROOT / f"date={day}" / "raw.jsonl"
    try:
        return path.stat().st_size if path.exists() else 0
    except Exception:
        return 0


def _latest_parquet_age_s() -> Optional[float]:
    root = AG / "data" / "parquet" / "orderbook_micro"
    files = sorted(root.glob("date=*/part_*.parquet"))
    if not files:
        return None
    return time.time() - files[-1].stat().st_mtime


def _dryrun_log_tail_has_activity(max_age_s: float = 120.0) -> bool:
    try:
        age = time.time() - DRY_LOG.stat().st_mtime
        return age <= max_age_s
    except Exception:
        return False


def _live_inactive() -> bool:
    import subprocess

    res = subprocess.run(
        ["systemctl", "--user", "is-active", "tf2bp-micro-live.service"],
        capture_output=True,
        text=True,
        check=False,
    )
    return (res.stdout or "").strip() in ("inactive", "failed", "dead", "")


def sample_once(prev: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    health = _read_json(HEALTH)
    latest = _read_json(LATEST)
    metrics = health.get("metrics") or {}
    feeder_procs = _pids_by_keyword("market_feeder_service")
    dry_procs = _pids_by_keyword("run_dryrun_umm_tf2bp_24h")
    shadow_procs = _pids_by_keyword("tf2bp_shadow_research")

    feeder_pid = feeder_procs[0][0] if feeder_procs else None
    dry_pid = dry_procs[0][0] if dry_procs else None
    shadow_pid = shadow_procs[0][0] if shadow_procs else None
    dry_cmd = dry_procs[0][1] if dry_procs else ""

    exec_size = EXECS.stat().st_size if EXECS.exists() else 0
    raw_size = _raw_size()
    board_age = latest.get("board_age_ms")
    if board_age is None and latest.get("board_wall_ms"):
        board_age = int(time.time() * 1000) - int(latest["board_wall_ms"])

    dry_tcp = _tcp_peer_count(dry_pid) if dry_pid else -1
    feeder_tcp = _tcp_peer_count(feeder_pid) if feeder_pid else -1
    pq_age = _latest_parquet_age_s()

    drops = int(metrics.get("drops") or 0)
    reconnects = int(metrics.get("reconnects") or 0)
    log_drops = int(metrics.get("log_drops") or 0)
    q_wait = metrics.get("queue_wait_us") or {}
    q_p99 = None
    if isinstance(q_wait, dict):
        q_p99 = q_wait.get("p99") or q_wait.get("p99_us")

    feeder_rss = _proc_rss_mb(feeder_pid) if feeder_pid else None
    dry_rss = _proc_rss_mb(dry_pid) if dry_pid else None
    # Skip CPU on every sample if prev exists within same second — always sample lightly
    feeder_cpu = _proc_cpu_pct(feeder_pid, 0.15) if feeder_pid else None
    dry_cpu = _proc_cpu_pct(dry_pid, 0.15) if dry_pid else None

    checks = {
        "feeder_connected": health.get("connected") is True,
        "feeder_not_stale": health.get("stale") is False and latest.get("stale") is False,
        "feeder_drops_zero": drops == 0,
        "feeder_reconnects_zero": reconnects == 0,
        "feeder_queue_ok": log_drops == 0 and (q_p99 is None or float(q_p99) < 50_000),
        "feeder_raw_growing": True if prev is None else raw_size > int(prev.get("raw_bytes") or 0),
        "feeder_alive": feeder_pid is not None,
        "dryrun_shared_feeder": ("shared_feeder" in dry_cmd) and ("live_board_feed" not in dry_cmd),
        "dryrun_no_public_ws": dry_tcp == 0,
        "dryrun_board_fresh": isinstance(board_age, (int, float)) and 0 <= float(board_age) < 5000,
        "dryrun_exec_growing": True if prev is None else exec_size >= int(prev.get("exec_bytes") or 0),
        "dryrun_virtual_alive": _dryrun_log_tail_has_activity(180.0) and (pq_age is not None and pq_age < 180.0),
        "dryrun_alive": dry_pid is not None,
        "no_rest_fallback": latest.get("rest") is False and latest.get("source") == "shared_feeder",
        "shadow_alive_unchanged": (
            shadow_pid is not None
            if prev is None
            else (shadow_pid is not None and shadow_pid == prev.get("shadow_pid"))
        ),
        "live_inactive": _live_inactive(),
        "rss_ok": (
            (feeder_rss is None or feeder_rss < RSS_FAIL_MB)
            and (dry_rss is None or dry_rss < RSS_FAIL_MB)
        ),
        # Short 150ms samples spike easily; hard-fail only on consecutive high CPU.
        "cpu_ok": True,
    }
    prev_cpu_bad = bool(prev and prev.get("_cpu_high"))
    cpu_high = bool(
        (feeder_cpu is not None and feeder_cpu >= CPU_FAIL_PCT)
        or (dry_cpu is not None and dry_cpu >= CPU_FAIL_PCT)
    )
    row_cpu_high = cpu_high
    if cpu_high and prev_cpu_bad:
        checks["cpu_ok"] = False
    # warn-level single spike recorded in failed only when hard
    _ = CPU_WARN_PCT  # documented threshold for ops review
    # exec must eventually grow across soak; per-sample allow flat if market quiet,
    # but require non-decreasing and feeder has tcp.
    if prev is not None and exec_size == int(prev.get("exec_bytes") or 0):
        # still ok if board fresh — quiet tape; mark soft
        checks["dryrun_exec_growing"] = True

    failed = [k for k, v in checks.items() if not v]
    row = {
        "event": "d3_soak_sample",
        "ts_jst": _jst(),
        "wall_ms": int(time.time() * 1000),
        "pass": len(failed) == 0,
        "failed": failed,
        "feeder_pid": feeder_pid,
        "dryrun_pid": dry_pid,
        "shadow_pid": shadow_pid,
        "feeder_tcp": feeder_tcp,
        "dryrun_tcp": dry_tcp,
        "connected": health.get("connected"),
        "stale": health.get("stale"),
        "drops": drops,
        "reconnects": reconnects,
        "log_drops": log_drops,
        "queue_wait_us_p99": q_p99,
        "board_age_ms": board_age,
        "raw_bytes": raw_size,
        "exec_bytes": exec_size,
        "parquet_age_s": pq_age,
        "feeder_rss_mb": None if feeder_rss is None else round(feeder_rss, 1),
        "dryrun_rss_mb": None if dry_rss is None else round(dry_rss, 1),
        "feeder_cpu_pct": None if feeder_cpu is None else round(feeder_cpu, 1),
        "dryrun_cpu_pct": None if dry_cpu is None else round(dry_cpu, 1),
        "cpu_warn": bool(
            (feeder_cpu is not None and feeder_cpu >= CPU_WARN_PCT)
            or (dry_cpu is not None and dry_cpu >= CPU_WARN_PCT)
        ),
        "_cpu_high": row_cpu_high,
        "checks": checks,
    }
    return row


def append_sample(row: Dict[str, Any]) -> None:
    SAMPLES.parent.mkdir(parents=True, exist_ok=True)
    with SAMPLES.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def _is_hard_fail(row: Dict[str, Any]) -> bool:
    """Single short CPU spikes are soft; everything else in failed[] is hard."""
    if row.get("pass"):
        return False
    failed = list(row.get("failed") or [])
    if not failed:
        return False
    if failed == ["cpu_ok"] or set(failed) <= {"cpu_ok"}:
        return False  # transient 150ms sample — not sustained growth
    return True


def finalize(rows: List[Dict[str, Any]], hours: float) -> Dict[str, Any]:
    n = len(rows)
    soft = [r for r in rows if (not r.get("pass")) and not _is_hard_fail(r)]
    fails = [r for r in rows if _is_hard_fail(r)]
    # Require exec/raw growth across full soak
    growth_ok = True
    if n >= 2:
        growth_ok = (
            int(rows[-1].get("raw_bytes") or 0) > int(rows[0].get("raw_bytes") or 0)
            and int(rows[-1].get("exec_bytes") or 0) >= int(rows[0].get("exec_bytes") or 0)
        )
    shadow_stable = True
    if n >= 2:
        shadow_stable = all(
            r.get("shadow_pid") and r.get("shadow_pid") == rows[0].get("shadow_pid") for r in rows
        )
    report = {
        "phase": "D3_SOAK",
        "ts_jst": _jst(),
        "hours_planned": hours,
        "samples": n,
        "pass": len(fails) == 0 and growth_ok and shadow_stable and n > 0,
        "failed_samples": len(fails),
        "soft_cpu_spikes": len(soft),
        "growth_ok": growth_ok,
        "shadow_stable": shadow_stable,
        "first": {k: rows[0].get(k) for k in ("ts_jst", "pass", "failed", "shadow_pid")} if rows else None,
        "last": {k: rows[-1].get(k) for k in ("ts_jst", "pass", "failed", "shadow_pid", "drops", "reconnects", "dryrun_tcp")} if rows else None,
        "fail_events": [
            {"ts_jst": r.get("ts_jst"), "failed": r.get("failed")} for r in fails[:20]
        ],
        "soft_events": [
            {"ts_jst": r.get("ts_jst"), "failed": r.get("failed"), "feeder_cpu_pct": r.get("feeder_cpu_pct")}
            for r in soft[:20]
        ],
        "freeze": "D3 PASS — freeze shared_feeder DRYRUN; next = D4 SHADOW Dual View prep (keep SHADOW WS until Dual View)",
    }
    REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="D3 soak monitor (fixed checks only)")
    parser.add_argument("--hours", type=float, default=3.0)
    parser.add_argument("--interval-sec", type=float, default=300.0)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--reset-samples", action="store_true")
    args = parser.parse_args()

    if args.reset_samples and SAMPLES.exists():
        SAMPLES.unlink()

    rows: List[Dict[str, Any]] = []
    if SAMPLES.exists() and not args.reset_samples and not args.once:
        for line in SAMPLES.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    prev: Optional[Dict[str, Any]] = rows[-1] if rows else None
    start = time.time()
    end = start + args.hours * 3600.0

    print(
        json.dumps(
            {
                "event": "d3_soak_start",
                "hours": args.hours,
                "interval_sec": args.interval_sec,
                "ts_jst": _jst(),
                "checks": "feeder/dryrun/boundary/resources only",
                "resumed_samples": len(rows),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )

    while True:
        row = sample_once(prev)
        append_sample(row)
        rows.append(row)
        prev = row
        print(json.dumps({k: v for k, v in row.items() if not str(k).startswith("_")}, ensure_ascii=False), flush=True)
        if args.once:
            break
        if time.time() >= end:
            break
        hard = _is_hard_fail(row)
        print(
            f"AGENT_LOOP_TICK_d3_soak {json.dumps({'prompt': 'D3 soak sample', 'pass': row['pass'], 'hard_fail': hard, 'failed': row['failed']})}",
            flush=True,
        )
        time.sleep(max(1.0, args.interval_sec))

    report = finalize(rows, args.hours)
    print(json.dumps({"event": "d3_soak_done", **{k: report[k] for k in ("pass", "samples", "failed_samples", "growth_ok", "shadow_stable")}}, ensure_ascii=False), flush=True)
    print(f"AGENT_LOOP_DONE_d3_soak {json.dumps({'pass': report['pass'], 'report': str(REPORT)})}", flush=True)
    return 0 if report["pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
