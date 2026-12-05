#!/usr/bin/env python3
"""M1-C: one public WebSocket observation beside the existing feeders.

Does not restart DRYRUN, SHADOW, or LIVE. No REST. No private API.
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

AG = Path("/home/azureuser/antigravity")
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.m1_feeder import (
    AsyncRawLog,
    MarketFeeder,
    parity_against_rows,
    replay_jsonl,
    sample_resources,
)

JST = timezone(timedelta(hours=9))


def _dryrun_rows(start_ms: int, end_ms: int) -> Dict[str, Any]:
    root = AG / "data" / "parquet" / "orderbook_micro"
    rows: List[Dict[str, Any]] = []
    try:
        import pandas as pd
    except Exception as exc:
        return {"error": f"pandas unavailable: {exc}", "rows": rows}
    files = sorted(root.glob("date=*/part_*.parquet"))
    files = files[-8:]
    for path in files:
        try:
            frame = pd.read_parquet(path, columns=["timestamp", "best_bid", "best_ask", "mid_price"])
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
    return {"rows": rows, "files": len(files)}


def _shadow_rows(start_ms: int, end_ms: int) -> Dict[str, Any]:
    day = datetime.fromtimestamp(start_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")
    path = AG / "data" / "tf2bp_shadow" / "observations" / f"date={day}" / "observations.jsonl"
    rows: List[Dict[str, Any]] = []
    if not path.exists():
        return {"rows": rows, "path": str(path), "missing": True}
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            try:
                item = json.loads(line)
            except Exception:
                continue
            bar_ms = int(item.get("bar_start_ms") or 0)
            end_bar = bar_ms + 10_000
            if start_ms <= end_bar <= end_ms:
                rows.append(
                    {
                        "wall_ms": end_bar,
                        "best_bid": float(item.get("best_bid") or 0),
                        "best_ask": float(item.get("best_ask") or 0),
                    }
                )
    return {"rows": rows, "path": str(path)}


def main() -> None:
    parser = argparse.ArgumentParser(description="M1-C public WS observation")
    parser.add_argument("--seconds", type=float, default=90.0)
    parser.add_argument("--symbol", default="FX_BTC_JPY")
    args = parser.parse_args()
    stamp = datetime.now(tz=JST).strftime("%Y%m%dT%H%M%S")
    raw_path = AG / "data" / "m1" / "raw" / f"m1c_{stamp}.jsonl"
    report_path = AG / "data" / "m1" / "reports" / f"m1c_{stamp}.json"
    log = AsyncRawLog(raw_path)
    feeder = MarketFeeder(symbol=args.symbol, raw_log=log)
    stop = threading.Event()
    sampler = threading.Thread(
        target=sample_resources,
        args=(stop, feeder.metrics),
        name="m1-rss",
        daemon=True,
    )
    start_ms = int(time.time() * 1000)
    sampler.start()
    feeder.run_public_ws(args.seconds)
    end_ms = int(time.time() * 1000)
    stop.set()
    sampler.join(timeout=2.0)
    tops = list(feeder.tops)
    dry = _dryrun_rows(start_ms, end_ms)
    shadow = _shadow_rows(start_ms, end_ms)
    replay = replay_jsonl(raw_path) if raw_path.exists() else {"error": "raw log missing"}
    report = {
        "phase": "M1-C",
        "symbol": args.symbol,
        "seconds": args.seconds,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "rest": False,
        "private_api": False,
        "consumers_migrated": False,
        "metrics": feeder.metrics.report(),
        "replica": feeder.replica.top(),
        "raw_log": {"path": str(raw_path), "written": log.written, "dropped": log.dropped},
        "replay_of_capture": {
            "events": replay.get("events"),
            "top": replay.get("top"),
            "ignored_deltas": replay.get("ignored_deltas"),
        },
        "parity_dryrun": parity_against_rows(tops, dry["rows"], max_dt_ms=1000),
        "parity_shadow_bar_end": parity_against_rows(tops, shadow["rows"], max_dt_ms=2000),
        "parity_sources": {
            "dryrun_files": dry.get("files"),
            "dryrun_error": dry.get("error"),
            "shadow_path": shadow.get("path"),
            "shadow_missing": shadow.get("missing", False),
        },
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "report": str(report_path),
        "n": report["metrics"]["n"],
        "receive_to_readable_us": report["metrics"]["receive_to_readable_us"],
        "reconnects": report["metrics"]["reconnects"],
        "drops": report["metrics"]["drops"],
        "parity_dryrun_compared": report["parity_dryrun"]["compared"],
        "parity_shadow_compared": report["parity_shadow_bar_end"]["compared"],
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()
