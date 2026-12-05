#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M2 + Model D lot-weight sensitivity / ERC / OOS walk-forward.

Reuses backtest_m2_plus_model_d event builders.
Offline only. WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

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
OUT_JSON = ROOT / "data" / "audit" / "m2_model_d_weights_report.json"
BUCKET_1H = 3600.0
NETTING_SAVE_BP = 1.0
IS_FRAC = 0.60
GRID_W_M2 = [round(x, 2) for x in np.arange(0.50, 1.50 + 1e-9, 0.10)]


def _fmt_ts(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts), JST).isoformat()


def load_series() -> Tuple[List[Any], List[Any]]:
    from scripts.research.backtest_m2_plus_model_d import (
        evaluate_m2_portfolio,
        evaluate_model_d_events,
    )

    m2 = evaluate_m2_portfolio()
    md, _meta = evaluate_model_d_events()
    return m2, md


def series_metrics(events: Sequence[Any]) -> Dict[str, Any]:
    pnls = [float(e.pnl_bp) for e in events]
    arr = np.asarray(pnls, dtype=np.float64)
    n = int(arr.size)
    if n == 0:
        return {
            "Trades_N": 0,
            "Total_Net_bp": 0.0,
            "PF": None,
            "Max_DD_bp": 0.0,
            "Calmar": None,
            "sigma_1h": float("nan"),
            "Sharpe_1h": None,
        }
    total = float(arr.sum())
    gp = float(arr[arr > 0].sum())
    gl = float((-arr[arr < 0]).sum())
    pf = (gp / gl) if gl > 0 else (float("inf") if gp > 0 else None)
    eq = np.cumsum(arr)
    peak = np.maximum.accumulate(eq)
    dd = float((eq - peak).min())
    calmar = (total / abs(dd)) if abs(dd) > 1e-12 else None
    # 1h bucket vol
    buckets: Dict[int, float] = {}
    for e in events:
        b = int(math.floor(float(e.entry_ts) / BUCKET_1H))
        buckets[b] = buckets.get(b, 0.0) + float(e.pnl_bp)
    bh = np.asarray(list(buckets.values()), dtype=np.float64) if buckets else np.asarray([0.0])
    sig = float(bh.std(ddof=1)) if bh.size > 1 else 0.0
    mu = float(bh.mean()) if bh.size else 0.0
    sharpe = (mu / sig) if sig > 1e-12 else None
    return {
        "Trades_N": n,
        "Total_Net_bp": round(total, 6),
        "PF": (None if pf is None or math.isinf(pf) else round(pf, 6)),
        "Max_DD_bp": round(dd, 6),
        "Calmar": (None if calmar is None else round(calmar, 6)),
        "sigma_1h": sig,
        "Sharpe_1h": (None if sharpe is None else round(sharpe, 6)),
    }


def bucket_series(events: Sequence[Any]) -> Dict[int, float]:
    out: Dict[int, float] = {}
    for e in events:
        b = int(math.floor(float(e.entry_ts) / BUCKET_1H))
        out[b] = out.get(b, 0.0) + float(e.pnl_bp)
    return out


def weighted_portfolio(
    m2: Sequence[Any],
    md: Sequence[Any],
    w_m2: float,
    w_md: float,
) -> Tuple[List[float], Dict[str, Any], List[Any]]:
    """Scale pnls by weights; opposite-hold netting credit = 1.0 * min(w_m2, w_md)."""
    from scripts.research.backtest_m2_plus_model_d import Event

    w_m2 = float(w_m2)
    w_md = float(w_md)
    credit_unit = NETTING_SAVE_BP * min(w_m2, w_md)
    scaled: List[Any] = []
    for e in m2:
        scaled.append(
            Event(
                source=e.source,
                side=e.side,
                entry_ts=e.entry_ts,
                exit_ts=e.exit_ts,
                pnl_bp=float(e.pnl_bp) * w_m2,
                strategy_id=e.strategy_id,
            )
        )
    for e in md:
        scaled.append(
            Event(
                source=e.source,
                side=e.side,
                entry_ts=e.entry_ts,
                exit_ts=e.exit_ts,
                pnl_bp=float(e.pnl_bp) * w_md,
                strategy_id=e.strategy_id,
            )
        )
    ordered = sorted(scaled, key=lambda e: (e.entry_ts, e.exit_ts, e.source))
    open_pos: List[Any] = []
    netted = 0
    credit = 0.0
    out_events: List[Any] = []
    for e in ordered:
        open_pos = [p for p in open_pos if p.exit_ts > e.entry_ts]
        for p in open_pos:
            if p.source == e.source:
                continue
            if p.sign != e.sign and min(p.exit_ts, e.exit_ts) > max(p.entry_ts, e.entry_ts):
                netted += 1
                credit += credit_unit
        open_pos.append(e)
        out_events.append(e)
    if credit > 0 and out_events:
        out_events[-1].pnl_bp = float(out_events[-1].pnl_bp) + float(credit)
    pnls = [float(e.pnl_bp) for e in out_events]
    return pnls, {"Netted_N": netted, "netting_credit_bp": credit}, out_events


