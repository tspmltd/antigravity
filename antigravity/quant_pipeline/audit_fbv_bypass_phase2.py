#!/usr/bin/env python3
"""FBV Bypass Audit PHASE-2 — Liquidity Alive vs Momentum Alive.

For every FAKEBO_VETO_BYPASS sample in TF2B_FBV dryrun audit:
  horizons = 5s / 10s / 20s / 30s after entry
  features = return, micro_dev, imbalance, sma30, taker_volume, refill_persistence

Classify GOOD_BYPASS (final_pnl_bp > 0) vs BAD_BYPASS (else).
Compare mean feature diffs; focus 5s→20s momentum deterioration.

WIRE=NO · research only.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pyarrow.parquet as pq
import pandas as pd

AG = Path(__file__).resolve().parents[2]
OUT = AG / "data" / "mm_research" / "tf2b_fbv_dryrun"
AUDIT = OUT / "audit.jsonl"
OB_ROOT = AG / "data" / "parquet" / "orderbook_micro"
JST = timezone(timedelta(hours=9))
HORIZONS = (5, 10, 20, 30)
FEATS = ("return_bp", "micro_dev", "imbalance", "sma30", "taker_volume", "refill_persistence")


def _parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _load_bypass_trades() -> List[Dict[str, Any]]:
    rows = [json.loads(l) for l in AUDIT.read_text(encoding="utf-8").splitlines() if l.strip()]
    bypasses = [r for r in rows if r.get("event") == "FAKEBO_VETO_BYPASS"]
    fbv_entries = [r for r in rows if r.get("event") == "ENTRY" and (r.get("data") or {}).get("lane") == "TF2B_FBV"]
    fbv_exits = [r for r in rows if r.get("event") == "EXIT" and (r.get("data") or {}).get("lane") == "TF2B_FBV"]

    trades: List[Dict[str, Any]] = []
    for b in bypasses:
        bts = _parse_ts(b["ts"])
        # nearest FBV entry at/after bypass with FBV_BYPASS in reason (or same second)
        cand = [
            e
            for e in fbv_entries
            if abs((_parse_ts(e["ts"]) - bts).total_seconds()) <= 2.0
            and "FBV_BYPASS" in str((e.get("data") or {}).get("reason") or "")
        ]
        if not cand:
            cand = [
                e
                for e in fbv_entries
                if 0 <= (_parse_ts(e["ts"]) - bts).total_seconds() <= 3.0
            ]
        if not cand:
            continue
        e = min(cand, key=lambda x: abs((_parse_ts(x["ts"]) - bts).total_seconds()))
        ets = _parse_ts(e["ts"])
        # first exit after entry
        ex_cand = [x for x in fbv_exits if _parse_ts(x["ts"]) >= ets]
        if not ex_cand:
            continue
        x = min(ex_cand, key=lambda z: _parse_ts(z["ts"]))
        d = e.get("data") or {}
        xd = x.get("data") or {}
        trades.append(
            {
                "bypass_ts": b["ts"],
                "entry_ts": e["ts"],
                "exit_ts": x["ts"],
                "side": str(d.get("side") or (b.get("data") or {}).get("side") or "buy"),
                "entry_price": float(d.get("price") or 0.0),
                "exit_price": float(xd.get("fill_price") or 0.0),
                "final_pnl_bp": float(xd.get("pnl_bp") or 0.0),
                "exit_reason": str(xd.get("reason") or ""),
                "truth": b.get("data") or {},
            }
        )
    return trades


def _ob_files_near(t0: datetime, t1: datetime) -> List[Path]:
    w0 = int((t0 - timedelta(seconds=90)).astimezone(timezone.utc).timestamp() * 1000)
    w1 = int((t1 + timedelta(seconds=90)).astimezone(timezone.utc).timestamp() * 1000)
    out: List[Path] = []
    for day_off in (-1, 0, 1):
        day = (t0 + timedelta(days=day_off)).astimezone(timezone.utc).strftime("%Y-%m-%d")
        d = OB_ROOT / f"date={day}"
        if not d.exists():
            continue
        for f in d.glob("part_*.parquet"):
            m = re.match(r"part_(\d+)\.parquet", f.name)
            if not m:
                continue
            end = int(m.group(1))
            if w0 - 180_000 <= end <= w1 + 180_000:
                out.append(f)
    return sorted(set(out))


def _load_ob_window(t0: datetime, t1: datetime) -> pd.DataFrame:
    w0ms = int((t0 - timedelta(seconds=45)).astimezone(timezone.utc).timestamp() * 1000)
    w1ms = int((t1 + timedelta(seconds=45)).astimezone(timezone.utc).timestamp() * 1000)
    parts = []
    for f in _ob_files_near(t0, t1):
        try:
            df = pq.read_table(f).to_pandas()
        except Exception:
            continue
        if df.empty:
            continue
        ts = df["timestamp"].astype(np.int64)
        m = (ts >= w0ms) & (ts <= w1ms)
        if not m.any():
            continue
        x = df.loc[m].copy()
        x["dt"] = pd.to_datetime(x["timestamp"], unit="ms", utc=True).dt.tz_convert(JST)
        parts.append(x)
    if not parts:
        return pd.DataFrame()
    return pd.concat(parts, ignore_index=True).sort_values("dt").drop_duplicates("timestamp").reset_index(drop=True)


def _nearest(df: pd.DataFrame, ts: datetime) -> Optional[pd.Series]:
    if df.empty:
        return None
    i = (df["dt"] - ts).abs().idxmin()
    # reject if > 2s away
    if abs((df.loc[i, "dt"] - ts).total_seconds()) > 2.5:
        return None
    return df.loc[i]


def _sma30(df: pd.DataFrame, ts: datetime) -> float:
    prev = df[(df["dt"] >= ts - timedelta(seconds=30)) & (df["dt"] <= ts)]
    if prev.empty:
        return 0.0
    net = prev["refill_rate"].astype(float) - prev["cancel_rate"].astype(float)
    return float(net.mean())


def _refill_persistence(df: pd.DataFrame, entry_ts: datetime, horizon_ts: datetime) -> float:
    """Fraction of ticks in [entry, horizon] where refill_rate >= cancel_rate."""
    sub = df[(df["dt"] >= entry_ts) & (df["dt"] <= horizon_ts)]
    if sub.empty:
        return 0.0
    ok = sub["refill_rate"].astype(float) >= sub["cancel_rate"].astype(float)
    return float(ok.mean())


def _horizon_feats(
    df: pd.DataFrame, entry_ts: datetime, entry_px: float, side: str, h: int
) -> Dict[str, Any]:
    ht = entry_ts + timedelta(seconds=h)
    row = _nearest(df, ht)
    if row is None:
        return {k: None for k in FEATS} | {"ts": None, "mid": None}
    mid = float(row["mid_price"])
    if side == "buy":
        ret = (mid - entry_px) / entry_px * 1e4 if entry_px else 0.0
        taker = float(row.get("taker_volume_ask") or 0.0)  # adverse for long
    else:
        ret = (entry_px - mid) / entry_px * 1e4 if entry_px else 0.0
        taker = float(row.get("taker_volume_bid") or 0.0)
    return {
        "ts": str(row["dt"]),
        "mid": mid,
        "return_bp": round(ret, 4),
        "micro_dev": round(float(row.get("micro_dev") or 0.0), 6),
        "imbalance": round(float(row.get("imbalance") or 0.0), 6),
        "sma30": round(_sma30(df, row["dt"].to_pydatetime()), 4),
        "taker_volume": round(taker, 6),
        "refill_persistence": round(_refill_persistence(df, entry_ts, row["dt"].to_pydatetime()), 4),
    }


def _classify(final_pnl_bp: float) -> str:
    return "GOOD_BYPASS" if final_pnl_bp > 0 else "BAD_BYPASS"


def _mean_block(samples: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not samples:
        return {"n": 0}
    out: Dict[str, Any] = {"n": len(samples)}
    for h in HORIZONS:
        block: Dict[str, Any] = {}
        for f in FEATS:
            vals = []
            for s in samples:
                v = (s.get("horizons") or {}).get(str(h), {}).get(f)
                if isinstance(v, (int, float)) and np.isfinite(v):
                    vals.append(float(v))
            block[f] = round(float(np.mean(vals)), 4) if vals else None
            block[f"{f}_n"] = len(vals)
        out[f"h{h}s"] = block
    # dedicated 5→20 deltas per sample then mean
    d_ret = []
    d_imb = []
    d_sma = []
    d_micro = []
    d_taker = []
    d_refill = []
    for s in samples:
        h5 = (s.get("horizons") or {}).get("5") or {}
        h20 = (s.get("horizons") or {}).get("20") or {}
        if h5.get("return_bp") is not None and h20.get("return_bp") is not None:
            d_ret.append(float(h20["return_bp"]) - float(h5["return_bp"]))
        if h5.get("imbalance") is not None and h20.get("imbalance") is not None:
            d_imb.append(float(h20["imbalance"]) - float(h5["imbalance"]))
        if h5.get("sma30") is not None and h20.get("sma30") is not None:
            d_sma.append(float(h20["sma30"]) - float(h5["sma30"]))
        if h5.get("micro_dev") is not None and h20.get("micro_dev") is not None:
            d_micro.append(float(h20["micro_dev"]) - float(h5["micro_dev"]))
        if h5.get("taker_volume") is not None and h20.get("taker_volume") is not None:
            d_taker.append(float(h20["taker_volume"]) - float(h5["taker_volume"]))
        if h5.get("refill_persistence") is not None and h20.get("refill_persistence") is not None:
            d_refill.append(float(h20["refill_persistence"]) - float(h5["refill_persistence"]))

    def _m(xs):
        return round(float(np.mean(xs)), 4) if xs else None

    out["momentum_deterioration_5_to_20s"] = {
        "delta_return_bp": _m(d_ret),
        "delta_imbalance": _m(d_imb),
        "delta_sma30": _m(d_sma),
        "delta_micro_dev": _m(d_micro),
        "delta_taker_volume": _m(d_taker),
        "delta_refill_persistence": _m(d_refill),
        "n": len(d_ret),
    }
    out["final_pnl_bp_mean"] = _m([float(s["final_pnl_bp"]) for s in samples])
    return out


def run() -> Dict[str, Any]:
    trades = _load_bypass_trades()
    samples: List[Dict[str, Any]] = []
    for i, t in enumerate(trades, 1):
        entry_ts = _parse_ts(t["entry_ts"])
        exit_ts = _parse_ts(t["exit_ts"])
        df = _load_ob_window(entry_ts, max(exit_ts, entry_ts + timedelta(seconds=35)))
        horizons = {str(h): _horizon_feats(df, entry_ts, t["entry_price"], t["side"], h) for h in HORIZONS}
        label = _classify(t["final_pnl_bp"])
        # path MFE/MAE quick
        mfe = mae = None
        if not df.empty and t["entry_price"] > 0:
            sub = df[(df["dt"] >= entry_ts) & (df["dt"] <= exit_ts)]
            if not sub.empty:
                mid = sub["mid_price"].astype(float)
                if t["side"] == "buy":
                    mfe = round(float((mid.max() - t["entry_price"]) / t["entry_price"] * 1e4), 3)
                    mae = round(float((mid.min() - t["entry_price"]) / t["entry_price"] * 1e4), 3)
                else:
                    mfe = round(float((t["entry_price"] - mid.min()) / t["entry_price"] * 1e4), 3)
                    mae = round(float((t["entry_price"] - mid.max()) / t["entry_price"] * 1e4), 3)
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
                "mfe_bp": mfe,
                "mae_bp": mae,
                "truth_at_bypass": {
                    "cluster": (t["truth"] or {}).get("cluster"),
                    "metrics": (t["truth"] or {}).get("metrics"),
                },
                "horizons": horizons,
                "ob_ticks": int(len(df)),
            }
        )

    good = [s for s in samples if s["label"] == "GOOD_BYPASS"]
    bad = [s for s in samples if s["label"] == "BAD_BYPASS"]
    g_mean = _mean_block(good)
    b_mean = _mean_block(bad)

    # GOOD - BAD mean diffs at each horizon
    diff: Dict[str, Any] = {}
    for h in HORIZONS:
        hk = f"h{h}s"
        gb = (g_mean.get(hk) or {}) if g_mean.get("n") else {}
        bb = (b_mean.get(hk) or {}) if b_mean.get("n") else {}
        d = {}
        for f in FEATS:
            gv, bv = gb.get(f), bb.get(f)
            if gv is None or bv is None:
                d[f] = None
            else:
                d[f] = round(float(gv) - float(bv), 4)
        diff[hk] = d

    g_md = g_mean.get("momentum_deterioration_5_to_20s") or {}
    b_md = b_mean.get("momentum_deterioration_5_to_20s") or {}
    md_diff = {}
    for k in (
        "delta_return_bp",
        "delta_imbalance",
        "delta_sma30",
        "delta_micro_dev",
        "delta_taker_volume",
        "delta_refill_persistence",
    ):
        gv, bv = g_md.get(k), b_md.get(k)
        md_diff[k] = None if gv is None or bv is None else round(float(gv) - float(bv), 4)

    report = {
        "phase": "FBV_BYPASS_AUDIT_PHASE2",
        "ts_jst": datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST"),
        "n_bypass": len(samples),
        "n_good": len(good),
        "n_bad": len(bad),
        "classification_rule": "GOOD_BYPASS if final_pnl_bp > 0 else BAD_BYPASS",
        "liquidity_vs_momentum_note": (
            "Truth/survivor_core at entry = Liquidity Alive; "
            "return/imbalance/sma30 path 5→20s = Momentum Alive. "
            "Phase-1 showed survivor≠win; Phase-2 separates the two clocks."
        ),
        "samples": samples,
        "GOOD_BYPASS_mean": g_mean,
        "BAD_BYPASS_mean": b_mean,
        "GOOD_minus_BAD_mean": diff,
        "momentum_deterioration_5_to_20s": {
            "GOOD": g_md,
            "BAD": b_md,
            "GOOD_minus_BAD": md_diff,
        },
        "gate": {
            "pnl_eval": "DO_NOT_EVAL_PORTFOLIO_PNL",
            "step1_n": 30,
            "step2_n": 100,
            "step3_n": 300,
            "current_n": len(samples),
        },
    }

    OUT.mkdir(parents=True, exist_ok=True)
    out_json = OUT / "FBV_BYPASS_AUDIT_PHASE2.json"
    out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # compact markdown
    lines = [
        "# FBV Bypass Audit PHASE-2",
        "",
        f"n_bypass=`{len(samples)}` · GOOD=`{len(good)}` · BAD=`{len(bad)}`",
        f"rule: `{report['classification_rule']}`",
        "",
        "## Momentum deterioration 5s→20s (return_bp Δ)",
        "",
        f"- GOOD mean Δreturn: `{g_md.get('delta_return_bp')}`",
        f"- BAD  mean Δreturn: `{b_md.get('delta_return_bp')}`",
        f"- GOOD−BAD: `{md_diff.get('delta_return_bp')}`",
        "",
        "## GOOD−BAD mean by horizon",
        "",
    ]
    for h in HORIZONS:
        d = diff.get(f"h{h}s") or {}
        lines.append(
            f"- **{h}s**: ret=`{d.get('return_bp')}` imb=`{d.get('imbalance')}` "
            f"sma30=`{d.get('sma30')}` micro=`{d.get('micro_dev')}` "
            f"taker=`{d.get('taker_volume')}` refill_p=`{d.get('refill_persistence')}`"
        )
    lines += ["", "## Samples", ""]
    for s in samples:
        h5 = (s.get("horizons") or {}).get("5") or {}
        h20 = (s.get("horizons") or {}).get("20") or {}
        dret = None
        if h5.get("return_bp") is not None and h20.get("return_bp") is not None:
            dret = round(float(h20["return_bp"]) - float(h5["return_bp"]), 3)
        lines.append(
            f"- `{s['id']}` **{s['label']}** pnl=`{s['final_pnl_bp']}` "
            f"MFE=`{s['mfe_bp']}` MAE=`{s['mae_bp']}` "
            f"ret5=`{h5.get('return_bp')}` ret20=`{h20.get('return_bp')}` Δ5→20=`{dret}`"
        )
    lines += [
        "",
        "## Interpretation gate",
        "",
        f"- current n=`{len(samples)}` ≪ 30 → specimen path only, no PnL / no tune",
        "- Liquidity Alive (Truth) and Momentum Alive (5→20s path) are separate clocks",
        "",
    ]
    out_md = OUT / "FBV_BYPASS_AUDIT_PHASE2.md"
    out_md.write_text("\n".join(lines), encoding="utf-8")
    return report


def main() -> int:
    r = run()
    print(
        json.dumps(
            {
                "n_bypass": r["n_bypass"],
                "n_good": r["n_good"],
                "n_bad": r["n_bad"],
                "momentum_deterioration_5_to_20s": r["momentum_deterioration_5_to_20s"],
                "GOOD_minus_BAD_mean": r["GOOD_minus_BAD_mean"],
                "samples": [
                    {
                        "id": s["id"],
                        "label": s["label"],
                        "final_pnl_bp": s["final_pnl_bp"],
                        "horizons": {
                            h: {k: (s["horizons"][h] or {}).get(k) for k in FEATS}
                            for h in map(str, HORIZONS)
                        },
                    }
                    for s in r["samples"]
                ],
                "out": str(OUT / "FBV_BYPASS_AUDIT_PHASE2.json"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
