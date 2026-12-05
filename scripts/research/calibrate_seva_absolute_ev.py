#!/usr/bin/env python3
"""Fit SEVA intercept: offset = realized_mean − raw_mean. Does not retrain LightGBM.

Raw EV comes from seva_shadow_ranking.jsonl (post predict_strategy_ev).
Realized mean comes from the paper ledger of the LIVE code path
(WOBI3 dryrun for TF2BP, WOBIMM dryrun for SpreadCaptureMM).
Does not use the DEV 60s-abs truth report (wrong Y).
"""
from __future__ import annotations

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False, "GOVERNANCE_VIOLATION"


import json
import sys
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Set

AG = Path("/home/azureuser/antigravity")
SHADOW = AG / "data" / "mm_research" / "seva" / "seva_shadow_ranking.jsonl"
OUT = AG / "data" / "mm_research" / "seva" / "ev_calibrator.json"

REALIZED = {
    "TF2BP": {
        "path": AG / "data" / "mm_research" / "tf2b_wobi3_dryrun" / "paired_ledger.jsonl",
        "lanes": {"TF2B_WOBI3"},
        "pnl_only_close": False,
    },
    "SpreadCaptureMM": {
        "path": AG / "data" / "mm_research" / "wobimm_dryrun" / "paired_ledger.jsonl",
        "lanes": None,
        "pnl_only_close": False,
    },
    "InventorySkewMM": {
        "path": AG / "data" / "mm_research" / "wobimm2_dryrun" / "paired_ledger.jsonl",
        "lanes": None,
        "pnl_only_close": False,
    },
}


def _mean(xs: List[float]) -> Optional[float]:
    if not xs:
        return None
    return sum(xs) / len(xs)


def _pct(xs: List[float], q: float) -> Optional[float]:
    if not xs:
        return None
    ys = sorted(xs)
    idx = max(0, min(len(ys) - 1, int(q * len(ys)) - (1 if q > 0 else 0)))
    if q <= 0:
        return ys[0]
    if q >= 1:
        return ys[-1]
    return ys[max(0, int(q * (len(ys) - 1)))]


def _raw_by_strategy(path: Path) -> Dict[str, List[float]]:
    out: Dict[str, List[float]] = defaultdict(list)
    if not path.exists():
        return out
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            row = json.loads(line)
            for est in row.get("ranked_strategies") or []:
                name = est.get("strategy_name")
                ev = est.get("ev_bp")
                if name is None or ev is None:
                    continue
                out[str(name)].append(float(ev))
    return out


def _realized_pnls(path: Path, lanes: Optional[Set[str]], pnl_only_close: bool) -> List[float]:
    xs: List[float] = []
    if not path.exists():
        return xs
    with path.open(encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            row = json.loads(line)
            if lanes and str(row.get("lane") or "") not in lanes:
                continue
            if pnl_only_close and "CLOSE" not in str(row.get("action") or "").upper():
                continue
            val = row.get("pnl_bp")
            if val is None:
                continue
            xs.append(float(val))
    return xs


def main() -> int:
    raw = _raw_by_strategy(SHADOW)
    if not raw:
        print(f"ERROR: no shadow rankings at {SHADOW}", file=sys.stderr)
        return 1

    strategies = {}
    for name, spec in REALIZED.items():
        raw_xs = raw.get(name) or []
        y_xs = _realized_pnls(spec["path"], spec["lanes"], spec["pnl_only_close"])
        raw_mean = _mean(raw_xs)
        y_mean = _mean(y_xs)
        if raw_mean is None or y_mean is None:
            print(f"skip {name}: raw_n={len(raw_xs)} y_n={len(y_xs)}")
            continue
        offset = y_mean - raw_mean
        strategies[name] = {
            "offset_bp": round(offset, 4),
            "raw_mean_bp": round(raw_mean, 4),
            "raw_p10_bp": None if _pct(raw_xs, 0.10) is None else round(_pct(raw_xs, 0.10), 4),
            "raw_n": len(raw_xs),
            "frac_raw_le_minus_0_5": round(sum(1 for x in raw_xs if x <= -0.5) / len(raw_xs), 4),
            "realized_mean_bp": round(y_mean, 4),
            "realized_n": len(y_xs),
            "source_realized": str(spec["path"].relative_to(AG)),
        }
        print(
            f"{name}: raw_mean={raw_mean:+.3f} realized={y_mean:+.3f} "
            f"offset={offset:+.3f} raw_n={len(raw_xs)} y_n={len(y_xs)}"
        )

    payload = {
        "version": "v1_intercept",
        "method": "intercept_shift",
        "slope": 1.0,
        "notes": (
            "calibrated = raw + (realized_mean - raw_mean). "
            "Does not use DEV 60s-abs truth report. UMM omitted (quarantined)."
        ),
        "strategies": strategies,
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {OUT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