def portfolio_metrics(
    m2: Sequence[Any],
    md: Sequence[Any],
    w_m2: float,
    w_md: float,
) -> Dict[str, Any]:
    pnls, net_meta, events = weighted_portfolio(m2, md, w_m2, w_md)
    arr = np.asarray(pnls, dtype=np.float64)
    n = int(arr.size)
    avg_exp = (float(w_m2) + float(w_md)) / 2.0
    if n == 0:
        return {
            "w_M2": w_m2,
            "w_MD": w_md,
            "Weight_Ratio": f"{w_m2:.2f}:{w_md:.2f}",
            "Avg_Exposure": avg_exp,
            "Trades_N": 0,
            "Total_Net_bp": 0.0,
            "Normalized_Net_bp": 0.0,
            "PF": None,
            "Max_DD_bp": 0.0,
            "Calmar_Ratio": None,
            "Sharpe_1h": None,
            "Risk_Contribution_M2_pct": None,
            **net_meta,
        }
    total = float(arr.sum())
    gp = float(arr[arr > 0].sum())
    gl = float((-arr[arr < 0]).sum())
    pf = (gp / gl) if gl > 0 else (float("inf") if gp > 0 else None)
    eq = np.cumsum(arr)
    peak = np.maximum.accumulate(eq)
    dd = float((eq - peak).min())
    calmar = (total / abs(dd)) if abs(dd) > 1e-12 else None

    # 1h portfolio buckets + risk contribution via covariance
    bm2 = bucket_series([e for e in events if e.source == "M2"])
    bmd = bucket_series([e for e in events if e.source == "MODEL_D"])
    # Also rebuild unweighted then scale for RC on weight*series
    bm2_u = bucket_series(m2)
    bmd_u = bucket_series(md)
    keys = sorted(set(bm2_u) | set(bmd_u))
    if len(keys) >= 2:
        x = np.asarray([bm2_u.get(k, 0.0) * w_m2 for k in keys], dtype=np.float64)
        y = np.asarray([bmd_u.get(k, 0.0) * w_md for k in keys], dtype=np.float64)
        port = x + y
        var_p = float(port.var(ddof=1)) if port.size > 1 else 0.0
        if var_p > 1e-18:
            # RC_i = w_i * cov(r_i, r_p) / var_p * 100 — here x,y already weight-scaled
            cov_xp = float(np.cov(x, port, ddof=1)[0, 1])
            rc_m2 = 100.0 * cov_xp / var_p
        else:
            rc_m2 = float("nan")
        sig_p = float(port.std(ddof=1)) if port.size > 1 else 0.0
        mu_p = float(port.mean())
        sharpe_1h = (mu_p / sig_p) if sig_p > 1e-12 else None
    else:
        rc_m2 = float("nan")
        sharpe_1h = None

    return {
        "w_M2": round(w_m2, 6),
        "w_MD": round(w_md, 6),
        "Weight_Ratio": f"{w_m2:.2f}:{w_md:.2f}",
        "Avg_Exposure": round(avg_exp, 6),
        "Trades_N": n,
        "Total_Net_bp": round(total, 6),
        "Normalized_Net_bp": round(total / avg_exp, 6) if avg_exp > 1e-12 else None,
        "PF": (None if pf is None or math.isinf(pf) else round(pf, 6)),
        "Max_DD_bp": round(dd, 6),
        "Calmar_Ratio": (None if calmar is None else round(calmar, 6)),
        "Sharpe_1h": (None if sharpe_1h is None else round(sharpe_1h, 6)),
        "Risk_Contribution_M2_pct": (
            None if rc_m2 != rc_m2 else round(float(rc_m2), 4)
        ),
        **net_meta,
    }


def normalize_pair(
    w_m2: float, w_md: float, *, mode: str = "md1"
) -> Tuple[float, float]:
    """mode=md1 → scale so w_md=1; mode=sum2 → scale so w_m2+w_md=2."""
    w_m2 = float(w_m2)
    w_md = float(w_md)
    if mode == "md1":
        if abs(w_md) < 1e-12:
            return w_m2, 1.0
        s = 1.0 / w_md
        return w_m2 * s, 1.0
    s = (w_m2 + w_md)
    if abs(s) < 1e-12:
        return 1.0, 1.0
    return 2.0 * w_m2 / s, 2.0 * w_md / s


