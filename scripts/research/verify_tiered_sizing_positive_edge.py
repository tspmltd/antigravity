#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""HYP_TF_TIERED_SIZING_OOS v2 — positive-edge baseline, anti size-shrink trick.

Control 1.0x vs Treatment Probe0.5/Std1.0/Strong1.5 (mean-normalized ~1.0).
Features: spread_bp, wobi_l1, taker_delta, wobi_velocity_1s, log_depth_ratio_l1
(no fwd_/y_/label_/realized_/ae_/mfe_/mae_).
WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False.
DuckDB threads=1 memory_limit=1GB.
"""
from __future__ import annotations

import hashlib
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
HYP_ID = "HYP_TF_TIERED_SIZING_OOS"
LEDGER = ROOT / "data" / "audit" / "experiment_ledger.jsonl"
OUT_JSON = ROOT / "data" / "audit" / "tiered_sizing_oos_v2.json"
UNIFIED_LEDGER = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
TF_LEDGER = ROOT / "data" / "mm_research" / "tf_dryrun" / "tf_dryrun_ledger.jsonl"
FEATURE_LAKE = ROOT / "data" / "feature_lake"
CRASH_DS = ROOT / "data" / "ml_spine" / "crash_discovery_dataset.parquet"

LEAK_FORBIDDEN = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")
FEATURES = (
    "spread_bp",
    "wobi_l1",
    "taker_delta",
    "wobi_velocity_1s",
    "log_depth_ratio_l1",
)

# Positive-edge baselines
TF_POS_EDGE = ("TF_OVERHEAT_STALL_900", "TF_BREAKOUT_FLOW_EV_900")
UNIFIED_ELITE = (
    "MS1x2_PROT",
    "MS1x2_PROT_MLB",
    "MS1_D1xS08_PROT",
    "MS1_D1xS10_PROT",
    "MS1_D2xS08_PROT",
    "MS1_D2xS10_PROT",
    "MS1_D3xS10_PROT",
)

SIZE_PROBE = 0.5
SIZE_STD = 1.0
SIZE_STRONG = 1.5
FORCE_CROSS_BP = 1.5
TRAIN_FRAC = 0.75
ASOF_TOL_MS = 3000
MIN_OOS_N = 30


def _assert_no_leak(cols: Sequence[str]) -> None:
    bad = [c for c in cols if any(str(c).lower().startswith(p) for p in LEAK_FORBIDDEN)]
    assert not bad, f"LEAKAGE_DETECTED: {bad}"


def _parse_entry_ms(row: Dict[str, Any]) -> Optional[int]:
    for k in ("entry_time", "entry_ts", "ts_unix"):
        v = row.get(k)
        if v is None:
            continue
        try:
            if isinstance(v, (int, float)):
                fv = float(v)
                if fv > 1e12:
                    return int(fv)
                if fv > 1e9:
                    return int(fv * 1000.0)
                return int(fv * 1000.0)
            dt = datetime.fromisoformat(str(v))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=JST)
            return int(dt.timestamp() * 1000.0)
        except Exception:
            continue
    return None


def load_positive_edge_trades() -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if TF_LEDGER.exists():
        with TF_LEDGER.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                sid = str(o.get("strategy_id") or "")
                if sid not in TF_POS_EDGE:
                    continue
                if o.get("pnl_bp") is None:
                    continue
                ems = _parse_entry_ms(o)
                if ems is None:
                    continue
                rows.append(
                    {
                        "source": "TF",
                        "strategy_id": sid,
                        "side": str(o.get("side") or "BUY").upper(),
                        "entry_ms": int(ems),
                        "pnl_bp": float(o["pnl_bp"]),
                    }
                )
    if UNIFIED_LEDGER.exists():
        with UNIFIED_LEDGER.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                sid = str(o.get("strategy") or "")
                if sid not in UNIFIED_ELITE:
                    continue
                if o.get("ret_bp") is None:
                    continue
                ems = _parse_entry_ms(o)
                if ems is None:
                    continue
                rows.append(
                    {
                        "source": "UNIFIED",
                        "strategy_id": sid,
                        "side": str(o.get("side") or "BUY").upper(),
                        "entry_ms": int(ems),
                        "pnl_bp": float(o["ret_bp"]),
                    }
                )
    rows.sort(key=lambda r: r["entry_ms"])
    return rows


def asof_features(trades: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Join 5 causal features at entry_ms via feature_lake (preferred) or crash DS."""
    if not trades:
        return []
    try:
        import duckdb
        import pandas as pd
    except Exception as exc:
        print(f"[tiered_v2] IMPORT_FAIL {exc}", flush=True)
        return []

    tmin = min(t["entry_ms"] for t in trades) - 10_000
    tmax = max(t["entry_ms"] for t in trades) + 1_000
    days = set()
    for t in trades:
        dt = datetime.fromtimestamp(t["entry_ms"] / 1000.0, tz=JST)
        days.add(dt.strftime("%Y-%m-%d"))
        days.add((dt - timedelta(days=1)).strftime("%Y-%m-%d"))

    globs = []
    for d in sorted(days):
        p = FEATURE_LAKE / f"date={d}"
        if p.exists():
            globs.append(str(p / "hour=*.parquet"))

    con = duckdb.connect()
    con.execute("SET threads TO 1")
    con.execute("SET memory_limit = '1GB'")

    book = None
    if globs:
        union = ", ".join(f"'{g}'" for g in globs)
        q = f"""
        WITH raw AS (
          SELECT
            CAST(timestamp AS BIGINT) AS ts,
            CAST(spread_bp AS DOUBLE) AS spread_bp,
            CAST(bb_sz AS DOUBLE) AS bb_sz,
            CAST(ba_sz AS DOUBLE) AS ba_sz,
            CAST(l1_ratio AS DOUBLE) AS l1_ratio,
            CAST(micro_dev_delta_rate AS DOUBLE) AS micro_dev_delta_rate,
            CAST(bb AS DOUBLE) AS bb,
            CAST(ba AS DOUBLE) AS ba
          FROM read_parquet([{union}], union_by_name=true)
          WHERE CAST(timestamp AS BIGINT) >= {tmin} AND CAST(timestamp AS BIGINT) <= {tmax}
        ),
        feat AS (
          SELECT
            ts,
            spread_bp,
            COALESCE((bb_sz-ba_sz)/NULLIF(bb_sz+ba_sz,0),(2.0*l1_ratio)-1.0,0.0) AS wobi_l1,
            COALESCE(micro_dev_delta_rate, 0.0) AS taker_delta,
            ln((COALESCE(bb_sz,0)+1e-6)/(COALESCE(ba_sz,0)+1e-6)) AS log_depth_ratio_l1,
            lag(COALESCE((bb_sz-ba_sz)/NULLIF(bb_sz+ba_sz,0),(2.0*l1_ratio)-1.0,0.0),1)
              OVER (ORDER BY ts) AS wobi_lag
          FROM raw
        )
        SELECT
          ts, spread_bp, wobi_l1, taker_delta, log_depth_ratio_l1,
          CASE WHEN wobi_lag IS NOT NULL THEN wobi_l1 - wobi_lag ELSE 0.0 END AS wobi_velocity_1s
        FROM feat ORDER BY ts
        """
        try:
            book = con.execute(q).df()
        except Exception as exc:
            print(f"[tiered_v2] lake_fail {type(exc).__name__}:{exc}", flush=True)
            book = None

    if book is None or book.empty:
        # fallback crash dataset (same 5 causal cols)
        if not CRASH_DS.exists():
            con.close()
            print("[tiered_v2] no feature source", flush=True)
            return []
        q2 = f"""
        SELECT
          CAST(timestamp AS BIGINT) AS ts,
          CAST(spread_bp AS DOUBLE) AS spread_bp,
          CAST(wobi_l1 AS DOUBLE) AS wobi_l1,
          CAST(taker_delta AS DOUBLE) AS taker_delta,
          CAST(wobi_velocity_1s AS DOUBLE) AS wobi_velocity_1s,
          CAST(log_depth_ratio_l1 AS DOUBLE) AS log_depth_ratio_l1
        FROM read_parquet('{CRASH_DS}')
        WHERE CAST(timestamp AS BIGINT) >= {tmin} AND CAST(timestamp AS BIGINT) <= {tmax}
        ORDER BY ts
        """
        try:
            book = con.execute(q2).df()
            print(f"[tiered_v2] fallback crash_ds rows={len(book)}", flush=True)
        except Exception as exc:
            print(f"[tiered_v2] crash_fail {exc}", flush=True)
            con.close()
            return []
    con.close()

    _assert_no_leak(list(book.columns))
    tdf = pd.DataFrame(trades).sort_values("entry_ms")
    book = book.sort_values("ts")
    merged = pd.merge_asof(
        tdf,
        book,
        left_on="entry_ms",
        right_on="ts",
        direction="backward",
        tolerance=ASOF_TOL_MS,
    )
    out: List[Dict[str, Any]] = []
    for _, r in merged.iterrows():
        if pd.isna(r.get("ts")):
            continue
        row = {
            "source": r["source"],
            "strategy_id": r["strategy_id"],
            "side": r["side"],
            "entry_ms": int(r["entry_ms"]),
            "pnl_bp": float(r["pnl_bp"]),
            "spread_bp": float(r.get("spread_bp") or 0.0),
            "wobi_l1": float(r.get("wobi_l1") or 0.0),
            "taker_delta": float(r.get("taker_delta") or 0.0),
            "wobi_velocity_1s": float(r.get("wobi_velocity_1s") or 0.0),
            "log_depth_ratio_l1": float(r.get("log_depth_ratio_l1") or 0.0),
        }
        _assert_no_leak(list(row.keys()))
        out.append(row)
    print(f"[tiered_v2] asof trades={len(trades)} hit={len(out)}", flush=True)
    return out


