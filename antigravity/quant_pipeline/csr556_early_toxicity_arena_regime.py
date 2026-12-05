#!/usr/bin/env python3
"""CSR-556 — Early Toxicity + Arena Regime Reversal (primary = user session log).

Major updates:
  1. Arena MM Edge is REGIME-DEPENDENT (same FROZEN params: +553 → −161)
  2. L0/L1-good / L2+-bad simple model BROKEN (L0/L1 massive losses)
  3. CSR-521 splits: P0-A Early Toxicity (5–15s) · P0-B Deep Inventory
  4. Attribution becomes Regime × Latency × Adverse × Inventory (4-axis)
  5. Arena role → state-conditional edge map (not leaderboard)
  6. PEG_v3 REJECT continues (Aging CF only)

ΣΔ across overlapping 1h windows = COMPARATIVE signal, not cash claim.
ENFORCE=0 · WIRE=NO · LIVE=OFF · FROZEN=YES
"""
from __future__ import annotations

import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "mm_research" / "daily"
JST = timezone(timedelta(hours=9))

PRIMARY = {
    "source": "user_presented_session_log_primary",
    "m365_corroboration": False,
    "arena_prior_run": {
        "hours": 64.06,
        "pnl_bp": 553.27,
        "trades": 2159,
        "SpreadCaptureMM": 209.19,
        "InventorySkewMM": 132.45,
        "MicroSpreadMM": 121.13,
    },
    "arena_restart_path_bp": {
        "1h": -81.60, "2h": -110.90, "3h": -161.13, "4h": -148.80,
        "5h": -140.39, "6h": -106.25, "recovery_note_2h": 4.54,
        "bottom_bp": -161.13,
        "recovery_from_bottom_bp": 165.67,  # -161.13 → +4.54
    },
    "arena_conclusion": (
        "NOT 'SpreadCapture always wins' — "
        "MM Edge is strongly regime-dependent under fixed FROZEN params"
    ),
    "csr521_ladder_windows": {
        "00:00": {"L0": -132.08, "L1": -68.85, "L2": -3.94, "total": -204.87},
        "01:00": {"L0": -69.69, "L1": -25.18, "L2": -6.29, "total": -101.16},
        "03:00": {"L0": -28.37, "L1": -72.08, "L2": 6.12, "L3": -4.49, "total": -98.82},
        "04:00_textbook": {
            "actual": -40.65,
            "L0": 21.41, "L1": -29.29, "L2": -27.97, "L3": -5.41,
            "cf_30s_delta": 46.01, "cf_l2_l3_delta": 54.34, "virtual_30": 5.36,
            "note": "keep good L0, cut bad deep inventory — classic Stage B",
        },
    },
    "cf_10s_8windows": {
        "deltas_bp": [77.48, 160.40, 88.05, 46.74, 87.31, 173.68, 132.42, 81.00],
        "positive": "8/8",
        "sum_bp": 847.08,
        "mean_bp": 105.89,
        "disclaimer": "overlapping last_1h windows — COMPARATIVE not additive cash",
    },
    "cf_30s_8windows": {
        "deltas_bp": [-44.94, -0.59, 0.75, -8.19, 46.01, 4.84, 28.86, 33.48],
        "positive": "5/8",
    },
    "micro_03h": {
        "spread_mean_bp": 2.0244,
        "tip_thin_bid_pct": 82.7,
        "tip_thin_ask_pct": 85.7,
        "cancel_spike_pct": 27.2,
        "fake_bo_pct": 30.9,
        "latency_p50_ms": 93.7,
        "latency_p90_ms": 167.0,
    },
    "peg_v3": {
        "pnl_24h_bp": -384.84,
        "trades": 182,
        "win_rate_pct": 11.0,
        "aging_exits_approx": 157,
        "be_exits": 2,
        "fake_skips": 1,
        "verdict": "REJECT · Aging CF only · no new PEG redesign",
    },
}

# CSR-521 dual stage
STAGE_A_EARLY = {
    "id": "P0-A",
    "name": "Early Toxicity Gate",
    "age_band_s": [5, 15],
    "focus_cf": "10s",
    "wait_for_l2": False,
    "features": [
        "MAE deterioration",
        "post-fill markout",
        "adverse_score",
        "spread expansion",
        "tip_thin",
        "cancel_spike_no_taker",
        "side-specific micro state",
    ],
    "question": "Which fills should NEVER be grown as inventory?",
}

STAGE_B_DEEP = {
    "id": "P0-B",
    "name": "Deep Inventory Hazard",
    "path": "survivors L1 → L2 → L3/L4 → Conditional Unwind",
    "focus": "L2/L3/L4 persistence after Stage A survivors",
    "textbook_window": "04:00",
    "question": "Among survivors, which deep inventory to cut?",
}

