#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M2 (TF 3-strat cap+netting) + Model D (MM revival) combined portfolio BT.

Offline only. WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False.
Does not touch live services or pinned IH rules.
DuckDB unused; if opened: threads=1 memory_limit=512MB.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from dataclasses import dataclass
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
TF_LEDGER = ROOT / "data" / "mm_research" / "tf_dryrun" / "tf_dryrun_ledger.jsonl"
UNIFIED_LEDGER = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
OUT_JSON = ROOT / "data" / "audit" / "m2_plus_model_d_bt.json"
BUCKET_1H = 3600.0
NETTING_SAVE_BP = 1.0
TRAIN_FRAC_WARMUP = 0.75  # Model D rolling hist warm-start from first 75% (causal past)


@dataclass
class Event:
    """Normalized trade event for portfolio merge (causal by entry_ts)."""

    source: str  # M2 | MODEL_D
    side: str
    entry_ts: float
    exit_ts: float
    pnl_bp: float
    strategy_id: str = ""

    @property
    def sign(self) -> int:
        return 1 if self.side.upper() in ("BUY", "LONG", "B") else -1


def _fmt_ts(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts), JST).isoformat()


def evaluate_m2_portfolio(tf_trades: Optional[List[Any]] = None) -> List[Event]:
    """Apply Model2 (dup-cap + internal netting) and return accepted events.

    Netting credit is attached to the last accepted trade's pnl (same as sim_model2).
    """
    from scripts.research.backtest_3strategies_portfolio import (
        NETTING_SAVE_BP as M2_NET,
        STRAT_OVERHEAT,
        TREND_STRATS,
        _open_trend_same_dir,
        load_trades,
    )

    trades = tf_trades if tf_trades is not None else load_trades(TF_LEDGER)
    ordered = sorted(trades, key=lambda t: (t.entry_ts, t.exit_ts, t.strategy_id))
    open_pos: List[Any] = []
    events: List[Event] = []
    netting_credit = 0.0

    for t in ordered:
        open_pos = [p for p in open_pos if p.exit_ts > t.entry_ts]
        if t.strategy_id in TREND_STRATS:
            if _open_trend_same_dir([(p, 1.0) for p in open_pos], t):
                continue
        if t.strategy_id == STRAT_OVERHEAT:
            for p in open_pos:
                if p.strategy_id in TREND_STRATS and p.sign != t.sign:
                    if min(p.exit_ts, t.exit_ts) > max(p.entry_ts, t.entry_ts):
                        netting_credit += float(M2_NET)
        elif t.strategy_id in TREND_STRATS:
            for p in open_pos:
                if p.strategy_id == STRAT_OVERHEAT and p.sign != t.sign:
                    if min(p.exit_ts, t.exit_ts) > max(p.entry_ts, t.entry_ts):
                        netting_credit += float(M2_NET)
        open_pos.append(t)
        events.append(
            Event(
                source="M2",
                side=t.side,
                entry_ts=float(t.entry_ts),
                exit_ts=float(t.exit_ts),
                pnl_bp=float(t.pnl_bp),
                strategy_id=str(t.strategy_id),
            )
        )
    if netting_credit > 0 and events:
        events[-1].pnl_bp = float(events[-1].pnl_bp) + float(netting_credit)
    return events