def side_sign(side: str) -> float:
    return 1.0 if str(side).upper() in ("BUY", "LONG", "B") else -1.0


def conviction_score(row: Dict[str, Any]) -> float:
    """Higher = stronger aligned conviction (causal features only)."""
    sgn = side_sign(row["side"])
    # tighter spread → higher score; aligned flow/book → higher
    sp = float(row["spread_bp"])
    spread_term = 1.0 / (1.0 + max(0.0, sp))
    wobi = sgn * float(row["wobi_l1"])
    ofi = sgn * float(row["taker_delta"])
    wvel = sgn * float(row["wobi_velocity_1s"])
    depth = sgn * float(row["log_depth_ratio_l1"])
    score = (
        0.25 * spread_term
        + 0.25 * math.tanh(wobi * 3.0)
        + 0.20 * math.tanh(ofi * 3.0)
        + 0.15 * math.tanh(wvel * 20.0)
        + 0.15 * math.tanh(depth * 2.0)
    )
    return float(score)


def fit_thresholds(train: List[Dict[str, Any]]) -> Tuple[float, float]:
    scores = sorted(conviction_score(r) for r in train)
    if len(scores) < 3:
        return 0.0, 0.0
    q33 = scores[max(0, int(math.floor(0.33 * len(scores))))]
    q66 = scores[min(len(scores) - 1, int(math.floor(0.66 * len(scores))))]
    return float(q33), float(q66)


