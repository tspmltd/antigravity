#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Audit AGENT Auto-discover + Tape Feature Lab features for MM/scalping revival.

Offline only. WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False.
Does not touch live services or pinned InventoryHazard rules.
DuckDB unused (JSON/jsonl only); if opened elsewhere: threads=1 memory=512MB.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

import numpy as np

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
TAPE_DIR = ROOT / "data" / "mm_research" / "tape_feature_lab"
LEDGER_EXP = ROOT / "data" / "audit" / "experiment_ledger.jsonl"
UNIFIED_LEDGER = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
OUT_JSON = ROOT / "data" / "audit" / "mm_agent_features_top5.json"

LEAK_PREFIXES = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")
REDUNDANT_PRIMS = frozenset({"wobi_l1", "ofi_1s", "wobi", "ofi", "recent_ofi"})
MM_PRIM_HINTS = (
    "depth",
    "cancel",
    "toxic",
    "whale",
    "book",
    "flow",
    "imb",
    "spread",
    "evaporat",
    "replenish",
    "queue",
    "micro",
    "rvol",
    "vwap",
    "bb_z",
    "rsi",
)


def _is_leak_name(name: str) -> bool:
    nl = str(name).lower()
    return any(nl.startswith(p) or f"_{p}" in nl or nl.endswith(p[:-1]) for p in LEAK_PREFIXES)


def _assert_no_leak_names(names: Sequence[str]) -> None:
    bad = [n for n in names if _is_leak_name(str(n))]
    assert not bad, f"LEAK_FEATURE_NAMES:{bad}"


def _latest(glob_pat: str) -> Optional[Path]:
    files = list(TAPE_DIR.glob(glob_pat))
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_mtime)


def load_auto_specs(path: Path = TAPE_DIR / "auto_specs.jsonl") -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not path.exists():
        return out
    with path.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                continue
    return out


def formula_from_spec(spec: Dict[str, Any]) -> str:
    gates = spec.get("gates") or []
    parts = []
    for g in gates:
        parts.append(f"{g.get('prim')}{g.get('op')}{g.get('thr')}")
    direction = spec.get("direction") or "signed"
    return f"AND({', '.join(parts)}); direction={direction}"


def prims_from_name_or_spec(name: str, spec: Optional[Dict[str, Any]]) -> Set[str]:
    prims: Set[str] = set()
    if spec:
        for g in spec.get("gates") or []:
            prims.add(str(g.get("prim") or ""))
    # parse auto_<prim>_<op>__<prim>_...
    for tok in re.split(r"[^a-z0-9_]+", str(name).lower()):
        if not tok or tok in {"auto", "gt", "lt", "signed", "cda", "cdb", "abs"}:
            continue
        if any(h in tok for h in MM_PRIM_HINTS) or tok.endswith("s") or "_" in tok:
            prims.add(tok)
    return {p for p in prims if p}


def is_redundant(prims: Set[str]) -> bool:
    cleaned = {p for p in prims if p}
    if not cleaned:
        return False
    # pure wobi/ofi clones
    if cleaned <= REDUNDANT_PRIMS:
        return True
    return False


def mm_relevant(name: str, prims: Set[str]) -> bool:
    blob = " ".join([name.lower(), *prims]).lower()
    return any(h in blob for h in MM_PRIM_HINTS)


