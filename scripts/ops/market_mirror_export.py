#!/usr/bin/env python3
"""Azure → Market Mirror export (Local Track Phase 3 / Local-1).

Copies FEEDER IPC into a stable mirror directory for rsync to 2017 Mac.
Never opens bitFlyer. Never touches LIVE / DRYRUN / SHADOW processes.

  python3 -m scripts.ops.market_mirror_export --once
  python3 -m scripts.ops.market_mirror_export --loop --interval 1.0

Mirror layout (AGENT_MARKET_ROOT on Mac):
  <mirror>/latest.json
  <mirror>/health.json
  <mirror>/executions.jsonl   # last EXEC_TAIL_BYTES only (bounded)
  <mirror>/mirror_meta.json
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import time
from pathlib import Path

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
SRC = AG / "data" / "market_feeder"
DST = Path(os.environ.get("FEEDER_MIRROR_DIR", str(AG / "data" / "feeder_mirror")))
EXEC_TAIL = int(os.environ.get("FEEDER_MIRROR_EXEC_TAIL_BYTES", str(2_000_000)))


def _atomic_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)


def _tail_copy(src: Path, dst: Path, max_bytes: int) -> int:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if not src.exists():
        dst.write_bytes(b"")
        return 0
    size = src.stat().st_size
    start = max(0, size - max_bytes)
    tmp = dst.with_suffix(dst.suffix + ".tmp")
    with src.open("rb") as rf, tmp.open("wb") as wf:
        rf.seek(start)
        if start > 0:
            rf.readline()  # drop partial
        shutil.copyfileobj(rf, wf)
    os.replace(tmp, dst)
    return size


def export_once() -> dict:
    t0 = time.time()
    DST.mkdir(parents=True, exist_ok=True)
    latest_src = SRC / "latest.json"
    health_src = SRC / "health.json"
    exec_src = SRC / "executions.jsonl"
    if not latest_src.exists() or not health_src.exists():
        raise FileNotFoundError(f"Feeder IPC missing under {SRC}")
    _atomic_copy(latest_src, DST / "latest.json")
    _atomic_copy(health_src, DST / "health.json")
    src_exec_size = _tail_copy(exec_src, DST / "executions.jsonl", EXEC_TAIL)
    meta = {
        "event": "market_mirror_export",
        "ts_unix": time.time(),
        "src": str(SRC),
        "dst": str(DST),
        "exec_src_bytes": src_exec_size,
        "exec_tail_bytes": EXEC_TAIL,
        "elapsed_ms": round((time.time() - t0) * 1000.0, 2),
        "for": "Local-1 2017 MacBook NEWS+Forecast",
        "agent_market_root_hint": str(DST),
    }
    (DST / "mirror_meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return meta


def main() -> int:
    ap = argparse.ArgumentParser(description="Export Feeder IPC mirror for Local nodes")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--interval", type=float, default=1.0)
    args = ap.parse_args()
    if args.loop:
        print(json.dumps({"event": "mirror_loop_start", "dst": str(DST), "interval": args.interval}), flush=True)
        while True:
            try:
                meta = export_once()
                print(json.dumps({"event": "mirror_tick", **{k: meta[k] for k in ("elapsed_ms", "exec_src_bytes", "dst")}}), flush=True)
            except Exception as ex:
                print(json.dumps({"event": "mirror_error", "error": str(ex)}), flush=True)
            time.sleep(max(0.2, args.interval))
    meta = export_once()
    print(json.dumps(meta, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