def assign_raw_size(score: float, q33: float, q66: float) -> float:
    if score < q33:
        return SIZE_PROBE
    if score < q66:
        return SIZE_STD
    return SIZE_STRONG


def roundtrip_cost_bp(spread_bp: float, size: float) -> float:
    """Full round-trip friction deducted from sized PnL."""
    half = max(0.0, float(spread_bp)) * 0.5
    # entry + exit each pay half-spread + force-cross slip, scaled by size
    return (half + FORCE_CROSS_BP) * 2.0 * abs(float(size))


def apply_sizes(
    rows: List[Dict[str, Any]], q33: float, q66: float, *, normalize: bool
) -> List[Dict[str, Any]]:
    scored = []
    for r in rows:
        sc = conviction_score(r)
        raw = assign_raw_size(sc, q33, q66)
        scored.append({**r, "score": sc, "size_raw": raw})
    if normalize and scored:
        mean_raw = sum(x["size_raw"] for x in scored) / len(scored)
        scale = 1.0 / mean_raw if mean_raw > 1e-9 else 1.0
    else:
        scale = 1.0
    out = []
    for x in scored:
        size = float(x["size_raw"] * scale) if normalize else 1.0
        cost = roundtrip_cost_bp(x["spread_bp"], size)
        net = float(x["pnl_bp"]) * size - cost
        out.append({**x, "size": size, "cost_bp": cost, "net_bp": net})
    return out


