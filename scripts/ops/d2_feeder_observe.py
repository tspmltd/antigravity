#!/usr/bin/env python3
"""D2 short observe — 4 checks only. No new public WS.

PRIMARY = running DRYRUN LiveBoardFeed (orderbook_micro parquet)
OBSERVE = Shared Feeder latest.json samples
Decisions stay on DRYRUN legacy path. SHADOW/LIVE untouched. No REST.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.feeder_board_source import FeederTouchObserve  # noqa: E402


def _dryrun_rows(start_ms: int, end_ms: int) -> list:
    root = AG / "data" / "parquet" / "orderbook_micro"
    rows = []
    try:
        import pandas as pd
    except Exception as exc:
        print(json.dumps({"event": "parquet_error", "error": str(exc)}), flush=True)
        return rows
    files = sorted(root.glob("date=*/part_*.parquet"))[-12:]
    for path in files:
        try:
            frame = pd.read_parquet(path, columns=["timestamp", "best_bid", "best_ask"])
        except Exception:
            continue
        for record in frame.itertuples(index=False):
            wall = int(record.timestamp)
            if start_ms <= wall <= end_ms:
                rows.append(
                    {
                        "wall_ms": wall,
                        "best_bid": float(record.best_bid),
                        "best_ask": float(record.best_ask),
                    }
                )
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description="D2 Feeder observe gate (4 checks)")
    parser.add_argument("--seconds", type=float, default=180.0)
    args = parser.parse_args()

    out = AG / "data" / "market_feeder" / "d2_observe_report.json"
    out.parent.mkdir(parents=True, exist_ok=True)

    observe = FeederTouchObserve()
    observe.start()
    start_ms = int(time.time() * 1000)
    print(
        json.dumps(
            {
                "event": "d2_observe_start",
                "seconds": args.seconds,
                "primary": "dryrun_live_board_feed_parquet",
                "observe": "shared_feeder_ipc",
                "decisions": "unchanged_dryrun",
                "extra_public_ws": False,
            },
            ensure_ascii=False,
        ),
        flush=True,
    )

    deadline = time.time() + args.seconds
    try:
        while time.time() < deadline:
            observe.poll_feeder()
            time.sleep(0.02)
    finally:
        end_ms = int(time.time() * 1000)
        # Attach DRYRUN PRIMARY rows from the same wall window
        primary = _dryrun_rows(start_ms, end_ms)
        observe._primary = primary
        observe.samples = len(primary)
        report = observe.report()
        report["primary"] = "dryrun_live_board_feed_parquet"
        report["primary_rows"] = len(primary)
        report["extra_public_ws"] = False
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        summary = {
            "pass": report["pass"],
            "checks": report["checks"],
            "compared": report["parity"]["compared"],
            "board_ts_rate": report["parity"].get("board_ts_rate"),
            "exact_rate": report["parity"]["exact_rate"],
            "touch_skew": report["parity"].get("touch_skew"),
            "unexplained": report["parity"]["unexplained"],
            "primary_rows": len(primary),
            "feeder_tops": report.get("feeder_tops"),
            "feeder": {
                "drops_delta": report["feeder"]["drops_delta"],
                "reconnects_delta": report["feeder"]["reconnects_delta"],
                "stale": report["feeder"]["stale"],
            },
            "exec": {
                "truncated": report["executions"]["truncated"],
                "rows_read": report["executions"]["rows_read"],
                "size_end": report["executions"]["size_end"],
            },
            "out": str(out),
        }
        print(json.dumps({"event": "d2_observe_done", **summary}, ensure_ascii=False), flush=True)
    return 0 if report["pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