def evaluate_model_d_events() -> Tuple[List[Event], Dict[str, Any]]:
    """Build Model D trade events from MS1x2_PROT CF + any forward MODEL_D rows."""
    from scripts.research.backtest_mm_revival_oos import (
        Trade as MmTrade,
        _rolling_refuse_thr,
        load_trades as load_mm,
        simulate_ih_exit,
        simulate_quote_skew,
    )
    from antigravity.quant_pipeline.mm_model_d_policy import (
        MODEL_D_NAME,
        QUANTILE,
        ROLLING_WINDOW,
        model_d_params,
    )

    baseline = load_mm(UNIFIED_LEDGER, strategies=("MS1x2_PROT",))
    forward = load_mm(UNIFIED_LEDGER, strategies=(MODEL_D_NAME,))
    meta: Dict[str, Any] = {
        "params": model_d_params(),
        "baseline_n": len(baseline),
        "forward_model_d_n": len(forward),
        "source": "MS1x2_PROT_CF_as_MODEL_D",
    }

    events: List[Event] = []
    if baseline:
        # Warm-start history from first TRAIN_FRAC (past-only); apply D on remainder+all via rolling
        # Full-series causal walk: hist starts empty, grows; first MIN samples rarely skew.
        hist: List[float] = []
        for t in baseline:
            thr = _rolling_refuse_thr(hist, q=QUANTILE, window=ROLLING_WINDOW)
            pnl_c, filled, _skewed = simulate_quote_skew(t, refuse_thr=thr)
            hist.append(float(t.liveparity.get("toxic_refuse") or 0.0))
            if not filled or pnl_c is None:
                continue
            t2 = MmTrade(
                strategy=MODEL_D_NAME,
                side=t.side,
                entry_ts=t.entry_ts,
                exit_ts=t.exit_ts,
                hold_s=t.hold_s,
                ret_bp=float(pnl_c),
                mfe_bp=t.mfe_bp + (float(pnl_c) - t.ret_bp) * 0.5,
                mae_bp=max(0.0, t.mae_bp - (float(pnl_c) - t.ret_bp) * 0.25),
                entry_tag=t.entry_tag,
                liveparity=t.liveparity,
            )
            pnl, _fired = simulate_ih_exit(t2)
            events.append(
                Event(
                    source="MODEL_D",
                    side=t.side,
                    entry_ts=float(t.entry_ts),
                    exit_ts=float(t.exit_ts),
                    pnl_bp=float(pnl),
                    strategy_id=MODEL_D_NAME,
                )
            )
        meta["source"] = "MS1x2_PROT_CF_ModelD_full_causal"

    # Append any realtime forward MODEL_D fills (dedupe by entry_ts+side)
    seen = {(e.entry_ts, e.side) for e in events}
    for t in forward:
        key = (float(t.entry_ts), t.side)
        if key in seen:
            continue
        events.append(
            Event(
                source="MODEL_D",
                side=t.side,
                entry_ts=float(t.entry_ts),
                exit_ts=float(t.exit_ts),
                pnl_bp=float(t.ret_bp),
                strategy_id=MODEL_D_NAME,
            )
        )
        seen.add(key)
        meta["forward_appended"] = int(meta.get("forward_appended") or 0) + 1

    events.sort(key=lambda e: (e.entry_ts, e.exit_ts, e.source))
    meta["events_n"] = len(events)
    return events, meta


def metrics_from_events(events: Sequence[Event], *, model: str = "") -> Dict[str, Any]:
    pnls = [float(e.pnl_bp) for e in events]
    arr = np.asarray(pnls, dtype=np.float64)
    n = int(arr.size)
    if n == 0:
        return {
            "model": model,
            "Trades_N": 0,
            "Total_Net_bp": 0.0,
            "Mean_bp": 0.0,
            "WinRate_pct": 0.0,
            "Profit_Factor": None,
            "Max_DD_bp": 0.0,
            "Calmar_Ratio": None,
            "Sharpe_Trade": None,
        }
    total = float(arr.sum())
    wins = int((arr > 0).sum())
    gp = float(arr[arr > 0].sum())
    gl = float((-arr[arr < 0]).sum())
    if gl > 0:
        pf = gp / gl
    elif gp > 0:
        pf = float("inf")
    else:
        pf = None
    eq = np.cumsum(arr)
    peak = np.maximum.accumulate(eq)
    dd = float((eq - peak).min())
    calmar = (total / abs(dd)) if abs(dd) > 1e-12 else None
    std = float(arr.std(ddof=1)) if n > 1 else 0.0
    sharpe = (float(arr.mean()) / std) if std > 1e-12 else None
    return {
        "model": model,
        "Trades_N": n,
        "Total_Net_bp": round(total, 6),
        "Mean_bp": round(float(arr.mean()), 6),
        "WinRate_pct": round(100.0 * wins / n, 4),
        "Profit_Factor": (None if pf is None or math.isinf(pf) else round(pf, 6)),
        "Max_DD_bp": round(dd, 6),
        "Calmar_Ratio": (None if calmar is None else round(calmar, 6)),
        "Sharpe_Trade": (None if sharpe is None else round(sharpe, 6)),
    }


def filter_overlap(
    m2: List[Event], md: List[Event]
) -> Tuple[List[Event], List[Event], Optional[float], Optional[float]]:
    if not m2 or not md:
        return [], [], None, None
    start = max(min(e.entry_ts for e in m2), min(e.entry_ts for e in md))
    end = min(max(e.exit_ts for e in m2), max(e.exit_ts for e in md))
    if end < start:
        return [], [], start, end
    m2o = [e for e in m2 if e.entry_ts >= start and e.entry_ts <= end]
    mdo = [e for e in md if e.entry_ts >= start and e.entry_ts <= end]
    return m2o, mdo, start, end


