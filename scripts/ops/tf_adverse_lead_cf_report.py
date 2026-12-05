#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline CF report for TF Adverse Lead (WIRE=NO · Economic_PASS not claimed)."""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

AG = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.tf_adverse_lead import (  # noqa: E402
    cf_entry_vacuum_rows,
    cf_path_cut_rows,
)

JST = timezone(timedelta(hours=9))
OUT = AG / "data" / "mm_research" / "daily"


def _load(path: Path):
    rows = []
    if not path.exists():
        return rows
    for line in path.open():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except Exception:
            continue
    return rows


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    lanes = {
        "TF1A": AG / "data" / "mm_research" / "tf1a_wobi_honest_dryrun" / "paired_ledger.jsonl",
        "TF2A": AG / "data" / "mm_research" / "tf2a_wobi_honest_dryrun" / "paired_ledger.jsonl",
    }
    report = {
        "ts_jst": datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S%z"),
        "title": "TF Adverse Lead CF",
        "note": "score≥55 unused; vacuum entry + ae1s path lead",
        "gov": {"WIRE": "NO", "LIVE": "untouched", "Economic_PASS": "NO"},
        "lanes": {},
    }
    for name, path in lanes.items():
        rows = _load(path)
        report["lanes"][name] = {
            "n": len(rows),
            "path_ae1s": cf_path_cut_rows(rows),
            "entry_vacuum": cf_entry_vacuum_rows(rows),
        }
    out = OUT / f"{datetime.now(JST).strftime('%Y-%m-%d')}_tf_adverse_lead_cf.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
