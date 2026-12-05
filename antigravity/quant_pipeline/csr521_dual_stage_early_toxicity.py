#!/usr/bin/env python3
"""CSR-521 Dual-Stage addendum (CSR-556): Early Toxicity + Deep Inventory.

Does not replace csr521_conditional_unwind_v1_spec — extends eligibility:
  Stage A: age 5–15s toxicity features (no L2 wait)
  Stage B: L2+ persistence hazard (existing v1 path)

OBSERVE / ENFORCE=0 only.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "mm_research" / "daily"
JST = timezone(timedelta(hours=9))


@dataclass
class EarlyToxicityFlags:
    age_s: float
    mae_deteriorating: bool = False
    postfill_markout_bad: bool = False
    adverse_high: bool = False
    adverse_valid: bool = False
    spread_expanding: bool = False
    tip_thin: bool = False
    cancel_spike_no_taker: bool = False
    micro_against: bool = False
    score: int = 0
    toxic_candidate: bool = False
    components: Dict[str, Any] = field(default_factory=dict)


def early_toxicity_score(
    *,
    age_s: float,
    mae_deteriorating: bool = False,
    postfill_markout_bad: bool = False,
    adverse_high: bool = False,
    adverse_valid: bool = False,
    spread_expanding: bool = False,
    tip_thin: bool = False,
    cancel_spike_no_taker: bool = False,
    micro_against: bool = False,
) -> EarlyToxicityFlags:
    """Candidate points for Stage A (CF calibration later — not frozen optima)."""
    in_band = 5.0 <= float(age_s) <= 15.0
    pts = 0
    if mae_deteriorating:
        pts += 2
    if postfill_markout_bad:
        pts += 2
    if adverse_high and adverse_valid:
        pts += 2
    elif adverse_high and not adverse_valid:
        pass  # NULL contribution
    if spread_expanding:
        pts += 1
    if tip_thin:
        pts += 1
    if cancel_spike_no_taker:
        pts += 1
    if micro_against:
        pts += 1
    # Candidate trigger for CF: in band and score>=4 (sweep later)
    toxic = bool(in_band and pts >= 4)
    return EarlyToxicityFlags(
        age_s=age_s,
        mae_deteriorating=mae_deteriorating,
        postfill_markout_bad=postfill_markout_bad,
        adverse_high=adverse_high,
        adverse_valid=adverse_valid,
        spread_expanding=spread_expanding,
        tip_thin=tip_thin,
        cancel_spike_no_taker=cancel_spike_no_taker,
        micro_against=micro_against,
        score=pts,
        toxic_candidate=toxic,
        components={"in_age_band_5_15": in_band, "threshold_candidate": 4},
    )


def build_lock() -> Dict[str, Any]:
    smoke = early_toxicity_score(
        age_s=10.0,
        mae_deteriorating=True,
        postfill_markout_bad=True,
        adverse_high=True,
        adverse_valid=True,
        tip_thin=True,
    )
    cold = early_toxicity_score(age_s=10.0)  # clean
    return {
        "csr": 521,
        "addendum": "CSR-556",
        "ts_jst": datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S%z"),
        "title": "CSR-521 Dual-Stage: Early Toxicity + Deep Inventory",
        "stages": {
            "A_early_toxicity": {
                "age_s": [5, 15],
                "cf_primary": "10s",
                "wait_l2": False,
                "score_fn": "early_toxicity_score",
                "trigger_candidate": "score>=4 AND age in [5,15] (CF sweep)",
            },
            "B_deep_inventory": {
                "ref": "csr521_conditional_unwind_v1_spec",
                "ladder": ["L2", "L3", "L4"],
                "cf_primary": "30s conditional (not blanket)",
            },
        },
        "smoke": {"toxic_10s": asdict(smoke), "clean_10s": asdict(cold)},
        "gov": {"WIRE": "NO", "ENFORCE": 0, "LIVE": "OFF", "AUTO_APPLY": "OFF"},
    }


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    lock = build_lock()
    path = OUT / "2026-09-29_csr521_dual_stage_early_toxicity_lock.json"
    path.write_text(json.dumps(lock, ensure_ascii=False, indent=2), encoding="utf-8")
    assert lock["smoke"]["toxic_10s"]["toxic_candidate"] is True
    assert lock["smoke"]["clean_10s"]["toxic_candidate"] is False
    print(json.dumps({"ok": True, "path": str(path)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
