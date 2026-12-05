#!/usr/bin/env python3
"""M1-B: replay a raw-event jsonl into OrderBookReplica. No network."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

AG = Path("/home/azureuser/antigravity")
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.m1_feeder import replay_jsonl
DEFAULT_FIXTURE = AG / "tests" / "fixtures" / "m1_raw_sample.jsonl"
DEFAULT_OUT = AG / "data" / "m1" / "reports" / "m1b_replay.json"


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay M1 raw events")
    parser.add_argument("--path", type=Path, default=DEFAULT_FIXTURE)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    report = replay_jsonl(args.path)
    report["network"] = False
    report["note"] = (
        "Historical bitFlyer raw events were not stored before M1. "
        "This replay uses the given jsonl only and does not fill gaps."
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"events": report["events"], "top": report["top"], "out": str(args.out)}))


if __name__ == "__main__":
    main()