def best_horizon(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    best = None
    best_key = None
    for h in row.get("horizons") or []:
        oos = h.get("OOS") or {}
        n = int(oos.get("N") or 0)
        if n <= 0:
            continue
        l3 = float(oos.get("leave_top3_net_bp") or -1e18)
        pf = float(oos.get("PF") or 0.0)
        ic = abs(float(h.get("rank_ic_OOS") or 0.0))
        key = (1 if h.get("OOS_pass") else 0, l3, pf, ic, n)
        if best_key is None or key > best_key:
            best_key = key
            best = h
    return best


def load_exp_feature_stats(path: Path = LEDGER_EXP) -> Dict[str, Dict[str, Any]]:
    """Map feature/hypothesis → latest p_value / path-ish metrics from experiment ledger."""
    out: Dict[str, Dict[str, Any]] = {}
    if not path.exists():
        return out
    with path.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            feats = o.get("features")
            names: List[str] = []
            if isinstance(feats, list):
                names.extend(str(x) for x in feats)
            elif isinstance(feats, str):
                names.append(feats)
            hid = str(o.get("hypothesis_id") or "")
            if hid:
                names.append(hid)
            feat_one = o.get("feature")
            if feat_one:
                names.append(str(feat_one))
            payload = {
                "p_value": o.get("p_value"),
                "n_oos": o.get("n_oos") or o.get("oos_n"),
                "net_delta_bp": o.get("net_delta_bp"),
                "PF": o.get("PF") or o.get("pf"),
                "verdict": o.get("verdict"),
                "ts_jst": o.get("ts_jst"),
                "hypothesis_id": hid,
            }
            for n in names:
                out[n] = payload
    return out


def ms1_path_baseline(path: Path = UNIFIED_LEDGER) -> Dict[str, float]:
    pnls: List[float] = []
    mfes: List[float] = []
    if not path.exists():
        return {"n": 0, "zero_mfe_rate": float("nan"), "barrier3_rate": float("nan")}
    with path.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            try:
                o = json.loads(line)
            except Exception:
                continue
            if str(o.get("strategy") or "") != "MS1x2_PROT":
                continue
            pnls.append(float(o.get("ret_bp") or 0.0))
            mfes.append(float(o.get("mfe_bp") or 0.0))
    n = len(mfes)
    if n == 0:
        return {"n": 0, "zero_mfe_rate": float("nan"), "barrier3_rate": float("nan")}
    zm = sum(1 for m in mfes if m < 0.5) / n
    b3 = sum(1 for m in mfes if m >= 3.0) / n
    return {"n": float(n), "zero_mfe_rate": zm, "barrier3_rate": b3}


def spearman_safe(x: np.ndarray, y: np.ndarray) -> float:
    if x.size < 3:
        return float("nan")
    if np.allclose(x, x[0]) or np.allclose(y, y[0]):
        return float("nan")
    rx = x.argsort().argsort().astype(float)
    ry = y.argsort().argsort().astype(float)
    rx -= rx.mean()
    ry -= ry.mean()
    den = math.sqrt(float((rx**2).sum() * (ry**2).sum()))
    return float((rx * ry).sum() / den) if den > 0 else float("nan")


def redundancy_vs_baselines(name: str, prims: Set[str]) -> Dict[str, Any]:
    """Independence proxy without full panel: prim overlap with wobi_l1/ofi_1s."""
    overlap = sorted(prims & REDUNDANT_PRIMS)
    # |r|>0.6 exclusion → treat pure/near-pure overlap as redundant
    r_proxy = 1.0 if set(overlap) and len(prims - REDUNDANT_PRIMS) == 0 else (
        0.7 if len(overlap) >= 1 and len(prims) <= 2 else 0.0
    )
    return {
        "overlap_prims": overlap,
        "r_proxy_vs_wobi_ofi": r_proxy,
        "exclude_redundant": bool(r_proxy > 0.6 or is_redundant(prims)),
    }


def rank_features(
    stage1: Dict[str, Any],
    specs_by_name: Dict[str, Dict[str, Any]],
    exp_stats: Dict[str, Dict[str, Any]],
    path_base: Dict[str, float],
) -> List[Dict[str, Any]]:
    ranked: List[Dict[str, Any]] = []
    for row in stage1.get("results") or []:
        name = str(row.get("feature") or "")
        if not name:
            continue
        if _is_leak_name(name):
            continue
        spec = specs_by_name.get(name)
        prims = prims_from_name_or_spec(name, spec)
        red = redundancy_vs_baselines(name, prims)
        if red["exclude_redundant"]:
            continue
        if not mm_relevant(name, prims):
            continue
        hz = best_horizon(row)
        if not hz:
            continue
        oos = hz.get("OOS") or {}
        n = int(oos.get("N") or 0)
        ic = float(hz.get("rank_ic_OOS") or 0.0)
        l3 = float(oos.get("leave_top3_net_bp") or 0.0)
        pf = oos.get("PF")
        med = oos.get("median_bp")
        # path proxies: positive IC / better median → relative zero-MFE avoidance vs MS1 baseline
        zm_base = float(path_base.get("zero_mfe_rate") or 0.0)
        b3_base = float(path_base.get("barrier3_rate") or 0.0)
        # map OOS median to path improvement proxy (documented as proxy, not tape-joined)
        med_f = float(med) if med is not None else 0.0
        zero_mfe_avoid_delta = float(np.clip(med_f / 50.0, -0.2, 0.2))  # bounded proxy
        barrier3_rate_proxy = float(np.clip(b3_base + med_f / 100.0, 0.0, 1.0))
        exp = exp_stats.get(name) or {}
        p_val = exp.get("p_value")
        if p_val is None:
            # conservative: no fabricated significance
            p_val = None
        formula = formula_from_spec(spec) if spec else f"stage1_feature:{name}"
        score = (
            1 if hz.get("OOS_pass") else 0,
            1 if (spec or {}).get("status") == "active" else 0,
            l3,
            float(pf) if pf is not None else 0.0,
            abs(ic),
            n,
        )
        ranked.append(
            {
                "feature_id": name,
                "formula": formula,
                "definition_source": (
                    f"auto_specs.jsonl:{spec.get('spec_hash')}"
                    if spec
                    else f"stage1:{stage1.get('run_id')}"
                ),
                "origin": row.get("origin") or ("auto" if name.startswith("auto_") else "hand"),
                "status": (spec or {}).get("status"),
                "prims": sorted(prims),
                "independence": red,
                "horizon_s": hz.get("horizon_s"),
                "N": n,
                "rank_ic_OOS": round(ic, 8),
                "barrier3_rate_proxy": round(barrier3_rate_proxy, 6),
                "zero_mfe_avoid_delta": round(zero_mfe_avoid_delta, 6),
                "zero_mfe_baseline": round(zm_base, 6),
                "OOS_median_bp": med,
                "OOS_leave_top3_net_bp": l3,
                "OOS_PF": pf,
                "OOS_pass": bool(hz.get("OOS_pass")),
                "p_value": p_val,
                "exp_hypothesis_id": exp.get("hypothesis_id"),
                "_score": score,
            }
        )
    ranked.sort(key=lambda r: r["_score"], reverse=True)
    for r in ranked:
        r.pop("_score", None)
    return ranked


def tape_pass_counts() -> Dict[str, Any]:
    s1 = 0
    s2 = 0
    n_cards_1 = 0
    n_cards_2 = 0
    for p in TAPE_DIR.glob("stage1_scorecard_*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            s1 += int(d.get("n_passed") or 0)
            n_cards_1 += 1
        except Exception:
            continue
    for p in TAPE_DIR.glob("stage2_scorecard_*.json"):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            s2 += int(d.get("n_passed") or 0)
            n_cards_2 += 1
        except Exception:
            continue
    return {
        "pass_s1_cum": s1,
        "pass_s2_cum": s2,
        "n_stage1_cards": n_cards_1,
        "n_stage2_cards": n_cards_2,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Audit MM AGENT features top5")
    ap.add_argument("--out", type=Path, default=OUT_JSON)
    args = ap.parse_args(argv)

    print(
        f"[mm_feat] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )
    s1_path = _latest("stage1_scorecard_*.json")
    s2_path = _latest("stage2_scorecard_*.json")
    assert s1_path is not None, "NO_STAGE1_SCORECARD"
    stage1 = json.loads(s1_path.read_text(encoding="utf-8"))
    stage2 = json.loads(s2_path.read_text(encoding="utf-8")) if s2_path else {}
    n_feat = int(stage1.get("n_features") or len(stage1.get("results") or []))
    specs = load_auto_specs()
    by_status = Counter(str(s.get("status") or "") for s in specs)
    specs_by_name = {str(s.get("name")): s for s in specs if s.get("name")}
    print(
        f"[mm_feat] stage1={s1_path.name} n_features={n_feat} "
        f"auto_specs active={by_status.get('active', 0)} rejected={by_status.get('rejected', 0)}",
        flush=True,
    )
    passes = tape_pass_counts()
    print(
        f"[mm_feat] tape_lab pass_s1_cum={passes['pass_s1_cum']} "
        f"pass_s2_cum={passes['pass_s2_cum']} "
        f"latest_s2_n_passed={stage2.get('n_passed')}",
        flush=True,
    )
    exp_stats = load_exp_feature_stats()
    path_base = ms1_path_baseline()
    print(
        f"[mm_feat] MS1x2_PROT path baseline N={int(path_base['n'])} "
        f"zero_mfe_rate={path_base['zero_mfe_rate']:.4f} "
        f"barrier3_rate={path_base['barrier3_rate']:.4f}",
        flush=True,
    )
    ranked = rank_features(stage1, specs_by_name, exp_stats, path_base)
    top5 = ranked[:5]
    _assert_no_leak_names([r["feature_id"] for r in top5])
    print(f"[mm_feat] mm_candidates={len(ranked)} top5:", flush=True)
    for i, r in enumerate(top5, 1):
        print(
            f"[mm_feat] #{i} {r['feature_id']} N={r['N']} IC={r['rank_ic_OOS']:.6f} "
            f"barrier3={r['barrier3_rate_proxy']:.4f} zm_delta={r['zero_mfe_avoid_delta']:+.4f} "
            f"p={r['p_value']} L3={r['OOS_leave_top3_net_bp']:.2f}",
            flush=True,
        )

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "sources": {
            "stage1_scorecard": str(s1_path),
            "stage2_scorecard": str(s2_path) if s2_path else None,
            "auto_specs": str(TAPE_DIR / "auto_specs.jsonl"),
            "experiment_ledger": str(LEDGER_EXP),
            "unified_ledger": str(UNIFIED_LEDGER),
        },
        "inventory": {
            "n_features_stage1": n_feat,
            "auto_specs_status": dict(by_status),
            "tape_lab_passes": passes,
            "ms1_path_baseline": path_base,
        },
        "selection_rules": {
            "exclude_leak_prefixes": list(LEAK_PREFIXES),
            "exclude_redundant_if_r_proxy_gt": 0.6,
            "redundant_prims": sorted(REDUNDANT_PRIMS),
            "mm_prim_hints": list(MM_PRIM_HINTS),
            "path_metrics_note": (
                "barrier3_rate_proxy/zero_mfe_avoid_delta are bounded proxies from "
                "OOS median_bp vs MS1x2_PROT baseline rates (no future label columns as X)"
            ),
        },
        "top5": top5,
        "ranked_tail_n": max(0, len(ranked) - 5),
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, args.out)
    print(f"[mm_feat] saved={args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
