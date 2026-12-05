#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Correlate early position_flow_strength with MFE≥5 / pnl (observation).

Reads TF1A paired_ledger rows that include flow_str_t* fields.
WIRE=NO.
"""
from __future__ import annotations

import argparse
import json
import statistics
from pathlib import Path
from typing import Any, Dict, List

AG = Path(__file__).resolve().parents[2]
DEFAULT = AG / "data" / "mm_research" / "tf1a_wobi_honest_dryrun" / "paired_ledger.jsonl"


def _load(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(r, dict):
            rows.append(r)
    return rows


def _st(xs: List[float]) -> str:
    n = len(xs)
    if not n:
        return "n=0"
    m = sum(xs) / n
    se = statistics.stdev(xs) / (n**0.5) if n > 1 else 0.0
    return f"n={n} mean={m:+.3f} se={se:.3f}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ledger", type=Path, default=DEFAULT)
    ap.add_argument("--window", default="t15s", choices=["t5s", "t15s", "t30s", "t60s"])
    args = ap.parse_args()
    key = f"flow_str_{args.window}"
    rows = [r for r in _load(args.ledger) if r.get(key) is not None]
    print(f"rows_with_{key}={len(rows)} path={args.ledger}")
    if not rows:
        print("no flow fields yet — wait for TF1A closes after meter wire")
        return 0

    # Tertile by early strength
    ranked = sorted(rows, key=lambda r: float(r.get(key) or 0.0))
    n = len(ranked)
    cuts = [ranked[: n // 3], ranked[n // 3 : 2 * n // 3], ranked[2 * n // 3 :]]
    labels = ["low", "mid", "high"]
    print(f"\n=== by {key} tertile ===")
    for lab, grp in zip(labels, cuts):
        hit5 = sum(1 for r in grp if r.get("hit5") or r.get("flow_hit_mfe5") or (r.get("mfe_bp") or 0) >= 5)
        pnls = [float(r["pnl_bp"]) for r in grp if r.get("pnl_bp") is not None]
        strs = [float(r[key]) for r in grp]
        print(
            f"  {lab:4s} strength={_st(strs)} "
            f"hit5={hit5}/{len(grp)} ({hit5/len(grp):.0%}) pnl={_st(pnls)}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
