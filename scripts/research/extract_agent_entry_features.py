#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Extract AGENT pass_s2 + PASS hyp features → agent_entry_features_manifest.json.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False. Observe-only.
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

JST = timezone(timedelta(hours=9))
OUT = ROOT / "data" / "audit" / "agent_entry_features_manifest.json"
BACKLOG = ROOT / "docs" / "research_backlog.md"
LEDGER = ROOT / "data" / "audit" / "experiment_ledger.jsonl"
TFL = ROOT / "data" / "mm_research" / "tape_feature_lab"
KANSAN = ROOT / "scripts" / "research" / "tape_feature_lab" / "features" / "kansan_asymmetric.py"


def extract_pass_stage2_from_backlog() -> List[Dict[str, Any]]:
    if not BACKLOG.exists():
        return []
    out = []
    for line in BACKLOG.read_text(encoding="utf-8", errors="replace").splitlines():
        if "status=`pass_stage2`" not in line and "pass_stage2" not in line:
            continue
        m = re.search(r"id=`([^`]+)`", line)
        f = re.search(r"feat=`([^`]+)`", line)
        p = re.search(r"p=([0-9.eE+-]+)", line)
        n = re.search(r"N=(\d+)", line)
        if not m:
            continue
        pv = float(p.group(1)) if p else None
        if pv is not None and pv >= 0.05:
            continue
        out.append(
            {
                "hypothesis_id": m.group(1),
                "feature": f.group(1) if f else None,
                "status": "pass_stage2",
                "p_value": pv,
                "oos_n": int(n.group(1)) if n else None,
                "source_file": str(BACKLOG.relative_to(ROOT)),
                "line_excerpt": line.strip()[:240],
            }
        )
    # dedupe by hyp id
    by = {r["hypothesis_id"]: r for r in out}
    return list(by.values())