def metrics(nets: Sequence[float], sizes: Sequence[float]) -> Dict[str, Any]:
    arr = np.asarray(list(nets), dtype=np.float64)
    sz = np.asarray(list(sizes), dtype=np.float64)
    n = int(arr.size)
    if n == 0:
        return {
            "OOS_N": 0,
            "Avg_Size": 0.0,
            "Net_bp": 0.0,
            "EV_per_unit_size": 0.0,
            "PF": 0.0,
            "MaxDD_bp": 0.0,
        }
    gp = float(arr[arr > 0].sum())
    gl = float(-arr[arr < 0].sum())
    if gl > 0:
        pf = gp / gl
    elif gp > 0:
        pf = float("inf")
    else:
        pf = 0.0
    eq = np.cumsum(arr)
    peak = np.maximum.accumulate(eq)
    dd = float((eq - peak).min())
    avg_sz = float(sz.mean())
    net = float(arr.sum())
    return {
        "OOS_N": n,
        "Avg_Size": round(avg_sz, 6),
        "Net_bp": round(net, 6),
        "EV_per_unit_size": round(net / avg_sz if avg_sz > 1e-9 else 0.0, 6),
        "PF": (None if math.isinf(pf) else round(pf, 6)),
        "MaxDD_bp": round(dd, 6),
    }


def p_value_paired(ctrl_nets: Sequence[float], treat_nets: Sequence[float]) -> float:
    d = np.asarray(treat_nets, dtype=np.float64) - np.asarray(ctrl_nets, dtype=np.float64)
    if d.size < 3:
        return float("nan")
    try:
        from scipy import stats

        # one-sided: treatment > control
        stat = stats.wilcoxon(d, alternative="greater", zero_method="wilcox")
        return float(stat.pvalue)
    except Exception:
        # fallback t-test
        try:
            from scipy import stats

            return float(stats.ttest_1samp(d, 0.0, alternative="greater").pvalue)
        except Exception:
            return float("nan")


def gate(
    ctrl: Dict[str, Any], treat: Dict[str, Any]
) -> str:
    ok_n = int(treat["OOS_N"]) >= MIN_OOS_N
    ok_net = float(treat["Net_bp"]) > float(ctrl["Net_bp"]) and float(treat["Net_bp"]) > 0.0
    c_pf = float(ctrl["PF"] or 0.0)
    t_pf = float(treat["PF"] or 0.0) if treat["PF"] is not None else 0.0
    ok_pf = t_pf > c_pf
    ok_ev = float(treat["EV_per_unit_size"]) > float(ctrl["EV_per_unit_size"])
    if ok_n and ok_net and ok_pf and ok_ev:
        return "PASS"
    return "FAIL_SHADOW_ONLY"


def append_ledger(payload: Dict[str, Any]) -> None:
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a", encoding="utf-8") as fp:
        fp.write(json.dumps(payload, ensure_ascii=False) + "\n")


