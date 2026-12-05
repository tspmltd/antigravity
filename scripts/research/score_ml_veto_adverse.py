#!/usr/bin/env python3
"""Score TF2B_WOBI3 LIVE ML vetoes vs 1s/5s adverse. Read-only."""
from __future__ import annotations

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False, "GOVERNANCE_VIOLATION"


import json
import sys
from pathlib import Path

AG = Path("/home/azureuser/antigravity")
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.ml_veto_adverse import score_files  # noqa: E402

SHADOW = AG / "data" / "mm_research" / "tf2b_wobi3_live" / "axe_shadow_audit.jsonl"
LEDGER = AG / "data" / "mm_research" / "tf2b_wobi3_live" / "paired_ledger.jsonl"
OUT = AG / "data" / "mm_research" / "tf2b_wobi3_live" / "ml_veto_adverse.json"


def main() -> int:
    report = score_files(SHADOW, LEDGER)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