def bucket_pnl(events: Sequence[Event], bucket_s: float = BUCKET_1H) -> Dict[int, float]:
    out: Dict[int, float] = {}
    for e in events:
        b = int(math.floor(e.entry_ts / bucket_s))
        out[b] = out.get(b, 0.0) + float(e.pnl_bp)
    return out


def corr_m2_md(m2: List[Event], md: List[Event], bucket_s: float = BUCKET_1H) -> Dict[str, Any]:
    a = bucket_pnl(m2, bucket_s)
    b = bucket_pnl(md, bucket_s)
    keys = sorted(set(a) | set(b))
    if len(keys) < 3:
        return {"pearson": float("nan"), "spearman": float("nan"), "n_buckets": len(keys)}
    x = np.asarray([a.get(k, 0.0) for k in keys], dtype=np.float64)
    y = np.asarray([b.get(k, 0.0) for k in keys], dtype=np.float64)
    if np.allclose(x, x[0]) or np.allclose(y, y[0]):
        pearson = float("nan")
    else:
        pearson = float(np.corrcoef(x, y)[0, 1])
    rx = x.argsort().argsort().astype(float)
    ry = y.argsort().argsort().astype(float)
    rx -= rx.mean()
    ry -= ry.mean()
    den = math.sqrt(float((rx**2).sum() * (ry**2).sum()))
    spearman = float((rx * ry).sum() / den) if den > 0 else float("nan")
    return {
        "pearson": pearson,
        "spearman": spearman,
        "n_buckets": len(keys),
    }


def overlap_hold_stats(m2: List[Event], md: List[Event]) -> Dict[str, Any]:
    same = 0
    opp = 0
    for a in m2:
        for b in md:
            if a.exit_ts <= b.entry_ts or b.exit_ts <= a.entry_ts:
                continue
            if a.sign == b.sign:
                same += 1
            else:
                opp += 1
    return {
        "same_dir_overlap_n": same,
        "opp_dir_overlap_n": opp,
        "m2_n": len(m2),
        "model_d_n": len(md),
    }


def apply_cross_netting(m2: List[Event], md: List[Event]) -> Tuple[List[Event], int]:
    """P4: M2+ModelD merge with +1bp credit per opposite simultaneous hold join (causal)."""
    merged = sorted(
        list(m2) + list(md), key=lambda e: (e.entry_ts, e.exit_ts, e.source)
    )
    open_pos: List[Event] = []
    out: List[Event] = []
    netted = 0
    credit = 0.0
    for e in merged:
        open_pos = [p for p in open_pos if p.exit_ts > e.entry_ts]
        for p in open_pos:
            if p.source == e.source:
                continue
            if p.sign != e.sign:
                if min(p.exit_ts, e.exit_ts) > max(p.entry_ts, e.entry_ts):
                    netted += 1
                    credit += NETTING_SAVE_BP
        open_pos.append(e)
        out.append(
            Event(
                source=e.source,
                side=e.side,
                entry_ts=e.entry_ts,
                exit_ts=e.exit_ts,
                pnl_bp=e.pnl_bp,
                strategy_id=e.strategy_id,
            )
        )
    if credit > 0 and out:
        out[-1].pnl_bp = float(out[-1].pnl_bp) + float(credit)
    return out, netted


