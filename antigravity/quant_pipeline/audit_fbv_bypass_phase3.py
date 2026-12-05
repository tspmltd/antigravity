#!/usr/bin/env python3
"""FBV Bypass Audit PHASE-3 — Momentum Truth Audit.

All FAKEBO_VETO_BYPASS samples:
  T+5/10/20/30s: return_bp, sma30, refill_persistence, micro_dev, imbalance, taker_volume
  extras: delta_sma30_20s, delta_refill_persistence_20s, delta_micro_dev_20s  (20s - 5s)

Classify GOOD_BYPASS (final_pnl_bp > 0) vs BAD_BYPASS.
Compare group means; rank metrics by separation power |GOOD_mean - BAD_mean|.

WIRE=NO · research only.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from antigravity.quant_pipeline.audit_fbv_bypass_phase2 import (
    FEATS,
    HORIZONS,
    OUT,
    _classify,
    _horizon_feats,
    _load_bypass_trades,
    _load_ob_window,
    _parse_ts,
)

JST = timezone(timedelta(hours=9))
DELTA_KEYS = (
    "delta_sma30_10s",
    "delta_sma30_20s",
    "delta_refill_10s",
    "delta_refill_20s",
    "delta_refill_persistence_20s",  # alias kept for phase2 compat
    "delta_micro_dev_20s",
)
# also score these for separation (horizons + deltas + return deltas)
SCORE_KEYS = (
    # horizon snapshots
    "h5_return_bp",
    "h5_sma30",
    "h5_refill_persistence",
    "h5_micro_dev",
    "h5_imbalance",
    "h5_taker_volume",
    "h10_return_bp",
    "h10_sma30",
    "h10_refill_persistence",
    "h10_micro_dev",
    "h10_imbalance",
    "h10_taker_volume",
    "h20_return_bp",
    "h20_sma30",
    "h20_refill_persistence",
    "h20_micro_dev",
    "h20_imbalance",
    "h20_taker_volume",
    "h30_return_bp",
    "h30_sma30",
    "h30_refill_persistence",
    "h30_micro_dev",
    "h30_imbalance",
    "h30_taker_volume",
    # explicit deltas (20 - 5)
    "delta_sma30_10s",
    "delta_sma30_20s",
    "delta_refill_10s",
    "delta_refill_20s",
    "delta_refill_persistence_20s",
    "delta_micro_dev_20s",
    "delta_return_bp_20s",
    "delta_imbalance_20s",
    "delta_taker_volume_20s",
)


def _deltas(horizons: Dict[str, Dict[str, Any]]) -> Dict[str, Optional[float]]:
    h5 = horizons.get("5") or {}
    h10 = horizons.get("10") or {}
    h20 = horizons.get("20") or {}

    def d(a: Dict[str, Any], b: Dict[str, Any], key: str) -> Optional[float]:
        x, y = a.get(key), b.get(key)
        if x is None or y is None:
            return None
        try:
            return round(float(y) - float(x), 6)
        except (TypeError, ValueError):
            return None

    d_refill_20 = d(h5, h20, "refill_persistence")
    return {
        "delta_sma30_10s": d(h5, h10, "sma30"),
        "delta_sma30_20s": d(h5, h20, "sma30"),
        "delta_refill_10s": d(h5, h10, "refill_persistence"),
        "delta_refill_20s": d_refill_20,
        "delta_refill_persistence_10s": d(h5, h10, "refill_persistence"),
        "delta_refill_persistence_20s": d_refill_20,
        "delta_micro_dev_20s": d(h5, h20, "micro_dev"),
        "delta_return_bp_20s": d(h5, h20, "return_bp"),
        "delta_imbalance_20s": d(h5, h20, "imbalance"),
        "delta_taker_volume_20s": d(h5, h20, "taker_volume"),
    }


def _flat_features(sample: Dict[str, Any]) -> Dict[str, Optional[float]]:
    flat: Dict[str, Optional[float]] = {}
    for h in HORIZONS:
        block = (sample.get("horizons") or {}).get(str(h)) or {}
        for f in FEATS:
            v = block.get(f)
            flat[f"h{h}_{f}"] = None if v is None else float(v)
    for k, v in (sample.get("deltas") or {}).items():
        flat[k] = None if v is None else float(v)
    return flat


def _group_means(samples: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not samples:
        return {"n": 0}
    flats = [_flat_features(s) for s in samples]
    out: Dict[str, Any] = {"n": len(samples)}
    # horizon means
    for h in HORIZONS:
        block = {}
        for f in FEATS:
            key = f"h{h}_{f}"
            vals = [x[key] for x in flats if x.get(key) is not None and np.isfinite(x[key])]
            block[f] = round(float(np.mean(vals)), 6) if vals else None
        out[f"T+{h}s"] = block
    # delta means
    for k in (
        "delta_sma30_10s",
        "delta_sma30_20s",
        "delta_refill_10s",
        "delta_refill_20s",
        "delta_refill_persistence_20s",
        "delta_micro_dev_20s",
        "delta_return_bp_20s",
        "delta_imbalance_20s",
        "delta_taker_volume_20s",
    ):
        vals = [x[k] for x in flats if x.get(k) is not None and np.isfinite(x[k])]
        out[k] = round(float(np.mean(vals)), 6) if vals else None
    out["final_pnl_bp_mean"] = round(
        float(np.mean([float(s["final_pnl_bp"]) for s in samples])), 4
    )
    return out


def _separation_rank(
    good: List[Dict[str, Any]], bad: List[Dict[str, Any]]
) -> Dict[str, Any]:
    """Rank by |mean_G - mean_B|; also Cohen-like d when both n>=2 possible later."""
    if not good or not bad:
        return {
            "status": "INSUFFICIENT_GROUPS",
            "reason": f"need both GOOD and BAD; got good={len(good)} bad={len(bad)}",
            "ranking": [],
            "top_separator": None,
        }
    gf = [_flat_features(s) for s in good]
    bf = [_flat_features(s) for s in bad]
    rows = []
    for k in SCORE_KEYS:
        gv = [x[k] for x in gf if x.get(k) is not None and np.isfinite(x[k])]
        bv = [x[k] for x in bf if x.get(k) is not None and np.isfinite(x[k])]
        if not gv or not bv:
            continue
        mg, mb = float(np.mean(gv)), float(np.mean(bv))
        sg = float(np.std(gv, ddof=1)) if len(gv) > 1 else 0.0
        sb = float(np.std(bv, ddof=1)) if len(bv) > 1 else 0.0
        # pooled std for effect size; if zero use abs diff only
        pooled = np.sqrt((sg**2 + sb**2) / 2.0) if (sg + sb) > 0 else None
        abs_diff = abs(mg - mb)
        effect = (abs_diff / pooled) if pooled and pooled > 1e-12 else None
        rows.append(
            {
                "metric": k,
                "good_mean": round(mg, 6),
                "bad_mean": round(mb, 6),
                "abs_diff": round(abs_diff, 6),
                "effect_size": None if effect is None else round(float(effect), 4),
                "n_good": len(gv),
                "n_bad": len(bv),
            }
        )
    # primary sort: effect_size if available for all, else abs_diff
    rows.sort(key=lambda r: (r["effect_size"] is not None, r["effect_size"] or 0.0, r["abs_diff"]), reverse=True)
    # stable: prefer abs_diff when effect ties / None
    rows.sort(key=lambda r: r["abs_diff"], reverse=True)
    top = rows[0] if rows else None
    return {
        "status": "OK",
        "ranking": rows,
        "top_separator": top,
        "score_rule": "|GOOD_mean - BAD_mean| (abs_diff); effect_size reported when std available",
    }


def _provisional_bad_signature(bad: List[Dict[str, Any]]) -> Dict[str, Any]:
    """When GOOD empty: rank |delta| magnitude on BAD as candidate separators."""
    if not bad:
        return {"status": "NO_BAD"}
    flats = [_flat_features(s) for s in bad]
    cands = []
    for k in DELTA_KEYS + ("delta_return_bp_20s", "delta_imbalance_20s", "delta_taker_volume_20s"):
        vals = [x[k] for x in flats if x.get(k) is not None and np.isfinite(x[k])]
        if not vals:
            continue
        m = float(np.mean(vals))
        cands.append({"metric": k, "bad_mean": round(m, 6), "abs_mean": round(abs(m), 6)})
    cands.sort(key=lambda r: r["abs_mean"], reverse=True)
    return {
        "status": "PROVISIONAL_BAD_ONLY",
        "note": "GOOD=0 → cannot score separation; ranking |BAD mean delta| as death signature candidates",
        "ranking": cands,
        "top_candidate": cands[0] if cands else None,
    }


def run() -> Dict[str, Any]:
    trades = _load_bypass_trades()
    samples: List[Dict[str, Any]] = []
    for i, t in enumerate(trades, 1):
        entry_ts = _parse_ts(t["entry_ts"])
        exit_ts = _parse_ts(t["exit_ts"])
        df = _load_ob_window(entry_ts, max(exit_ts, entry_ts + timedelta(seconds=35)))
        horizons = {
            str(h): _horizon_feats(df, entry_ts, t["entry_price"], t["side"], h) for h in HORIZONS
        }
        deltas = _deltas(horizons)
        label = _classify(t["final_pnl_bp"])
        samples.append(
            {
                "id": f"BYPASS_{i:03d}",
                "label": label,
                "side": t["side"],
                "entry_ts": t["entry_ts"],
                "exit_ts": t["exit_ts"],
                "entry_price": t["entry_price"],
                "final_pnl_bp": t["final_pnl_bp"],
                "exit_reason": t["exit_reason"],
                "truth_at_bypass": {
                    "cluster": (t["truth"] or {}).get("cluster"),
                    "metrics": (t["truth"] or {}).get("metrics"),
                },
                "horizons": horizons,
                "deltas": deltas,
                "ob_ticks": int(len(df)),
            }
        )

    good = [s for s in samples if s["label"] == "GOOD_BYPASS"]
    bad = [s for s in samples if s["label"] == "BAD_BYPASS"]
    g_mean = _group_means(good)
    b_mean = _group_means(bad)
    sep = _separation_rank(good, bad)
    prov = _provisional_bad_signature(bad) if not good else None

    # GOOD - BAD mean table for requested fields
    diff: Dict[str, Any] = {}
    for h in HORIZONS:
        key = f"T+{h}s"
        gb = (g_mean.get(key) or {}) if g_mean.get("n") else {}
        bb = (b_mean.get(key) or {}) if b_mean.get("n") else {}
        d = {}
        for f in FEATS:
            gv, bv = gb.get(f), bb.get(f)
            d[f] = None if gv is None or bv is None else round(float(gv) - float(bv), 6)
        diff[key] = d
    for k in DELTA_KEYS:
        gv, bv = g_mean.get(k), b_mean.get(k)
        diff[k] = None if gv is None or bv is None else round(float(gv) - float(bv), 6)

    report = {
        "phase": "FBV_BYPASS_AUDIT_PHASE3_MOMENTUM_TRUTH",
        "ts_jst": datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST"),
        "n_bypass": len(samples),
        "n_good": len(good),
        "n_bad": len(bad),
        "classification_rule": "GOOD_BYPASS if final_pnl_bp > 0 else BAD_BYPASS",
        "samples": samples,
        "GOOD_BYPASS_mean": g_mean,
        "BAD_BYPASS_mean": b_mean,
        "GOOD_minus_BAD": diff,
        "separation": sep,
        "provisional_bad_signature": prov,
        "gate": {
            "pnl_eval": "DO_NOT_EVAL_PORTFOLIO_PNL",
            "step1_n": 30,
            "current_n": len(samples),
            "separation_ready": bool(good and bad),
        },
    }

    OUT.mkdir(parents=True, exist_ok=True)
    out_json = OUT / "FBV_BYPASS_AUDIT_PHASE3.json"
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    lines = [
        "# FBV Bypass Audit PHASE-3 — Momentum Truth",
        "",
        f"n=`{len(samples)}` · GOOD=`{len(good)}` · BAD=`{len(bad)}`",
        "",
        "## Top separator",
        "",
    ]
    if sep.get("status") == "OK" and sep.get("top_separator"):
        t = sep["top_separator"]
        lines.append(
            f"**{t['metric']}** · |Δ|=`{t['abs_diff']}` · GOOD=`{t['good_mean']}` · BAD=`{t['bad_mean']}`"
        )
    else:
        lines.append(f"INSUFFICIENT: `{sep.get('reason')}`")
        if prov and prov.get("top_candidate"):
            c = prov["top_candidate"]
            lines.append(
                f"provisional BAD signature #1: **{c['metric']}** = `{c['bad_mean']}`"
            )
    lines += ["", "## BAD mean deltas (5→20s)", ""]
    if b_mean.get("n"):
        for k in DELTA_KEYS:
            lines.append(f"- `{k}` = `{b_mean.get(k)}`")
    lines += ["", "## Samples", ""]
    for s in samples:
        d = s.get("deltas") or {}
        lines.append(
            f"- `{s['id']}` **{s['label']}** pnl=`{s['final_pnl_bp']}` "
            f"Δsma30=`{d.get('delta_sma30_20s')}` "
            f"Δrefill_p=`{d.get('delta_refill_persistence_20s')}` "
            f"Δmicro=`{d.get('delta_micro_dev_20s')}`"
        )
    (OUT / "FBV_BYPASS_AUDIT_PHASE3.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report


def main() -> int:
    r = run()
    summary = {
        "n_bypass": r["n_bypass"],
        "n_good": r["n_good"],
        "n_bad": r["n_bad"],
        "separation": r["separation"],
        "provisional_bad_signature": r.get("provisional_bad_signature"),
        "BAD_BYPASS_mean": {
            k: r["BAD_BYPASS_mean"].get(k)
            for k in ["n", "T+5s", "T+10s", "T+20s", "T+30s"] + list(DELTA_KEYS)
            if k in r["BAD_BYPASS_mean"] or k == "n"
        },
        "GOOD_BYPASS_mean_n": r["GOOD_BYPASS_mean"].get("n"),
        "out": str(OUT / "FBV_BYPASS_AUDIT_PHASE3.json"),
    }
    # include sample horizon tables compact
    summary["samples"] = [
        {
            "id": s["id"],
            "label": s["label"],
            "final_pnl_bp": s["final_pnl_bp"],
            "deltas": s["deltas"],
            "T": {
                f"T+{h}s": {k: (s["horizons"].get(str(h)) or {}).get(k) for k in FEATS}
                for h in HORIZONS
            },
        }
        for s in r["samples"]
    ]
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