def main() -> int:
    print(
        f"[tiered_v2] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} "
        f"AUTO_APPLY_LIVE={AUTO_APPLY_LIVE} hyp={HYP_ID}",
        flush=True,
    )
    # extract hyp definition from ledger (features)
    hyp_feats = list(FEATURES)
    if LEDGER.exists():
        with LEDGER.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                if o.get("hypothesis_id") == HYP_ID and o.get("features"):
                    hyp_feats = list(o["features"])
    print(f"[tiered_v2] features={hyp_feats}", flush=True)
    _assert_no_leak(hyp_feats)

    trades = load_positive_edge_trades()
    print(
        f"[tiered_v2] pos_edge_trades={len(trades)} "
        f"TF={TF_POS_EDGE} UNIFIED_elite_n={len(UNIFIED_ELITE)}",
        flush=True,
    )
    joined = asof_features(trades)
    if len(joined) < 8:
        print(f"[tiered_v2] insufficient joined={len(joined)}", flush=True)
        return 1

    joined.sort(key=lambda r: r["entry_ms"])
    cut = max(1, int(math.floor(len(joined) * TRAIN_FRAC)))
    if cut >= len(joined):
        cut = len(joined) - 1
    train, test = joined[:cut], joined[cut:]
    print(f"[tiered_v2] train={len(train)} test={len(test)}", flush=True)

    q33, q66 = fit_thresholds(train)
    print(f"[tiered_v2] score_q33={q33:.6f} q66={q66:.6f}", flush=True)

    ctrl_rows = apply_sizes(test, q33, q66, normalize=False)  # size forced 1.0
    # force control size=1.0 explicitly
    for r in ctrl_rows:
        r["size"] = 1.0
        r["cost_bp"] = roundtrip_cost_bp(r["spread_bp"], 1.0)
        r["net_bp"] = float(r["pnl_bp"]) * 1.0 - r["cost_bp"]

    treat_rows = apply_sizes(test, q33, q66, normalize=True)
    avg_treat = sum(r["size"] for r in treat_rows) / max(1, len(treat_rows))
    print(f"[tiered_v2] treatment_avg_size={avg_treat:.6f} (target~1.0)", flush=True)

    ctrl_m = metrics([r["net_bp"] for r in ctrl_rows], [r["size"] for r in ctrl_rows])
    treat_m = metrics([r["net_bp"] for r in treat_rows], [r["size"] for r in treat_rows])
    pval = p_value_paired(
        [r["net_bp"] for r in ctrl_rows], [r["net_bp"] for r in treat_rows]
    )
    verdict = gate(ctrl_m, treat_m)

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "hypothesis_id": HYP_ID,
        "version": "v2_positive_edge",
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "features": hyp_feats,
        "baselines": {
            "TF": list(TF_POS_EDGE),
            "UNIFIED_ELITE": list(UNIFIED_ELITE),
        },
        "train_n": len(train),
        "test_n": len(test),
        "thresholds": {"q33": q33, "q66": q66},
        "sizes": {"probe": SIZE_PROBE, "standard": SIZE_STD, "strong": SIZE_STRONG},
        "normalize_mean_size": True,
        "friction": {"half_spread_rt": True, "force_cross_bp": FORCE_CROSS_BP},
        "Control": ctrl_m,
        "Treatment": treat_m,
        "p_value": pval,
        "verdict": verdict,
        "gates": {
            "OOS_N>=30": treat_m["OOS_N"] >= MIN_OOS_N,
            "Treatment_Net>Control_Net_and>0": (
                treat_m["Net_bp"] > ctrl_m["Net_bp"] and treat_m["Net_bp"] > 0
            ),
            "Treatment_PF>Control_PF": (treat_m["PF"] or 0) > (ctrl_m["PF"] or 0),
            "EV_per_unit_size_Treatment>Control": (
                treat_m["EV_per_unit_size"] > ctrl_m["EV_per_unit_size"]
            ),
        },
        "leak_guard": "no fwd_/y_/label_/realized_/ae_/mfe_/mae_",
    }

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    blob = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    tmp = OUT_JSON.with_suffix(".tmp")
    tmp.write_text(blob, encoding="utf-8")
    os.replace(tmp, OUT_JSON)
    sha = hashlib.sha256(blob.encode("utf-8")).hexdigest()

    ledger_row = {
        "ts_jst": report["ts_jst"],
        "hypothesis_id": HYP_ID,
        "family": "TF_TIERED_SIZING",
        "version": "v2_positive_edge",
        "verdict": verdict,
        "oos_n": treat_m["OOS_N"],
        "n_oos": treat_m["OOS_N"],
        "features": hyp_feats,
        "Control": ctrl_m,
        "Treatment": treat_m,
        "p_value": pval,
        "Net_bp": treat_m["Net_bp"],
        "stdout_sha256": sha,
        "WIRE": WIRE,
        "ENFORCE": ENFORCE,
        "LIVE": LIVE,
        "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        "note": (
            "Positive-edge baselines only; Treatment sizes Probe/Std/Strong "
            "mean-normalized~1.0; RT half-spread+1.5bp cost; SHADOW only"
        ),
    }
    append_ledger(ledger_row)

    print(
        f"[tiered_v2] Control N={ctrl_m['OOS_N']} AvgSize={ctrl_m['Avg_Size']:.4f} "
        f"Net={ctrl_m['Net_bp']:+.4f} EV/sz={ctrl_m['EV_per_unit_size']:+.4f} "
        f"PF={ctrl_m['PF']} MaxDD={ctrl_m['MaxDD_bp']:+.4f}",
        flush=True,
    )
    print(
        f"[tiered_v2] Treatment N={treat_m['OOS_N']} AvgSize={treat_m['Avg_Size']:.4f} "
        f"Net={treat_m['Net_bp']:+.4f} EV/sz={treat_m['EV_per_unit_size']:+.4f} "
        f"PF={treat_m['PF']} MaxDD={treat_m['MaxDD_bp']:+.4f}",
        flush=True,
    )
    print(
        f"[tiered_v2] p={pval if pval==pval else 'nan'} verdict={verdict} "
        f"gates={report['gates']} out={OUT_JSON} sha8={sha[:8]}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
