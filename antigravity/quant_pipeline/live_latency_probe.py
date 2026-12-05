"""LIVE latency baseline probe (Phase 0) — measurement only.

Hot path: put_nowait of a small dict. No sync disk I/O, no string formatting
in the trading loop. Drop-on-full so LIVE never blocks on logging.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from queue import Empty, Full, SimpleQueue
from typing import Any, Dict, Optional

JST = timezone(timedelta(hours=9))

DEFAULT_LAT_PATH = Path(
    os.environ.get(
        "TF2BP_LIVE_LATENCY_JSONL",
        "/home/azureuser/antigravity/data/mm_research/tf2bp_live_latency_baseline.jsonl",
    )
)
DEFAULT_SYS_PATH = Path(
    os.environ.get(
        "TF2BP_LIVE_SYS_JSONL",
        "/home/azureuser/antigravity/data/mm_research/tf2bp_live_sys_metrics.jsonl",
    )
)


def mono_ns() -> int:
    return time.perf_counter_ns()


def wall_ns() -> int:
    return time.time_ns()


def wall_jst() -> str:
    return datetime.now(JST).isoformat(timespec="milliseconds")


def _ms(a: Optional[int], b: Optional[int]) -> Optional[float]:
    if a is None or b is None:
        return None
    return (a - b) / 1_000_000.0


class LiveLatencyProbe:
    """Async JSONL writer for per-loop / per-order latency records."""

    def __init__(
        self,
        path: Path = DEFAULT_LAT_PATH,
        *,
        max_queued: int = 20_000,
        enabled: bool = True,
    ) -> None:
        self.path = Path(path)
        self.max_queued = int(max_queued)
        self.enabled = bool(enabled)
        self._q: SimpleQueue = SimpleQueue()
        self._queued = 0
        self._lock = threading.Lock()
        self.dropped = 0
        self.written = 0
        self._stop = threading.Event()
        self._worker: Optional[threading.Thread] = None
        self._seq = 0
        if self.enabled:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._worker = threading.Thread(
                target=self._writer_loop, name="LiveLatencyProbeWriter", daemon=True
            )
            self._worker.start()

    def next_event_id(self) -> str:
        with self._lock:
            self._seq += 1
            seq = self._seq
        return f"e{seq}_{wall_ns()}"

    def emit(self, record: Dict[str, Any]) -> None:
        if not self.enabled:
            return
        try:
            with self._lock:
                if self._queued >= self.max_queued:
                    self.dropped += 1
                    return
                self._queued += 1
            self._q.put_nowait(record)
        except Exception:
            with self._lock:
                self.dropped += 1
                if self._queued > 0:
                    self._queued -= 1

    def emit_loop(
        self,
        *,
        event_id: str,
        loop_kind: str,
        t: Dict[str, Optional[int]],
        wall: Dict[str, Optional[int]],
        mid: Optional[float] = None,
        action: Optional[str] = None,
        reason: Optional[str] = None,
        source_exec_ts: Optional[str] = None,
        market_age_ms: Optional[float] = None,
        book_age_ms: Optional[float] = None,
        feature_age_ms: Optional[float] = None,
        integrity: Optional[Dict[str, Any]] = None,
        run_id: Optional[str] = None,
        acceptance_id: Optional[str] = None,
        http_429: bool = False,
        fetch_error: Optional[str] = None,
    ) -> None:
        t0 = t.get("t0")
        t1 = t.get("t1")
        t2 = t.get("t2")
        t3 = t.get("t3")
        t4 = t.get("t4")
        t5 = t.get("t5")
        t6 = t.get("t6")
        t7 = t.get("t7")
        t8 = t.get("t8")
        row: Dict[str, Any] = {
            "record_type": "loop",
            "event_id": event_id,
            "sequence_id": event_id,
            "loop_kind": loop_kind,
            "run_id": run_id,
            "ts_jst": wall_jst(),
            "wall_ns": wall.get("t0") or wall_ns(),
            "source_timestamp": source_exec_ts,
            "receive_wall_ns": wall.get("t0"),
            "mid": mid,
            "action": action,
            "reason": reason,
            "acceptance_id": acceptance_id,
            "http_429": http_429,
            "fetch_error": fetch_error,
            "market_age_ms": market_age_ms,
            "book_age_ms": book_age_ms,
            "feature_age_ms": feature_age_ms,
            "t0_ns": t0,
            "t1_ns": t1,
            "t2_ns": t2,
            "t3_ns": t3,
            "t4_ns": t4,
            "t5_ns": t5,
            "t6_ns": t6,
            "t7_ns": t7,
            "t8_ns": t8,
            "feed_decode_ms": _ms(t1, t0),
            "book_update_ms": _ms(t2, t1),
            "feature_compute_ms": _ms(t3, t2),
            "live_handoff_ms": _ms(t4, t3),
            "strategy_compute_ms": _ms(t5, t4),
            "fusion_risk_ms": _ms(t6, t5),
            "execution_handoff_ms": _ms(t7, t6),
            "exchange_response_ms": _ms(t8, t7),
            "decision_latency_ms": _ms(t5, t0),
            "internal_execution_latency_ms": _ms(t7, t0),
            "exchange_roundtrip_ms": _ms(t8, t7),
            "total_observed_latency_ms": _ms(t8, t0),
            "integrity": integrity or {},
            "fusion_present": False,
            "feed_kind": "REST_POLL",
        }
        self.emit(row)

    def _writer_loop(self) -> None:
        buf = []
        last_flush = time.time()
        while not self._stop.is_set() or not self._q.empty():
            try:
                item = self._q.get(timeout=0.25)
                with self._lock:
                    if self._queued > 0:
                        self._queued -= 1
                buf.append(item)
            except Empty:
                pass
            now = time.time()
            if buf and (len(buf) >= 64 or now - last_flush >= 1.0 or self._stop.is_set()):
                try:
                    with self.path.open("a", encoding="utf-8") as f:
                        for rec in buf:
                            f.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
                    self.written += len(buf)
                except Exception:
                    pass
                buf.clear()
                last_flush = now

    def stop(self) -> None:
        self._stop.set()
        if self._worker is not None:
            self._worker.join(timeout=3.0)


class LiveSysMetricsSampler:
    """Background host/coworker sampler. Never starts/stops other workers."""

    def __init__(
        self,
        path: Path = DEFAULT_SYS_PATH,
        *,
        interval_sec: float = 2.0,
        enabled: bool = True,
    ) -> None:
        self.path = Path(path)
        self.interval_sec = float(interval_sec)
        self.enabled = bool(enabled)
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.written = 0
        if self.enabled:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._thread = threading.Thread(
                target=self._loop, name="LiveSysMetricsSampler", daemon=True
            )
            self._thread.start()

    @staticmethod
    def _read_mem_available_mb() -> Optional[float]:
        try:
            with open("/proc/meminfo", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("MemAvailable:"):
                        return int(line.split()[1]) / 1024.0
        except Exception:
            return None
        return None

    @staticmethod
    def _read_loadavg() -> Optional[tuple]:
        try:
            with open("/proc/loadavg", "r", encoding="utf-8") as f:
                parts = f.read().split()
            return float(parts[0]), float(parts[1]), float(parts[2])
        except Exception:
            return None

    @staticmethod
    def _self_rss_mb() -> Optional[float]:
        try:
            with open("/proc/self/status", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        return int(line.split()[1]) / 1024.0
        except Exception:
            return None
        return None

    @staticmethod
    def _cpu_times() -> Optional[tuple]:
        try:
            with open("/proc/stat", "r", encoding="utf-8") as f:
                parts = f.readline().split()
            # user nice system idle iowait irq softirq
            nums = [float(x) for x in parts[1:8]]
            idle = nums[3] + (nums[4] if len(nums) > 4 else 0.0)
            total = sum(nums)
            return idle, total
        except Exception:
            return None

    @staticmethod
    def _coworker_flags() -> Dict[str, Any]:
        shadow = False
        dryrun = False
        hourly = False
        n_ag = 0
        try:
            for entry in Path("/proc").iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    cmd = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode(
                        "utf-8", errors="replace"
                    )
                except OSError:
                    continue
                if "antigravity" in cmd or "tf2bp" in cmd:
                    n_ag += 1
                if "tf2bp_shadow_research" in cmd:
                    shadow = True
                if "run_dryrun_umm_tf2bp" in cmd:
                    dryrun = True
                if "hourly_dryrun_reporter" in cmd or "hourly_live_prep" in cmd:
                    hourly = True
        except Exception:
            pass
        return {
            "shadow_alive": shadow,
            "dryrun_alive": dryrun,
            "hourly_reporter_alive": hourly,
            "antigravity_proc_count": n_ag,
        }

    def _loop(self) -> None:
        prev = self._cpu_times()
        while not self._stop.wait(self.interval_sec):
            idle_total = self._cpu_times()
            cpu_pct = None
            if prev and idle_total:
                d_idle = idle_total[0] - prev[0]
                d_total = idle_total[1] - prev[1]
                if d_total > 0:
                    cpu_pct = max(0.0, min(100.0, (1.0 - d_idle / d_total) * 100.0))
            prev = idle_total
            load = self._read_loadavg()
            row = {
                "record_type": "sys",
                "ts_jst": wall_jst(),
                "wall_ns": wall_ns(),
                "cpu_pct": None if cpu_pct is None else round(cpu_pct, 2),
                "load1": None if not load else load[0],
                "load5": None if not load else load[1],
                "load15": None if not load else load[2],
                "mem_available_mb": self._read_mem_available_mb(),
                "rss_mb": self._self_rss_mb(),
                **self._coworker_flags(),
            }
            try:
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
                self.written += 1
            except Exception:
                pass

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)


# Optional process-global hooks used by BitFlyerClient without changing order semantics.
_ORDER_ACK_HOOK = None


def set_order_ack_hook(hook) -> None:
    global _ORDER_ACK_HOOK
    _ORDER_ACK_HOOK = hook


def notify_order_ack(payload: Dict[str, Any]) -> None:
    hook = _ORDER_ACK_HOOK
    if hook is None:
        return
    try:
        hook(payload)
    except Exception:
        pass
