#!/usr/bin/env python3
"""TF2B11.3 State Robustness Study.

Ablate State A / State B one component at a time. No new features.

State A: High Bid Depth + High Imbalance + Low Ask Depth
State B: High Bid Depth + High Imbalance

Metrics: Hit Rate (MFE +5bp in 120s), Ret120, Ret240.
Cuts fit on Discovery (early half) only; Validation is holdout.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from tf2b10_mfe_state import ROOT, bisect_left, parse_trades  # noqa: E402
from tf2b11_market_state import load_observations, mean, pct, tercile  # noqa: E402

OUT = ROOT / "data/mm_research/tf2b11_3_state_robustness.json"
MIN_PATH = 8
MIN_SPAN_S = 90.0
MFE_BP = 5.0
JOIN_SEC = 20.0


def label_path(mids: list[tuple[float, float]], entry_ts: float, entry_px: float):
    window120 = [(ts, mid) for ts, mid in mids if entry_ts < ts <= entry_ts + 120.0]
    window240 = [(ts, mid) for ts, mid in mids if entry_ts < ts <= entry_ts + 240.0]
    if len(window120) < MIN_PATH or window120[-1][0] - entry_ts < MIN_SPAN_S:
        return None
    marks120 = [(mid - entry_px) / entry_px * 1e4 for _, mid in window120]
    marks240 = [(mid - entry_px) / entry_px * 1e4 for _, mid in window240]
    return {
        "yes": max(marks120) >= MFE_BP,
        "ret120": marks120[-1],
        "ret240": marks240[-1] if marks240 else marks120[-1],
    }


def pack_split(subset: list[dict]) -> dict:
    n = len(subset)
    if n == 0:
        return {"n": 0, "hit_rate": None, "ret120": None, "ret240": None}
    hits = sum(1 for r in subset if r["yes"])
    return {
        "n": n,
        "hit_rate": round(hits / n, 4),
        "ret120": None if mean([r["ret120"] for r in subset if r["ret120"] is not None]) is None
        else round(mean([r["ret120"] for r in subset if r["ret120"] is not None]), 4),
        "ret240": None if mean([r["ret240"] for r in subset if r["ret240"] is not None]) is None
        else round(mean([r["ret240"] for r in subset if r["ret240"] is not None]), 4),
    }


def main() -> int:
    obs = load_observations()
    times = [row["ts"] for row in obs]
    mids = [(row["ts"], row["mid"]) for row in obs]
    trades = parse_trades()
    labeled: list[dict] = []
    for trade in trades:
        idx = bisect_left(times, trade["entry_ts"] + 1e-6) - 1
        if idx < 0 or trade["entry_ts"] - times[idx] > JOIN_SEC:
            continue
        path = label_path(mids, trade["entry_ts"], trade["entry_px"])
        if path is None:
            continue
        row = dict(obs[idx])
        row.update(trade)
        row.update(path)
        labeled.append(row)

    labeled.sort(key=lambda row: row["entry_ts"])
    half = len(labeled) // 2
    early, late = labeled[:half], labeled[half:]

    cuts = {}
    for feat in ("bid_depth", "imb", "ask_depth"):
        usable = [row[feat] for row in early if row.get(feat) is not None]
        cuts[feat] = {
            "low": pct(usable, 1 / 3),
            "high": pct(usable, 2 / 3),
            "n": len(usable),
        }

    def is_high(row, feat):
        if row.get(feat) is None or cuts[feat]["low"] is None:
            return False
        return tercile(row[feat], cuts[feat]["low"], cuts[feat]["high"]) == "high"

    def is_low(row, feat):
        if row.get(feat) is None or cuts[feat]["low"] is None:
            return False
        return tercile(row[feat], cuts[feat]["low"], cuts[feat]["high"]) == "low"

    conditions = [
        ("state_a_full", "State A: High Bid Depth + High Imb + Low Ask Depth",
         lambda r: is_high(r, "bid_depth") and is_high(r, "imb") and is_low(r, "ask_depth")),
        ("state_a_minus_bid_depth", "State A − Bid Depth (High Imb + Low Ask Depth)",
         lambda r: is_high(r, "imb") and is_low(r, "ask_depth")),
        ("state_a_minus_imb", "State A − Imb (High Bid Depth + Low Ask Depth)",
         lambda r: is_high(r, "bid_depth") and is_low(r, "ask_depth")),
        ("state_a_minus_ask_depth", "State A − Ask Depth [= State B]",
         lambda r: is_high(r, "bid_depth") and is_high(r, "imb")),
        ("state_b_full", "State B: High Bid Depth + High Imb",
         lambda r: is_high(r, "bid_depth") and is_high(r, "imb")),
        ("state_b_imb_only", "State B − Bid Depth (High Imb only)",
         lambda r: is_high(r, "imb")),
        ("state_b_bid_depth_only", "State B − Imb (High Bid Depth only)",
         lambda r: is_high(r, "bid_depth")),
        ("baseline", "Baseline (All Trades)", lambda r: True),
    ]

    table = {}
    print(f"{'Condition':<55} | {'Split':<10} | {'N':>4} | {'Hit%':>6} | {'Ret120':>7} | {'Ret240':>7}")
    print("-" * 100)
    for key, label, fn in conditions:
        entry = {"label": label, "discovery": None, "validation": None, "all": None}
        for split_name, group, field in (
            ("Discovery", early, "discovery"),
            ("Validation", late, "validation"),
            ("All", labeled, "all"),
        ):
            packed = pack_split([r for r in group if fn(r)])
            entry[field] = packed
            hit = "-" if packed["hit_rate"] is None else f"{packed['hit_rate']*100:.1f}%"
            r120 = "-" if packed["ret120"] is None else f"{packed['ret120']:.2f}"
            r240 = "-" if packed["ret240"] is None else f"{packed['ret240']:.2f}"
            print(f"{label:<55} | {split_name:<10} | {packed['n']:>4} | {hit:>6} | {r120:>7} | {r240:>7}")
        table[key] = entry
        print("-" * 100)

    # Verdict focused on State B ablation (user question)
    b = table["state_b_full"]["validation"]
    imb = table["state_b_imb_only"]["validation"]
    depth = table["state_b_bid_depth_only"]["validation"]
    base = table["baseline"]["validation"]

    def hr(x):
        return x["hit_rate"] if x and x["hit_rate"] is not None else -1.0

    verdict = {
        "question": "Is State B really High Bid Depth + High Imbalance, or is one enough?",
        "validation_hit_rates": {
            "state_b": b["hit_rate"],
            "imb_only": imb["hit_rate"],
            "bid_depth_only": depth["hit_rate"],
            "baseline": base["hit_rate"],
            "n_state_b": b["n"],
            "n_imb_only": imb["n"],
            "n_bid_depth_only": depth["n"],
        },
        "bid_depth_alone_sufficient": False,
        "imb_alone_sufficient": False,
        "both_required": False,
        "notes": [],
    }
    # Bid depth alone collapses on validation vs baseline
    if hr(depth) <= hr(base) + 0.02:
        verdict["bid_depth_alone_sufficient"] = False
        verdict["notes"].append(
            "High Bid Depth only fails validation (hit≈baseline or worse) — not sufficient alone."
        )
    else:
        verdict["bid_depth_alone_sufficient"] = True
        verdict["notes"].append("High Bid Depth only holds up on validation.")

    # Imb only vs State B
    if abs(hr(imb) - hr(b)) <= 0.03 and (imb.get("ret120") or 0) >= (b.get("ret120") or 0) - 0.5:
        verdict["imb_alone_sufficient"] = True
        verdict["notes"].append(
            "High Imbalance only ≈ State B on validation — Bid Depth may be redundant for State B."
        )
    elif hr(imb) + 0.03 < hr(b):
        verdict["both_required"] = True
        verdict["imb_alone_sufficient"] = False
        verdict["notes"].append("Dropping Bid Depth hurts vs full State B — both components needed.")
    else:
        verdict["notes"].append("Imb-only vs State B inconclusive given sample size.")

    if b["n"] < 20 or imb["n"] < 20:
        verdict["notes"].append(
            f"Validation N is small (State B n={b['n']}, Imb-only n={imb['n']}) — treat as directional, not strategy lock."
        )

    report = {
        "study": "tf2b11_3_state_robustness",
        "ts_jst": time.strftime("%Y-%m-%d %H:%M:%S%z"),
        "label": f"YES if max mid in (entry, entry+120s] reaches +{MFE_BP}bp vs entry",
        "no_new_features": True,
        "states": {
            "A": "High Bid Depth + High Imbalance + Low Ask Depth",
            "B": "High Bid Depth + High Imbalance",
        },
        "n_labeled": len(labeled),
        "n_discovery": len(early),
        "n_validation": len(late),
        "cuts_discovery_tercile": cuts,
        "results": table,
        "verdict": verdict,
        "phase": "market-state discovery — not strategyization",
        "frozen_upstream": ["TF2BP_v1 FROZEN", "TF2B10.0 rejected", "TF2B11.0 success"],
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps({"wrote": str(OUT), "verdict": verdict}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