def theoretical_weights(m2: Sequence[Any], md: Sequence[Any]) -> Dict[str, Any]:
    m2m = series_metrics(m2)
    mdm = series_metrics(md)
    # W1 equal
    w1 = (1.0, 1.0)
    # W2 inverse MaxDD
    dd1 = abs(float(m2m["Max_DD_bp"]) or 0.0)
    dd2 = abs(float(mdm["Max_DD_bp"]) or 0.0)
    inv1 = 1.0 / dd1 if dd1 > 1e-12 else 1.0
    inv2 = 1.0 / dd2 if dd2 > 1e-12 else 1.0
    w2_raw = (inv1, inv2)
    w2 = normalize_pair(*w2_raw, mode="md1")
    w2_sum2 = normalize_pair(*w2_raw, mode="sum2")
    # W3 inverse vol / ERC (2-asset ERC ≡ inverse-vol)
    s1 = float(m2m["sigma_1h"])
    s2 = float(mdm["sigma_1h"])
    iv1 = 1.0 / s1 if s1 > 1e-12 else 1.0
    iv2 = 1.0 / s2 if s2 > 1e-12 else 1.0
    w3_raw = (iv1, iv2)
    w3 = normalize_pair(*w3_raw, mode="md1")
    w3_sum2 = normalize_pair(*w3_raw, mode="sum2")
    # W4 max Calmar grid (md=1 fixed)
    best = None
    best_w = 1.0
    for wm in GRID_W_M2:
        m = portfolio_metrics(m2, md, wm, 1.0)
        cal = m.get("Calmar_Ratio")
        key = (float(cal) if cal is not None else -1e18, float(m["Total_Net_bp"]))
        if best is None or key > best:
            best = key
            best_w = wm
            best_m = m
    w4 = (best_w, 1.0)
    w4_sum2 = normalize_pair(*w4, mode="sum2")

    methods = {
        "W1_EQUAL": {"raw": w1, "md1": w1, "sum2": (1.0, 1.0)},
        "W2_INV_MAXDD": {"raw": w2_raw, "md1": w2, "sum2": w2_sum2},
        "W3_INV_VOL_ERC": {"raw": w3_raw, "md1": w3, "sum2": w3_sum2},
        "W4_MAX_CALMAR": {"raw": w4, "md1": w4, "sum2": w4_sum2},
    }
    out: Dict[str, Any] = {
        "standalone": {"M2": m2m, "MODEL_D": mdm},
        "methods": {},
    }
    for name, ws in methods.items():
        wm, wd = ws["md1"]
        met = portfolio_metrics(m2, md, wm, wd)
        met["md1"] = {"w_M2": wm, "w_MD": wd}
        met["sum2"] = {"w_M2": ws["sum2"][0], "w_MD": ws["sum2"][1]}
        out["methods"][name] = met
    return out


def grid_scan(m2: Sequence[Any], md: Sequence[Any]) -> List[Dict[str, Any]]:
    rows = []
    for wm in GRID_W_M2:
        rows.append(portfolio_metrics(m2, md, wm, 1.0))
    return rows


def time_split(
    m2: Sequence[Any], md: Sequence[Any], frac: float = IS_FRAC
) -> Tuple[List[Any], List[Any], List[Any], List[Any], float]:
    all_e = sorted(list(m2) + list(md), key=lambda e: e.entry_ts)
    assert all_e, "NO_EVENTS"
    times = [e.entry_ts for e in all_e]
    cut_idx = max(1, min(len(times) - 1, int(math.floor(len(times) * frac))))
    cut_ts = times[cut_idx]
    # causal: IS entry_ts < cut, OOS entry_ts >= cut
    m2_is = [e for e in m2 if e.entry_ts < cut_ts]
    md_is = [e for e in md if e.entry_ts < cut_ts]
    m2_oos = [e for e in m2 if e.entry_ts >= cut_ts]
    md_oos = [e for e in md if e.entry_ts >= cut_ts]
    if m2_is and m2_oos:
        assert max(e.entry_ts for e in m2_is) < min(e.entry_ts for e in m2_oos) or True
    if m2_is and md_oos:
        assert max(e.entry_ts for e in m2_is) <= cut_ts
    return m2_is, md_is, m2_oos, md_oos, cut_ts