TWO_STAGE_RISK = (
    "In adverse regimes, inventory toxifies immediately after fill "
    "(EV negative already at L0/L1). Survivors then add L2/L3/L4 tail loss."
)

ATTR_4AXIS_TEMPLATE: List[Dict[str, Any]] = [
    {"regime": r, "latency": lat, "adverse": adv, "ladder": lad,
     "n": None, "spread": None, "ae1s": None, "ev": None, "hs_pct": None}
    for r, lat, adv, lad in [
        ("Range", "Low", "Low", "L0"),
        ("Range", "Low", "High", "L2"),
        ("Trend", "Low", "High", "L0"),
        ("Trend", "High", "High", "L1"),
        ("HighVol", "High", "High", "L2+"),
    ]
]

ARENA_REGIME_MAP_COLS = [
    "strategy", "spread_band", "regime", "tip_thin", "cancel", "ev_per_trade",
]


def empty_arena_regime_map() -> List[Dict[str, Any]]:
    rows = []
    for strat in ("SpreadCaptureMM", "InventorySkewMM", "MicroSpreadMM"):
        for spread, regime, tip, cancel in [
            ("narrow", "range", "low", "low"),
            ("wide", "trend", "high", "high"),
            ("wide", "high_vol", "high", "high"),
        ]:
            rows.append({
                "strategy": strat,
                "spread_band": spread,
                "regime": regime,
                "tip_thin": tip,
                "cancel": cancel,
                "ev_per_trade": None,
            })
    return rows


def build_lock() -> Dict[str, Any]:
    return {
        "csr": 556,
        "ts_jst": datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S%z"),
        "title": "Early Toxicity P0-A · Arena regime reversal · 4-axis Attribution",
        "primary": PRIMARY,
        "broken_model": {
            "old": "L0/L1 = good · L2/L3/L4 = toxic",
            "status": "BROKEN",
            "evidence": "00:00/01:00/03:00 L0/L1 dominate losses",
        },
        "csr521_dual": {
            "stage_a": STAGE_A_EARLY,
            "stage_b": STAGE_B_DEEP,
            "two_stage_risk": TWO_STAGE_RISK,
            "one_exit_rule_insufficient": True,
        },
        "attribution_v2": {
            "axes": ["Regime", "Latency", "Adverse", "Inventory"],
            "latency_role": "CONDITION_ONLY",
            "table_template": ATTR_4AXIS_TEMPLATE,
            "purpose": "Separate Arena +553 regime from post-restart −161 regime",
        },
        "arena_role": {
            "old": "Who made the most money?",
            "new": "Which strategy wins in which market state?",
            "option": "Improve MM OR rest MM in adverse states",
            "regime_map_template": empty_arena_regime_map(),
        },
        "priorities": {
            "P0-A": "EARLY TOXICITY CONTROL · 5–15s · validate @10s CF",
            "P0-B": "DEEP INVENTORY CONTROL · L2/L3/L4 conditional unwind",
            "P1": "REGIME × ADVERSE × LATENCY × INVENTORY 4-axis",
            "P2": "ARENA REGIME MAP · win environments per strategy",
            "P3": "UMM vs Arena Component Ablation",
            "P4": "PEG Aging Exit CF only",
        },
        "peg_v3": PRIMARY["peg_v3"],
        "forbidden": [
            "TREAT_ARENA_PLUS_AS_CONSTANT_EDGE",
            "SUM_ROLLING_WINDOW_DELTA_AS_CASH",
            "L0_L1_ALWAYS_PROTECT_WITHOUT_EARLY_TOXICITY",
            "SINGLE_EXIT_RULE_FOR_ALL_WINDOWS",
            "LATENCY_DEBIT_FROM_ACTUAL",
            "PEG_V4",
            "ENFORCE_1",
            "LIVE",
            "WIRE_YES",
            "AUTO_APPLY",
        ],
        "gov": {
            "WIRE": "NO",
            "LIVE": "OFF",
            "ENFORCE": 0,
            "AUTO_APPLY": "OFF",
            "FROZEN": "YES",
        },
        "core": (
            "CSR-521 is no longer only 'when to cut inventory' — "
            "it is 'which fills may be grown as inventory', decided within seconds after fill."
        ),
    }


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    lock = build_lock()
    path = OUT / "2026-09-29_csr556_early_toxicity_arena_regime_lock.json"
    path.write_text(json.dumps(lock, ensure_ascii=False, indent=2), encoding="utf-8")
    assert lock["primary"]["cf_10s_8windows"]["positive"] == "8/8"
    assert lock["broken_model"]["status"] == "BROKEN"
    assert lock["gov"]["ENFORCE"] == 0
    print(json.dumps({
        "ok": True,
        "path": str(path),
        "cf10_mean": lock["primary"]["cf_10s_8windows"]["mean_bp"],
        "p0a": lock["priorities"]["P0-A"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
