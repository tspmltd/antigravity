#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Realtime TF series DRYRUN service entrypoint.

Reads liveparity_tape RO; writes tf_dryrun_ledger.jsonl only.
Does NOT touch unified_ledger / experiment_ledger / feeder / TFL.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

import argparse
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.research.tf_dryrun.engine import (  # noqa: E402
    DEFAULT_HEARTBEAT,
    DEFAULT_LEDGER,
    DEFAULT_OUT_DIR,
    DEFAULT_TAPE_ROOT,
    StrategyEngine,
    append_trades,
    compute_tf_features,
    find_start_index,
    load_recent_chunk,
    peak_rss_mb,
    write_heartbeat,
)
from scripts.research.tf_dryrun.strategies import TF_STRATEGIES  # noqa: E402

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

JST = timezone(timedelta(hours=9))
_STOP = False


def _on_signal(signum: int, _frame: object) -> None:
    global _STOP
    _STOP = True
    print(f"[tf_dryrun] signal={signum} shutting down", flush=True)


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="TF series realtime DRYRUN (LIVE=OFF)")
    ap.add_argument("--tape-root", type=Path, default=DEFAULT_TAPE_ROOT)
    ap.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    ap.add_argument("--heartbeat", type=Path, default=DEFAULT_HEARTBEAT)
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--ring-minutes", type=float, default=30.0)
    ap.add_argument("--once", action="store_true", help="Single cycle then exit")
    args = ap.parse_args(argv)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    engines: Dict[str, StrategyEngine] = {
        s.strategy_id: StrategyEngine(spec=s) for s in TF_STRATEGIES
    }
    print(
        f"[tf_dryrun] start strategies={list(engines)} "
        f"tape={args.tape_root} ledger={args.ledger} "
        f"ring_min={args.ring_minutes} interval={args.interval} "
        f"WIRE={WIRE} LIVE={LIVE} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )

    cycles = 0
    while not _STOP:
        t0 = time.time()
        err = None
        n_closed = 0
        n_rows = 0
        try:
            chunk = load_recent_chunk(args.tape_root, ring_minutes=args.ring_minutes)
            if chunk is None or chunk.n < 100:
                err = f"tape_warmup n={0 if chunk is None else chunk.n}"
            else:
                n_rows = chunk.n
                feats = compute_tf_features(chunk)
                for eng in engines.values():
                    start_i = find_start_index(chunk, eng.last_wall_ms)
                    closed = eng.process_chunk(
                        chunk, feats[eng.spec.feature], start_i=start_i
                    )
                    n_closed += append_trades(args.ledger, closed)
        except Exception as exc:  # noqa: BLE001 — service must stay up
            err = f"{type(exc).__name__}: {exc}"
            print(f"[tf_dryrun] cycle_error {err}", flush=True)

        cycles += 1
        hb = {
            "ts_jst": datetime.now(JST).isoformat(),
            "cycles": cycles,
            "n_rows": n_rows,
            "n_closed_this_cycle": n_closed,
            "peak_rss_mb": peak_rss_mb(),
            "error": err,
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            "strategies": {
                sid: {
                    "n_trades": eng.n_trades,
                    "n_exit_repeg": eng.n_exit_repeg,
                    "profile": eng.spec.profile,
                    "in_pos": eng.pos is not None,
                    "last_wall_ms": eng.last_wall_ms,
                    "feature": eng.spec.feature,
                    "horizon_s": eng.spec.horizon_s,
                }
                for sid, eng in engines.items()
            },
        }
        write_heartbeat(args.heartbeat, hb)
        if cycles == 1 or cycles % 30 == 0 or n_closed or err:
            print(
                f"[tf_dryrun] cycle={cycles} rows={n_rows} closed={n_closed} "
                f"rss={hb['peak_rss_mb']:.1f}MB err={err}",
                flush=True,
            )

        if args.once:
            break
        elapsed = time.time() - t0
        time.sleep(max(0.05, float(args.interval) - elapsed))

    print("[tf_dryrun] exit clean", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