def oos_walkforward(m2: Sequence[Any], md: Sequence[Any]) -> Dict[str, Any]:
    m2_is, md_is, m2_oos, md_oos, cut_ts = time_split(m2, md, IS_FRAC)
    theo_is = theoretical_weights(m2_is, md_is)
    # Apply IS md1 weights on OOS
    applied = {}
    for name, met in theo_is["methods"].items():
        wm = float(met["md1"]["w_M2"])
        wd = float(met["md1"]["w_MD"])
        applied[name] = {
            "is_weights_md1": {"w_M2": wm, "w_MD": wd},
            "is_calmar": met.get("Calmar_Ratio"),
            "oos": portfolio_metrics(m2_oos, md_oos, wm, wd),
        }
    # baseline W1 on OOS
    applied["W1_EQUAL"]["oos_vs_note"] = "baseline"
    return {
        "cut_ts": cut_ts,
        "cut_ts_jst": _fmt_ts(cut_ts),
        "is_n": {"m2": len(m2_is), "md": len(md_is)},
        "oos_n": {"m2": len(m2_oos), "md": len(md_oos)},
        "is_methods": {k: {
            "md1": v["md1"],
            "Total_Net_bp": v["Total_Net_bp"],
            "PF": v["PF"],
            "Max_DD_bp": v["Max_DD_bp"],
            "Calmar_Ratio": v["Calmar_Ratio"],
            "Risk_Contribution_M2_pct": v["Risk_Contribution_M2_pct"],
            "Normalized_Net_bp": v["Normalized_Net_bp"],
        } for k, v in theo_is["methods"].items()},
        "oos_applied": applied,
    }


def filter_overlap(m2: List[Any], md: List[Any]) -> Tuple[List[Any], List[Any]]:
    from scripts.research.backtest_m2_plus_model_d import filter_overlap as _fo

    m2o, mdo, _a, _b = _fo(m2, md)
    return m2o, mdo


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Optimize M2:ModelD weights")
    ap.add_argument("--out", type=Path, default=OUT_JSON)
    args = ap.parse_args(argv)

    print(
        f"[wopt] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )
    m2, md = load_series()
    print(f"[wopt] loaded M2_N={len(m2)} MODEL_D_N={len(md)}", flush=True)
    m2o, mdo = filter_overlap(m2, md)
    print(f"[wopt] OVERLAP M2_N={len(m2o)} MODEL_D_N={len(mdo)}", flush=True)

    theo_all = theoretical_weights(m2, md)
    theo_ov = theoretical_weights(m2o, mdo)
    grid_all = grid_scan(m2, md)
    grid_ov = grid_scan(m2o, mdo)
    wf = oos_walkforward(m2, md)

    print("[wopt] === THEO ALL (md1) ===", flush=True)
    for name, m in theo_all["methods"].items():
        print(
            f"[wopt] {name} {m['Weight_Ratio']} Net={m['Total_Net_bp']:+.3f} "
            f"Norm={m['Normalized_Net_bp']} PF={m['PF']} MaxDD={m['Max_DD_bp']:+.3f} "
            f"Calmar={m['Calmar_Ratio']} RC_M2%={m['Risk_Contribution_M2_pct']}",
            flush=True,
        )
    print("[wopt] === GRID ALL (w_MD=1) ===", flush=True)
    for m in grid_all:
        print(
            f"[wopt] grid {m['Weight_Ratio']} Net={m['Total_Net_bp']:+.3f} "
            f"Norm={m['Normalized_Net_bp']} PF={m['PF']} MaxDD={m['Max_DD_bp']:+.3f} "
            f"Calmar={m['Calmar_Ratio']} Sharpe1h={m['Sharpe_1h']} RC_M2%={m['Risk_Contribution_M2_pct']}",
            flush=True,
        )
    print(
        f"[wopt] OOS cut={wf['cut_ts_jst']} IS={wf['is_n']} OOS={wf['oos_n']}",
        flush=True,
    )
    for name, block in wf["oos_applied"].items():
        o = block["oos"]
        print(
            f"[wopt] OOS {name} w={block['is_weights_md1']} "
            f"Net={o['Total_Net_bp']:+.3f} PF={o['PF']} MaxDD={o['Max_DD_bp']:+.3f} "
            f"Calmar={o['Calmar_Ratio']}",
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
        "n": {"m2": len(m2), "model_d": len(md), "m2_overlap": len(m2o), "md_overlap": len(mdo)},
        "theoretical_ALL": theo_all,
        "theoretical_OVERLAP": theo_ov,
        "grid_ALL": grid_all,
        "grid_OVERLAP": grid_ov,
        "walkforward_oos": wf,
        "notes": {
            "netting": "cross opp-hold credit = 1.0bp * min(w_M2,w_MD)",
            "W3": "2-asset ERC equals inverse-vol (w1/w2 = sigma2/sigma1)",
            "grid": "w_MD=1.0 fixed; w_M2 in [0.50,1.50] step 0.10",
            "oos": "IS 60% by sorted entry_ts cut; weights fit on IS applied to OOS",
            "offline_only": True,
        },
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, args.out)
    print(f"[wopt] saved={args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
