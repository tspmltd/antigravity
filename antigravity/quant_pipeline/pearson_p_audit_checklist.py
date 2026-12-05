#!/usr/bin/env python3
"""CSR-544 P2 — Pearson p-value audit checklist (HYPOTHESIS · not confirmed bug).

Do NOT claim alternative='greater' is proven cause until codepath is located.
Current analyzer uses fisher_z_two_sided_erfc (CSR-535) — verify display path separately.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "mm_research" / "daily"
JST = timezone(timedelta(hours=9))

CHECKLIST = [
    {"id": 1, "item": "x/y orientation (sign of adverse vs pnl)"},
    {"id": 2, "item": "n after NaN removal"},
    {"id": 3, "item": "scipy.stats.pearsonr alternative argument if any"},
    {"id": 4, "item": "one-sided vs two-sided test"},
    {"id": 5, "item": "scipy version / API"},
    {"id": 6, "item": "pearsonr return value unpacking (r, p)"},
    {"id": 7, "item": "display path does not transform as 1-p or pseudo-p"},
    {"id": 8, "item": "adverse score sign definition"},
]

KNOWN_CODEPATH = {
    "file": "antigravity/quant_pipeline/alpha_vs_adverse_analyzer.py",
    "p_value_method": "fisher_z_two_sided_erfc",
    "note": "CSR-535 replaced bogus 1/(1+t^2/df); Discord historical p≈0.92 may be stale display",
    "status": "IMPLEMENTATION_PRESENT_AUDIT_DISPLAY_PATH",
}


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    payload = {
        "csr": 544,
        "ts_jst": datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S%z"),
        "title": "Pearson p audit — hypothesis not confirmed",
        "bug_confirmed": False,
        "hypothesis_alternative_greater": "PLAUSIBLE_UNCONFIRMED",
        "checklist": CHECKLIST,
        "known_codepath": KNOWN_CODEPATH,
        "m365_search": "r=-0.276 p=0.9240 — no matching source found in mail/files",
        "gov": {"LIVE": "OFF", "ENFORCE": 0},
    }
    path = OUT / "2026-09-28_csr544_pearson_p_audit_checklist.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"ok": True, "path": str(path), "bug_confirmed": False}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
