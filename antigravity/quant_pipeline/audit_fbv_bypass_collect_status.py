#!/usr/bin/env python3
"""FBV bypass collection status + optional separation (refuses if n < 30).

修繕1 status · 修繕2 feature check · 修繕3 AUC/IG when n>=30 · 修繕4 never here.
"""
from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from antigravity.quant_pipeline.audit_fbv_bypass_phase2 import OUT, _load_bypass_trades
from antigravity.quant_pipeline.audit_fbv_bypass_phase3 import run as run_phase3

JST = timezone(timedelta(hours=9))
TARGET_N = 100
SPECIMENS = OUT / "bypass_specimens.jsonl"
STATUS_PATH = OUT / "COLLECT_STATUS.json"

DELTA_REQ = (
    "delta_sma30_10s",
    "delta_sma30_20s",
    "delta_refill_10s",
    "delta_refill_20s",
    "delta_micro_dev_20s",
)


def _load_specimens() -> List[Dict[str, Any]]:
    if not SPECIMENS.exists():
        return []
    out = []
    for line in SPECIMENS.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _auc(y: np.ndarray, s: np.ndarray) -> Optional[float]:
    """Mann-Whitney AUC for binary y in {0,1}, score s (higher → class 1)."""
    if y.size < 2 or len(np.unique(y)) < 2:
        return None
    pos = s[y == 1]
    neg = s[y == 0]
    if pos.size == 0 or neg.size == 0:
        return None
    # P(score_pos > score_neg) + 0.5 P(eq)
    wins = 0.0
    for p in pos:
        wins += float(np.sum(p > neg) + 0.5 * np.sum(p == neg))
    return float(wins / (pos.size * neg.size))


def _information_gain(y: np.ndarray, x: np.ndarray, n_bins: int = 4) -> Optional[float]:
    if y.size < 2 or len(np.unique(y)) < 2:
        return None
    mask = np.isfinite(x) & np.isfinite(y)
    y = y[mask]
    x = x[mask]
    if y.size < 4:
        return None

    def _entropy(yy: np.ndarray) -> float:
        if yy.size == 0:
            return 0.0
        p = np.bincount(yy.astype(int), minlength=2).astype(float)
        p = p[p > 0] / yy.size
        return float(-np.sum(p * np.log2(p)))

    h0 = _entropy(y)
    try:
        qs = np.quantile(x, np.linspace(0, 1, n_bins + 1))
    except Exception:
        return None
    qs = np.unique(qs)
    if qs.size < 3:
        return None
    bins = np.digitize(x, qs[1:-1], right=True)
    h1 = 0.0
    for b in np.unique(bins):
        yy = y[bins == b]
        h1 += (yy.size / y.size) * _entropy(yy)
    return float(h0 - h1)


def _separation(samples: List[Dict[str, Any]]) -> Dict[str, Any]:
    """修繕3: AUC + IG on delta features. Caller must ensure n>=30 and both classes."""
    rows = []
    for s in samples:
        label = s.get("label") or ("GOOD_BYPASS" if float(s.get("final_pnl_bp") or 0) > 0 else "BAD_BYPASS")
        d = s.get("deltas") or {}
        feat = {
            "delta_sma30_10s": d.get("delta_sma30_10s"),
            "delta_sma30_20s": d.get("delta_sma30_20s"),
            "delta_refill_10s": d.get("delta_refill_10s", d.get("delta_refill_persistence_10s")),
            "delta_refill_20s": d.get("delta_refill_20s", d.get("delta_refill_persistence_20s")),
            "delta_micro_dev_20s": d.get("delta_micro_dev_20s"),
        }
        # also from phase3 naming
        if feat["delta_sma30_20s"] is None:
            feat["delta_sma30_20s"] = d.get("delta_sma30_20s")
        rows.append((1 if label == "GOOD_BYPASS" else 0, feat))

    y = np.array([r[0] for r in rows], dtype=float)
    ranking = []
    for key in DELTA_REQ:
        x = np.array([r[1].get(key) if r[1].get(key) is not None else np.nan for r in rows], dtype=float)
        # for "decay worse on BAD": lower delta → BAD → score = -x for AUC toward GOOD
        auc = _auc(y, -x)  # higher (-delta) → more GOOD if decay hurts
        auc_raw = _auc(y, x)
        ig = _information_gain(y, x)
        # pick better orientation for AUC
        best_auc = None
        orient = None
        if auc is not None or auc_raw is not None:
            if auc is None:
                best_auc, orient = auc_raw, "raw"
            elif auc_raw is None:
                best_auc, orient = auc, "negated"
            else:
                if auc >= auc_raw:
                    best_auc, orient = auc, "negated"
                else:
                    best_auc, orient = auc_raw, "raw"
        ranking.append(
            {
                "metric": key,
                "auc": None if best_auc is None else round(best_auc, 4),
                "auc_orientation": orient,
                "information_gain": None if ig is None else round(ig, 4),
                "n_finite": int(np.isfinite(x).sum()),
            }
        )
    ranking.sort(key=lambda r: (r["auc"] is not None, r["auc"] or 0.0), reverse=True)
    return {
        "status": "OK",
        "method": "AUC (Mann-Whitney) + Information Gain (quantile bins); SHAP deferred (n small / no tree yet)",
        "ranking": ranking,
        "top_separator": ranking[0] if ranking else None,
    }