def extract_pass_from_stage2_scorecards() -> List[Dict[str, Any]]:
    rows = []
    for sc in sorted(TFL.glob("stage2_scorecard_*.json")):
        try:
            doc = json.loads(sc.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not doc.get("n_passed"):
            continue
        for r in doc.get("results") or []:
            if not (r.get("OOS_pass") or r.get("pass")):
                continue
            oos = r.get("OOS") or {}
            pv = r.get("p_value") or r.get("p_pnl")
            try:
                pv_f = float(pv) if pv is not None else None
            except Exception:
                pv_f = None
            if pv_f is not None and pv_f >= 0.05:
                continue
            rows.append(
                {
                    "hypothesis_id": r.get("hypothesis_id"),
                    "feature": r.get("feature"),
                    "status": "pass_stage2",
                    "p_value": pv_f,
                    "oos_n": oos.get("N") or r.get("oos_n"),
                    "net_delta_bp": oos.get("sum_bp") or r.get("net_delta_bp"),
                    "profile": r.get("profile"),
                    "horizon_s": r.get("horizon_s"),
                    "source_file": str(sc.relative_to(ROOT)),
                }
            )
    by = {r["hypothesis_id"]: r for r in rows if r.get("hypothesis_id")}
    return list(by.values())


def extract_latest_pass_hyp() -> Dict[str, Any]:
    target = "TF_20261128_taker_trend_10s_vr20_imb85_long_120_maker_patient"
    hit = None
    if LEDGER.exists():
        with LEDGER.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                if o.get("hypothesis_id") == target and str(o.get("verdict")).upper() == "PASS":
                    hit = o
    return {
        "hypothesis_id": target,
        "feature": (hit or {}).get("feature") or "taker_trend_10s_vr20_imb85_long",
        "component_features": [
            "taker_trend_10s",
            "vol_ratio_10s_vs_baseline(vr20 threshold=2.0)",
            "imbalance_10s(imb85 threshold=0.85)",
            "signed_taker_flow_10s",
        ],
        "p_value": (hit or {}).get("p_value"),
        "oos_n": (hit or {}).get("oos_n") or (hit or {}).get("n_oos"),
        "net_delta_bp": (hit or {}).get("net_delta_bp") or (hit or {}).get("sum_bp"),
        "verdict": (hit or {}).get("verdict"),
        "source_ledger": str(LEDGER.relative_to(ROOT)),
        "source_definition": str(KANSAN.relative_to(ROOT)),
        "source_scorecard": "data/mm_research/tape_feature_lab/stage2_scorecard_20261128_071721.json",
    }


def main() -> int:
    backlog = extract_pass_stage2_from_backlog()
    score = extract_pass_from_stage2_scorecards()
    # merge preferring scorecard metrics
    by = {r["hypothesis_id"]: r for r in backlog}
    for r in score:
        by[r["hypothesis_id"]] = {**by.get(r["hypothesis_id"], {}), **r}
    pass_s2_all = list(by.values())
    pass_s2_all = [
        r
        for r in pass_s2_all
        if r.get("status") == "pass_stage2"
        or (r.get("p_value") is not None and r["p_value"] < 0.05)
    ]
    pass_s2_all.sort(key=lambda r: str(r.get("hypothesis_id")))
    # Canonical Tape Feature Queue pass_stage2 (6) from backlog — primary set
    backlog_ids = {r["hypothesis_id"] for r in backlog}
    pass_s2 = [r for r in pass_s2_all if r["hypothesis_id"] in backlog_ids]
    if len(pass_s2) < 6:
        # pad from scorecard OOS-significant if backlog incomplete
        for r in pass_s2_all:
            if r["hypothesis_id"] not in {x["hypothesis_id"] for x in pass_s2}:
                pass_s2.append(r)
            if len(pass_s2) >= 6:
                break
    pass_s2 = pass_s2[:6]

    latest = extract_latest_pass_hyp()
    unique_feats = sorted({str(r.get("feature")) for r in pass_s2 if r.get("feature")})

    manifest = {
        "ts_jst": datetime.now(JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "pass_s2_count": len(pass_s2),
        "pass_s2": pass_s2,
        "pass_s2_additional_scorecard": [
            r
            for r in pass_s2_all
            if r["hypothesis_id"] not in {x["hypothesis_id"] for x in pass_s2}
        ],
        "unique_pass_s2_features": unique_feats,
        "latest_pass_hypothesis": latest,
        "entry_ev_v2_axes": {
            "A_book_health": [
                "cancel_velocity_qty_1s",
                "book_replenish_ratio",
                "queue_depletion_rate",
            ],
            "B_flow_vol_regime": [
                "taker_trend_10s_vr20_imb85_long(proxy via ofi_1s/ofi_5s/micro_dev)",
                "wobi_l1",
                "regime_flow_1s(proxy)",
            ],
            "C_micro_spread": ["spread_bp", "micro_dev_bp"],
        },
        "feature_lake_map": {
            "cancel_velocity_qty_1s": "feature_lake.cancel_velocity_qty_1s",
            "book_replenish_ratio": "feature_lake.book_replenish_ratio",
            "queue_depletion_rate": "queue_depletion_rate_bid+ask",
            "wobi_l1": "(bb_sz-ba_sz)/(bb_sz+ba_sz)",
            "ofi_1s": "micro_dev_delta_rate",
            "ofi_5s": "micro_dev",
            "spread_bp": "feature_lake.spread_bp",
            "micro_dev_bp": "feature_lake.micro_dev",
        },
        "leak_guard": "no fwd_/label_/FILL/AE predictors",
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, OUT)
    print(
        f"[agent_manifest] out={OUT} pass_s2={len(pass_s2)} "
        f"feats={unique_feats} latest={latest['hypothesis_id']} "
        f"p={latest.get('p_value')} N={latest.get('oos_n')}",
        flush=True,
    )
    for r in pass_s2:
        print(
            f"[agent_manifest] pass_s2 {r.get('hypothesis_id')} feat={r.get('feature')} "
            f"p={r.get('p_value')} N={r.get('oos_n')} src={r.get('source_file')}",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
