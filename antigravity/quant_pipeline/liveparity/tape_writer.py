# -*- coding: utf-8 -*-
"""High-frequency L1+exec tape sidecar for liveparity DRYRUN.

Writes under data/mm_research/liveparity_tape/ with hourly rotation and
size/retention caps. Intended to run inside UnifiedDryrunPlatform (no extra
process). WIRE=NO / LIVE=OFF.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

JST = timezone(timedelta(hours=9))

DEFAULT_TAPE_DIR = Path(
    "/home/azureuser/antigravity/data/mm_research/liveparity_tape"
)
# 100–250ms target; default 200ms
DEFAULT_INTERVAL_SEC = 0.20
# Per-file soft cap before forced rotate (~64MB)
DEFAULT_MAX_FILE_BYTES = 64 * 1024 * 1024
# Total tape tree soft cap (~3.5GB) for ~168h at ~200ms cadence
DEFAULT_MAX_TOTAL_BYTES = int(3.5 * 1024 * 1024 * 1024)
DEFAULT_RETENTION_HOURS = 168
# Optional hot override (no process restart): same dir as state JSON
OVERRIDE_FILENAME = "tape_retention_override.json"


class LiveparityTapeWriter:
    """Append-only JSONL tape with date/hour partitions and GC."""

    def __init__(
        self,
        out_dir: Path = DEFAULT_TAPE_DIR,
        interval_sec: float = DEFAULT_INTERVAL_SEC,
        max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
        max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
        retention_hours: int = DEFAULT_RETENTION_HOURS,
        sim_model: str = "liveparity_v1",
    ) -> None:
        self.out_dir = Path(out_dir)
        self.interval_sec = float(interval_sec)
        self.max_file_bytes = int(max_file_bytes)
        self.max_total_bytes = int(max_total_bytes)
        self.retention_hours = int(retention_hours)
        self.sim_model = sim_model
        self.last_write_t = 0.0
        self.rows_written = 0
        self.files_rotated = 0
        self.gc_deleted = 0
        self._fp: Optional[Any] = None
        self._fp_path: Optional[Path] = None
        self._fp_bytes = 0
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self._meta_path = self.out_dir / "tape_writer_state.json"
        self._override_path = self.out_dir / OVERRIDE_FILENAME
        self._apply_override_file()

    def _hour_path(self, now: Optional[float] = None) -> Path:
        ts = datetime.fromtimestamp(now or time.time(), JST)
        d = self.out_dir / f"date={ts.strftime('%Y-%m-%d')}"
        d.mkdir(parents=True, exist_ok=True)
        return d / f"hour={ts.strftime('%H')}.jsonl"

    def _ensure_fp(self, now: float) -> None:
        path = self._hour_path(now)
        if self._fp is not None and self._fp_path == path and self._fp_bytes < self.max_file_bytes:
            return
        if self._fp is not None:
            try:
                self._fp.close()
            except Exception:
                pass
            self._fp = None
            if self._fp_path is not None and self._fp_path != path:
                self.files_rotated += 1
        # size overflow within same hour → part file
        if path.exists() and path.stat().st_size >= self.max_file_bytes:
            part = 1
            while True:
                cand = path.with_name(f"{path.stem}.part{part}.jsonl")
                if not cand.exists() or cand.stat().st_size < self.max_file_bytes:
                    path = cand
                    break
                part += 1
            self.files_rotated += 1
        self._fp = path.open("a", encoding="utf-8")
        self._fp_path = path
        self._fp_bytes = path.stat().st_size if path.exists() else 0

    def maybe_write(
        self,
        now: float,
        *,
        bb: float,
        ba: float,
        mid: float,
        bb_sz: float = 0.0,
        ba_sz: float = 0.0,
        spread_bp: float = 0.0,
        micro_skew_bp: float = 0.0,
        tick_execs: Optional[List[Dict[str, Any]]] = None,
        bids_top: Optional[List[Dict[str, float]]] = None,
        asks_top: Optional[List[Dict[str, float]]] = None,
        liveparity_counters: Optional[Dict[str, Any]] = None,
        force: bool = False,
    ) -> bool:
        if not force and (now - self.last_write_t) < self.interval_sec:
            return False
        self._ensure_fp(now)
        assert self._fp is not None
        row = {
            "wall_ms": int(now * 1000),
            "ts_jst": datetime.fromtimestamp(now, JST).isoformat(),
            "sim_model": self.sim_model,
            "bb": bb,
            "ba": ba,
            "mid": mid,
            "bb_sz": bb_sz,
            "ba_sz": ba_sz,
            "spread_bp": spread_bp,
            "micro_skew_bp": micro_skew_bp,
            "prints": list(tick_execs or [])[:32],
            "bids_top": list(bids_top or [])[:5],
            "asks_top": list(asks_top or [])[:5],
            "liveparity": dict(liveparity_counters or {}),
        }
        line = json.dumps(row, ensure_ascii=False) + "\n"
        self._fp.write(line)
        # Flush often; fdatasync sparingly (2 vCPU / CPUQuota defence)
        if self.rows_written % 5 == 0:
            self._fp.flush()
        if self.rows_written % 50 == 0:
            try:
                self._fp.flush()
                os.fdatasync(self._fp.fileno())
            except Exception:
                pass
        self._fp_bytes += len(line.encode("utf-8"))
        self.rows_written += 1
        self.last_write_t = now
        if self.rows_written % 500 == 0:
            self.gc()
            self.write_state()
        return True

    def _apply_override_file(self) -> None:
        """Hot-reload retention/size caps from override JSON if present."""
        path = getattr(self, "_override_path", None)
        if path is None or not path.exists():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        if "retention_hours" in raw:
            try:
                rh = int(raw["retention_hours"])
                if rh > 0:
                    self.retention_hours = rh
            except Exception:
                pass
        if "max_total_bytes" in raw:
            try:
                mb = int(raw["max_total_bytes"])
                if mb > 0:
                    self.max_total_bytes = mb
            except Exception:
                pass

    def gc(self) -> None:
        """Drop old partitions and enforce total size cap (oldest first)."""
        self._apply_override_file()
        cutoff = time.time() - self.retention_hours * 3600.0
        files: List[Path] = sorted(self.out_dir.rglob("*.jsonl"))
        # retention by mtime
        for f in list(files):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink(missing_ok=True)
                    self.gc_deleted += 1
                    files.remove(f)
            except Exception:
                continue
        # total size cap
        sizes = []
        total = 0
        for f in files:
            try:
                sz = f.stat().st_size
            except Exception:
                continue
            sizes.append((f.stat().st_mtime, f, sz))
            total += sz
        if total <= self.max_total_bytes:
            return
        sizes.sort()  # oldest first
        for _mtime, f, sz in sizes:
            if total <= self.max_total_bytes:
                break
            try:
                f.unlink(missing_ok=True)
                total -= sz
                self.gc_deleted += 1
            except Exception:
                continue

    def write_state(self) -> None:
        self._apply_override_file()
        payload = {
            "ts_jst": datetime.now(JST).isoformat(),
            "rows_written": self.rows_written,
            "files_rotated": self.files_rotated,
            "gc_deleted": self.gc_deleted,
            "interval_sec": self.interval_sec,
            "max_file_bytes": self.max_file_bytes,
            "max_total_bytes": self.max_total_bytes,
            "retention_hours": self.retention_hours,
            "current_file": str(self._fp_path) if self._fp_path else None,
            "sim_model": self.sim_model,
        }
        try:
            self._meta_path.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
        except Exception:
            pass

    def close(self) -> None:
        self.write_state()
        if self._fp is not None:
            try:
                self._fp.close()
            except Exception:
                pass
            self._fp = None