def build_status(*, force_sep: bool = False) -> Dict[str, Any]:
    # Prefer online specimens; fallback rebuild via phase3
    specimens = _load_specimens()
    audit_trades = _load_bypass_trades()
    n_audit = len(audit_trades)
    n_spec = len([s for s in specimens if s.get("finalized")])

    # refresh phase3 offline features (always safe)
    phase3 = run_phase3()
    samples = phase3.get("samples") or []
    # merge deltas naming for 修繕2
    for s in samples:
        d = s.setdefault("deltas", {})
        h5 = (s.get("horizons") or {}).get("5") or {}
        h10 = (s.get("horizons") or {}).get("10") or {}
        h20 = (s.get("horizons") or {}).get("20") or {}

        def _dd(a, b, key):
            if a.get(key) is None or b.get(key) is None:
                return None
            return round(float(b[key]) - float(a[key]), 6)

        d["delta_sma30_10s"] = _dd(h5, h10, "sma30")
        d["delta_sma30_20s"] = d.get("delta_sma30_20s") or _dd(h5, h20, "sma30")
        d["delta_refill_10s"] = _dd(h5, h10, "refill_persistence")
        d["delta_refill_20s"] = d.get("delta_refill_persistence_20s") or _dd(h5, h20, "refill_persistence")
        d["delta_refill_persistence_10s"] = d["delta_refill_10s"]
        d["delta_refill_persistence_20s"] = d["delta_refill_20s"]
        d["delta_micro_dev_20s"] = d.get("delta_micro_dev_20s") or _dd(h5, h20, "micro_dev")

    labels = Counter(s.get("label") for s in samples)
    n = len(samples)
    feat_ok = all(
        all((s.get("deltas") or {}).get(k) is not None for k in DELTA_REQ) for s in samples
    ) if samples else False

    sep: Dict[str, Any]
    if n >= TARGET_N and labels.get("GOOD_BYPASS", 0) > 0 and labels.get("BAD_BYPASS", 0) > 0:
        sep = _separation(samples)
    elif force_sep:
        sep = {
            "status": "REFUSED",
            "reason": f"force ignored: need n>={TARGET_N} and both classes (n={n}, labels={dict(labels)})",
        }
    else:
        sep = {
            "status": "REFUSED",
            "reason": f"n={n} < {TARGET_N} or missing class (labels={dict(labels)}) — 修繕3待ち",
        }

    status = {
        "ts_jst": datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST"),
        "repair": {
            "1_collect": {
                "target": TARGET_N,
                "n_bypass_phase3": n,
                "n_audit_bypass": n_audit,
                "n_online_specimens": n_spec,
                "n_good": labels.get("GOOD_BYPASS", 0),
                "n_bad": labels.get("BAD_BYPASS", 0),
                "progress_pct": round(100.0 * n / TARGET_N, 1),
                "done": n >= TARGET_N,
            },
            "2_features": {
                "required": list(DELTA_REQ),
                "present_on_all_samples": feat_ok,
                "done": feat_ok and n > 0,
            },
            "3_separation": sep,
            "4_gate": {
                "implemented": False,
                "allowed": False,
                "reason": f"実装禁止 until n>={TARGET_N} (current n={n})",
            },
        },
        "forbidden_now": ["threshold_tune", "bypass_stop", "truth_layer_rewrite"],
        "next_question": "Liquidity Alive → Decaying → Dead (3-stage)",
        "samples_preview": [
            {
                "id": s.get("id"),
                "label": s.get("label"),
                "final_pnl_bp": s.get("final_pnl_bp"),
                "deltas": {k: (s.get("deltas") or {}).get(k) for k in DELTA_REQ},
            }
            for s in samples
        ],
    }
    OUT.mkdir(parents=True, exist_ok=True)
    STATUS_PATH.write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # also persist enriched phase3 with 修繕2 keys
    p3_path = OUT / "FBV_BYPASS_AUDIT_PHASE3.json"
    if p3_path.exists():
        blob = json.loads(p3_path.read_text(encoding="utf-8"))
        blob["samples"] = samples
        blob["repair2_deltas"] = list(DELTA_REQ)
        p3_path.write_text(json.dumps(blob, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return status


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--force-sep", action="store_true", help="ignored unless n>=30")
    args = ap.parse_args()
    st = build_status(force_sep=bool(args.force_sep))
    r1 = st["repair"]["1_collect"]
    print(
        json.dumps(
            {
                "collect": f"{r1['n_bypass_phase3']}/{r1['target']} ({r1['progress_pct']}%)",
                "good_bad": f"{r1['n_good']}/{r1['n_bad']}",
                "features_ok": st["repair"]["2_features"]["present_on_all_samples"],
                "separation": st["repair"]["3_separation"].get("status"),
                "gate": st["repair"]["4_gate"],
                "out": str(STATUS_PATH),
                "preview": st["samples_preview"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