def run_patterns(m2: List[Event], md: List[Event], label: str) -> Dict[str, Any]:
    p1 = metrics_from_events(m2, model="P1_M2_ONLY")
    p2 = metrics_from_events(md, model="P2_MODEL_D_ONLY")
    simple = sorted(list(m2) + list(md), key=lambda e: (e.entry_ts, e.exit_ts, e.source))
    p3 = metrics_from_events(simple, model="P3_M2_PLUS_D_SIMPLE")
    netted_events, netted_n = apply_cross_netting(m2, md)
    p4 = metrics_from_events(netted_events, model="P4_M2_PLUS_D_CROSS_NETTING")
    p4["Netted_N"] = netted_n
    corr = corr_m2_md(m2, md)
    hold = overlap_hold_stats(m2, md)
    return {
        "label": label,
        "n_m2": len(m2),
        "n_model_d": len(md),
        "entry_ts_min": min((e.entry_ts for e in (m2 + md)), default=None),
        "entry_ts_max": max((e.entry_ts for e in (m2 + md)), default=None),
        "exit_ts_max": max((e.exit_ts for e in (m2 + md)), default=None),
        "corr_1h": corr,
        "overlap_hold": hold,
        "patterns": {"P1": p1, "P2": p2, "P3": p3, "P4": p4},
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="M2 + Model D portfolio BT")
    ap.add_argument("--out", type=Path, default=OUT_JSON)
    args = ap.parse_args(argv)

    print(
        f"[m2d] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )
    m2 = evaluate_m2_portfolio()
    md, md_meta = evaluate_model_d_events()
    print(
        f"[m2d] M2_N={len(m2)} entry=[{_fmt_ts(min((e.entry_ts for e in m2), default=None))} .. "
        f"{_fmt_ts(max((e.entry_ts for e in m2), default=None))}]",
        flush=True,
    )
    print(
        f"[m2d] MODEL_D_N={len(md)} meta={ {k: md_meta[k] for k in ('baseline_n','forward_model_d_n','events_n','source') if k in md_meta} }",
        flush=True,
    )

    all_block = run_patterns(m2, md, "ALL")
    m2o, mdo, o_start, o_end = filter_overlap(m2, md)
    ov_block = run_patterns(m2o, mdo, "OVERLAP")

    def _print(tag: str, block: Dict[str, Any]) -> None:
        print(
            f"[m2d] === {tag} m2={block['n_m2']} md={block['n_model_d']} "
            f"corr_p={block['corr_1h'].get('pearson')} "
            f"corr_s={block['corr_1h'].get('spearman')} "
            f"hold={block['overlap_hold']} ===",
            flush=True,
        )
        for k, m in block["patterns"].items():
            print(
                f"[m2d] {k} N={m['Trades_N']} Net={m['Total_Net_bp']:+.4f} "
                f"WR={m['WinRate_pct']:.2f}% PF={m['Profit_Factor']} "
                f"MaxDD={m['Max_DD_bp']:+.4f} Calmar={m['Calmar_Ratio']}",
                flush=True,
            )

    _print("ALL", all_block)
    _print("OVERLAP", ov_block)

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "sources": {
            "tf_ledger": str(TF_LEDGER),
            "unified_ledger": str(UNIFIED_LEDGER),
            "model_d_meta": md_meta,
        },
        "periods": {
            "m2": {
                "Trades_N": len(m2),
                "entry_ts_min_jst": _fmt_ts(min((e.entry_ts for e in m2), default=None)),
                "entry_ts_max_jst": _fmt_ts(max((e.entry_ts for e in m2), default=None)),
                "exit_ts_max_jst": _fmt_ts(max((e.exit_ts for e in m2), default=None)),
            },
            "model_d": {
                "Trades_N": len(md),
                "entry_ts_min_jst": _fmt_ts(min((e.entry_ts for e in md), default=None)),
                "entry_ts_max_jst": _fmt_ts(max((e.entry_ts for e in md), default=None)),
                "exit_ts_max_jst": _fmt_ts(max((e.exit_ts for e in md), default=None)),
            },
            "overlap": {
                "window_start_jst": _fmt_ts(o_start),
                "window_end_jst": _fmt_ts(o_end),
                "m2_n": len(m2o),
                "model_d_n": len(mdo),
            },
        },
        "all_period": {
            **all_block,
            "entry_ts_min_jst": _fmt_ts(all_block["entry_ts_min"]),
            "entry_ts_max_jst": _fmt_ts(all_block["entry_ts_max"]),
            "exit_ts_max_jst": _fmt_ts(all_block["exit_ts_max"]),
        },
        "overlap_period": {
            **ov_block,
            "window_start_jst": _fmt_ts(o_start),
            "window_end_jst": _fmt_ts(o_end),
            "entry_ts_min_jst": _fmt_ts(ov_block["entry_ts_min"]),
            "entry_ts_max_jst": _fmt_ts(ov_block["entry_ts_max"]),
            "exit_ts_max_jst": _fmt_ts(ov_block["exit_ts_max"]),
        },
        "notes": {
            "causal": "events sorted by entry_ts; Model D rolling thr uses past-only history",
            "p4_netting_bp": NETTING_SAVE_BP,
            "offline_only": True,
        },
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, args.out)
    print(f"[m2d] saved={args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
