#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Model D v2 OOS BT — whale_imb_60s top5 composites on MS1x2_PROT.

Variants: v1 baseline vs v2-A / v2-B / v2-C.
Causal as-of join: board_ts < entry_ts only.
WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False. Offline only.
DuckDB (if used): threads=1 memory_limit=512MB.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
from bisect import bisect_left
from dataclasses import dataclass, field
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
UNIFIED_LEDGER = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
TOP5_JSON = ROOT / "data" / "audit" / "mm_agent_features_top5.json"
OUT_JSON = ROOT / "data" / "audit" / "model_d_v2_oos_report.json"
EXP_LEDGER = ROOT / "data" / "audit" / "experiment_ledger.jsonl"
TAPE_ROOT = ROOT / "data" / "mm_research" / "liveparity_tape"

FOCUS = "MS1x2_PROT"
TRAIN_FRAC = 0.75
OOS_MIN_N = 50
PF_MIN_V2 = 1.55
SKEW_BP_V1 = 1.5
SKEW_BP_MAX = 2.0
SKEW_INWARD_BP = 0.5
SKEW_FILL_RATE = 0.65
CROSS_FRICTION_BP = 1.0
ZERO_MFE_BP = 0.5
LEAK_PREFIXES = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")
PRIM_KEYS = ("whale_imb_60s", "rvol_60s", "vwap_dev_1m", "depth_imb5", "rsi")
_GATE_RE = re.compile(
    r"(whale_imb_60s|rvol_60s|vwap_dev_1m|depth_imb5|rsi)\s*(gt|lt|abs_gt)\s*(-?[0-9.]+)",
    re.I,
)


@dataclass
class GateDef:
    prim: str
    op: str
    thr: float


@dataclass
class Top5Spec:
    feature_id: str
    gates: List[GateDef]
    direction: str = "signed"


@dataclass
class FeatRow:
    ts: float
    whale_imb_60s: float
    rvol_60s: float
    vwap_dev_1m: float
    depth_imb5: float
    rsi: float
    scores: Dict[str, float] = field(default_factory=dict)


@dataclass
class EnrichedTrade:
    trade: Any
    board_ts: Optional[float]
    feats: Optional[FeatRow]
    side_sign: int
    whale_align: float  # sum score * side_sign (>0 with-wind)
    top5_fire_n: int
    joined: bool


def assert_no_leak_feature_names(names: Sequence[str]) -> None:
    bad = [
        n
        for n in names
        if any(str(n).lower().startswith(p) or f"_{p}" in str(n).lower() for p in LEAK_PREFIXES)
    ]
    assert not bad, f"LEAK_FEATURES:{bad}"


def load_top5_specs(path: Path = TOP5_JSON) -> List[Top5Spec]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    out: List[Top5Spec] = []
    for row in doc.get("top5") or []:
        fid = str(row.get("feature_id") or "")
        formula = str(row.get("formula") or "")
        assert_no_leak_feature_names([fid] + list(row.get("prims") or []))
        gates: List[GateDef] = []
        for m in _GATE_RE.finditer(formula.replace(" ", "")):
            gates.append(GateDef(prim=m.group(1), op=m.group(2).lower(), thr=float(m.group(3))))
        if not gates:
            continue
        direction = "signed"
        if "direction=signed" in formula:
            direction = "signed"
        elif "direction=long" in formula:
            direction = "long"
        elif "direction=short" in formula:
            direction = "short"
        out.append(Top5Spec(feature_id=fid, gates=gates, direction=direction))
    return out


def _gate_ok(val: float, op: str, thr: float) -> bool:
    if not math.isfinite(val):
        return False
    if op == "gt":
        return val > thr
    if op == "lt":
        return val < thr
    if op == "abs_gt":
        return abs(val) > thr
    return False


def eval_spec_score(spec: Top5Spec, feats: Dict[str, float]) -> float:
    if not all(_gate_ok(float(feats.get(g.prim, float("nan"))), g.op, g.thr) for g in spec.gates):
        return 0.0
    if spec.direction == "long":
        return 1.0
    if spec.direction == "short":
        return -1.0
    # signed: sign of first flow prim (whale_imb_60s preferred)
    flow = float(feats.get("whale_imb_60s", 0.0))
    if not math.isfinite(flow) or flow == 0.0:
        return 0.0
    return 1.0 if flow > 0 else -1.0


def side_sign(side: str) -> int:
    return 1 if str(side).upper() in ("BUY", "LONG", "B") else -1


def _tape_files_in_range(
    tape_root: Path, t_min: float, t_max: float
) -> List[Path]:
    """Only hour files whose date covers [t_min-120s, t_max]."""
    d0 = datetime.fromtimestamp(t_min - 120.0, JST).date()
    d1 = datetime.fromtimestamp(t_max, JST).date()
    out: List[Path] = []
    day = d0
    while day <= d1:
        day_dir = tape_root / f"date={day.isoformat()}"
        if day_dir.exists():
            out.extend(sorted(day_dir.glob("hour=*.jsonl")))
        day = day + timedelta(days=1)
    return out


def build_feat_index(
    t_min: float,
    t_max: float,
    specs: Sequence[Top5Spec],
    tape_root: Path = TAPE_ROOT,
) -> Tuple[List[float], List[FeatRow]]:
    """Compute primitives from liveparity_tape; 1s downsample; causal rows only."""
    from scripts.research.tape_feature_lab.loaders import iter_tape_chunks
    from scripts.research.tape_feature_lab.primitives import compute_primitives

    since_ms = int((t_min - 120.0) * 1000)
    until_ms = int((t_max + 1.0) * 1000)
    files = _tape_files_in_range(tape_root, t_min, t_max)
    print(f"[d_v2] tape_files_in_range={len(files)}", flush=True)

    # Temporarily restrict DEFAULT listing by iterating only selected files via
    # a thin wrapper: monkey-patch list by calling loaders internals per file.
    from scripts.research.tape_feature_lab import loaders as _loaders

    orig = _loaders.list_tape_hour_files

    def _limited_list(*_a: Any, **_k: Any) -> List[Path]:
        return files

    _loaders.list_tape_hour_files = _limited_list  # type: ignore[assignment]
    by_sec: Dict[int, FeatRow] = {}
    n_chunks = 0
    try:
        for chunk in iter_tape_chunks(
            tape_root,
            since_wall_ms=since_ms,
            until_wall_ms=until_ms,
            strict=False,
        ):
            n_chunks += 1
            prims = compute_primitives(chunk)
            wall = np.asarray(chunk.wall_ms, dtype=np.float64)
            # stride sample ~1s if denser than 5Hz to protect 2vCPU
            step = 5 if chunk.n > 5000 else 1
            for i in range(0, chunk.n, step):
                ts = float(wall[i]) / 1000.0
                if ts < t_min - 120.0 or ts >= t_max + 1.0:
                    continue
                feats = {k: float(prims[k][i]) for k in PRIM_KEYS}
                scores = {sp.feature_id: eval_spec_score(sp, feats) for sp in specs}
                row = FeatRow(
                    ts=ts,
                    whale_imb_60s=feats["whale_imb_60s"],
                    rvol_60s=feats["rvol_60s"],
                    vwap_dev_1m=feats["vwap_dev_1m"],
                    depth_imb5=feats["depth_imb5"],
                    rsi=feats["rsi"],
                    scores=scores,
                )
                sec = int(math.floor(ts))
                prev = by_sec.get(sec)
                if prev is None or row.ts >= prev.ts:
                    by_sec[sec] = row
            if n_chunks % 12 == 0:
                print(f"[d_v2] tape_chunks={n_chunks} feat_secs={len(by_sec)}", flush=True)
    finally:
        _loaders.list_tape_hour_files = orig  # type: ignore[assignment]

    rows = [by_sec[s] for s in sorted(by_sec.keys())]
    ts_f = [r.ts for r in rows]
    print(f"[d_v2] feat_index n={len(rows)} chunks={n_chunks}", flush=True)
    return ts_f, rows


def asof_feat(
    entry_ts: float, ts_list: Sequence[float], rows: Sequence[FeatRow]
) -> Optional[FeatRow]:
    if not ts_list:
        return None
    i = bisect_left(ts_list, float(entry_ts)) - 1
    if i < 0:
        return None
    row = rows[i]
    assert row.ts < float(entry_ts), "ASOF_LEAK"
    return row


def enrich_trades(
    trades: Sequence[Any],
    ts_list: Sequence[float],
    rows: Sequence[FeatRow],
    specs: Sequence[Top5Spec],
) -> List[EnrichedTrade]:
    out: List[EnrichedTrade] = []
    for t in trades:
        feat = asof_feat(float(t.entry_ts), ts_list, rows)
        ss = side_sign(t.side)
        if feat is None:
            out.append(
                EnrichedTrade(
                    trade=t,
                    board_ts=None,
                    feats=None,
                    side_sign=ss,
                    whale_align=0.0,
                    top5_fire_n=0,
                    joined=False,
                )
            )
            continue
        scores = feat.scores
        fire_n = sum(1 for v in scores.values() if abs(float(v)) > 0)
        align = float(sum(float(v) for v in scores.values()) * ss)
        out.append(
            EnrichedTrade(
                trade=t,
                board_ts=float(feat.ts),
                feats=feat,
                side_sign=ss,
                whale_align=align,
                top5_fire_n=fire_n,
                joined=True,
            )
        )
    return out


def coverage_report(enriched: Sequence[EnrichedTrade], specs: Sequence[Top5Spec]) -> Dict[str, Any]:
    n = len(enriched)
    j = sum(1 for e in enriched if e.joined)
    fire = {sp.feature_id: 0 for sp in specs}
    for e in enriched:
        if not e.joined or e.feats is None:
            continue
        for fid, sc in e.feats.scores.items():
            if abs(float(sc)) > 0:
                fire[fid] = fire.get(fid, 0) + 1
    return {
        "N": n,
        "joined_n": j,
        "join_rate_pct": round(100.0 * j / n, 4) if n else 0.0,
        "top5_fire": {
            fid: {
                "fire_n": c,
                "fire_rate_pct": round(100.0 * c / n, 4) if n else 0.0,
            }
            for fid, c in fire.items()
        },
        "any_top5_fire_n": sum(1 for e in enriched if e.top5_fire_n > 0),
        "any_top5_fire_rate_pct": round(
            100.0 * sum(1 for e in enriched if e.top5_fire_n > 0) / n, 4
        )
        if n
        else 0.0,
    }


def _stable_unit(key: str) -> float:
    h = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return int(h[:8], 16) / 0xFFFFFFFF


def simulate_skew(
    t: Any,
    *,
    toxic: bool,
    skew_bp: float,
    fill_rate: float,
    inward: bool = False,
) -> Tuple[Optional[float], bool, bool]:
    """Returns (pnl, filled, skewed_or_inward)."""
    if not toxic and not inward:
        return float(t.ret_bp), True, False
    if inward and not toxic:
        # slight inward: always fill, pay half of inward bp
        return float(t.ret_bp) - abs(float(skew_bp)) * 0.5, True, True
    # defensive skew
    u = _stable_unit(f"{t.strategy}|{t.entry_ts:.6f}|{t.side}|skew_v2")
    if u > float(fill_rate):
        return None, False, True
    improved = float(t.ret_bp) + abs(float(skew_bp)) * 0.75
    return improved, True, True


def run_variant(
    enriched: Sequence[EnrichedTrade],
    *,
    refuse_history: List[float],
    variant: str,
) -> Dict[str, Any]:
    from scripts.research.backtest_mm_revival_oos import (
        Trade,
        _rolling_refuse_thr,
        metrics_from_pnls,
        simulate_ih_exit,
        toxic_at_entry,
    )

    hist = list(refuse_history)
    pnls: List[float] = []
    skew_n = 0
    skip = 0
    ih_n = 0
    zm = 0
    adverse_n = 0
    align_n = 0

    for e in enriched:
        t = e.trade
        thr = _rolling_refuse_thr(hist, q=0.75, window=100)
        toxic = toxic_at_entry(t, refuse_thr=thr)
        hist.append(float(t.liveparity.get("toxic_refuse") or 0.0))

        adverse = e.joined and e.whale_align < 0
        aligned = e.joined and e.whale_align > 0
        if adverse:
            adverse_n += 1
        if aligned:
            align_n += 1

        skew_bp = SKEW_BP_V1
        do_skew = toxic
        inward = False
        fill_rate = SKEW_FILL_RATE

        if variant == "v1":
            pass
        elif variant == "v2_A":
            if adverse:
                strength = min(1.0, abs(float(e.whale_align)) / max(1.0, float(len(e.feats.scores) if e.feats else 1)))
                skew_bp = SKEW_BP_V1 + (SKEW_BP_MAX - SKEW_BP_V1) * strength
                do_skew = True
        elif variant == "v2_B":
            if aligned and toxic:
                # with-wind cancels defensive skew
                do_skew = False
            elif aligned and not toxic:
                inward = True
                skew_bp = SKEW_INWARD_BP
        elif variant == "v2_C":
            if adverse:
                strength = min(1.0, abs(float(e.whale_align)) / max(1.0, float(len(e.feats.scores) if e.feats else 1)))
                skew_bp = SKEW_BP_V1 + (SKEW_BP_MAX - SKEW_BP_V1) * strength
                do_skew = True
            elif aligned and toxic:
                do_skew = False
            elif aligned and not toxic:
                inward = True
                skew_bp = SKEW_INWARD_BP
        else:
            raise ValueError(variant)

        pnl_c, filled, skewed = simulate_skew(
            t, toxic=do_skew, skew_bp=skew_bp, fill_rate=fill_rate, inward=inward
        )
        if skewed:
            skew_n += 1
        if not filled or pnl_c is None:
            skip += 1
            continue

        t2 = Trade(
            strategy=t.strategy,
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
        # IH: v2_C micro-adjust friction / early bias via mae gate proxy
        if variant == "v2_C" and adverse:
            # more aggressive IH: reduce friction credit path by lowering mae gate via clone
            t_ih = Trade(
                strategy=t2.strategy,
                side=t2.side,
                entry_ts=t2.entry_ts,
                exit_ts=t2.exit_ts,
                hold_s=t2.hold_s,
                ret_bp=t2.ret_bp,
                mfe_bp=t2.mfe_bp,
                mae_bp=max(t2.mae_bp, 2.0),  # ensure IH eligible when adverse
                entry_tag=t2.entry_tag,
                liveparity=t2.liveparity,
            )
            pnl, fired = simulate_ih_exit(t_ih, friction_bp=CROSS_FRICTION_BP * 0.75)
        elif variant == "v2_C" and aligned:
            pnl, fired = simulate_ih_exit(t2, friction_bp=CROSS_FRICTION_BP * 1.25)
        else:
            pnl, fired = simulate_ih_exit(t2)
        if fired:
            ih_n += 1
        pnls.append(float(pnl))
        mfe_proxy = t2.mfe_bp if not fired else max(0.0, float(pnl))
        if mfe_proxy < ZERO_MFE_BP:
            zm += 1

    m = metrics_from_pnls(
        pnls, attempted_n=len(enriched), filled_n=len(pnls), zero_mfe_n=zm
    )
    # rename keys for report table
    m["N"] = m.get("OOS_N")
    m["model"] = variant
    m["Skipped_N"] = skip
    m["IH_Exit_N"] = ih_n
    m["Skewed_N"] = skew_n
    m["Adverse_Whale_N"] = adverse_n
    m["Align_Whale_N"] = align_n
    return m


def gate_v2(v2: Dict[str, Any], v1: Dict[str, Any]) -> str:
    n = int(v2.get("N") or v2.get("OOS_N") or 0)
    if n < OOS_MIN_N:
        return "NEED_MORE_DATA"
    net = float(v2.get("Total_Net_bp") or 0.0)
    v1_net = float(v1.get("Total_Net_bp") or 0.0)
    pf = v2.get("PF")
    v1_pf = v1.get("PF")
    dd = float(v2.get("MaxDD_bp") or 0.0)
    v1_dd = float(v1.get("MaxDD_bp") or 0.0)
    pf_ok = (
        pf is not None
        and v1_pf is not None
        and float(pf) > float(v1_pf)
        and float(pf) >= PF_MIN_V2
    )
    net_ok = net > v1_net
    dd_ok = dd >= v1_dd  # shallower or equal
    if net_ok and pf_ok and dd_ok:
        return "PASS_V2"
    return "KEEP_V1_ONLY"


def append_experiment_ledger(row: Dict[str, Any], path: Path = EXP_LEDGER) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fp:
        fp.write(json.dumps(row, ensure_ascii=False) + "\n")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Model D v2 OOS BT")
    ap.add_argument("--out", type=Path, default=OUT_JSON)
    ap.add_argument("--ledger", type=Path, default=UNIFIED_LEDGER)
    ap.add_argument("--top5", type=Path, default=TOP5_JSON)
    args = ap.parse_args(argv)

    print(
        f"[d_v2] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )
    try:
        import duckdb

        con = duckdb.connect()
        con.execute("SET threads TO 1")
        con.execute("SET memory_limit = '512MB'")
        con.close()
    except Exception:
        pass

    from scripts.research.backtest_mm_revival_oos import load_trades, time_split

    specs = load_top5_specs(args.top5)
    print(f"[d_v2] top5_n={len(specs)} ids={[s.feature_id for s in specs]}", flush=True)
    assert_no_leak_feature_names([s.feature_id for s in specs])

    trades = load_trades(args.ledger, strategies=(FOCUS,))
    print(f"[d_v2] MS1x2_PROT N={len(trades)}", flush=True)
    if len(trades) < 10:
        print("[d_v2] insufficient trades", flush=True)
        return 1

    t_min = min(t.entry_ts for t in trades)
    t_max = max(t.entry_ts for t in trades)
    ts_list, rows = build_feat_index(t_min, t_max, specs)
    enriched = enrich_trades(trades, ts_list, rows, specs)
    cov = coverage_report(enriched, specs)
    print(f"[d_v2] coverage={cov}", flush=True)

    train_t, test_t = time_split(trades, TRAIN_FRAC)
    train_e = enrich_trades(train_t, ts_list, rows, specs)
    test_e = enrich_trades(test_t, ts_list, rows, specs)
    print(f"[d_v2] split train={len(train_e)} oos={len(test_e)}", flush=True)

    refuse_hist = [float(t.liveparity.get("toxic_refuse") or 0.0) for t in train_t]
    variants = ("v1", "v2_A", "v2_B", "v2_C")
    train_m: Dict[str, Any] = {}
    oos_m: Dict[str, Any] = {}
    for v in variants:
        train_m[v] = run_variant(train_e, refuse_history=[], variant=v)
        # OOS starts with train refuse history (causal)
        oos_m[v] = run_variant(test_e, refuse_history=list(refuse_hist), variant=v)
        oos_m[v]["verdict"] = (
            "BASELINE_V1" if v == "v1" else gate_v2(oos_m[v], oos_m["v1"])
        )
        print(
            f"[d_v2] TRAIN {v} N={train_m[v]['N']} Fill={train_m[v]['Fill_Rate_pct']:.1f}% "
            f"ZM={train_m[v]['Zero_MFE_pct']:.1f}% Net={train_m[v]['Total_Net_bp']:+.3f} "
            f"WR={train_m[v]['WinRate_pct']:.1f}% PF={train_m[v]['PF']} "
            f"MaxDD={train_m[v]['MaxDD_bp']:+.3f}",
            flush=True,
        )
        print(
            f"[d_v2] OOS {v} N={oos_m[v]['N']} Fill={oos_m[v]['Fill_Rate_pct']:.1f}% "
            f"ZM={oos_m[v]['Zero_MFE_pct']:.1f}% Net={oos_m[v]['Total_Net_bp']:+.3f} "
            f"WR={oos_m[v]['WinRate_pct']:.1f}% PF={oos_m[v]['PF']} "
            f"MaxDD={oos_m[v]['MaxDD_bp']:+.3f} verdict={oos_m[v]['verdict']}",
            flush=True,
        )

    best_v2 = None
    for v in ("v2_A", "v2_B", "v2_C"):
        if oos_m[v].get("verdict") == "PASS_V2":
            if best_v2 is None or float(oos_m[v]["Total_Net_bp"]) > float(
                oos_m[best_v2]["Total_Net_bp"]
            ):
                best_v2 = v
    overall = "PASS_V2" if best_v2 else "KEEP_V1_ONLY"

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "focus": FOCUS,
        "train_frac": TRAIN_FRAC,
        "train_n": len(train_e),
        "oos_n_raw": len(test_e),
        "top5_specs": [s.feature_id for s in specs],
        "coverage": cov,
        "params": {
            "skew_bp_v1": SKEW_BP_V1,
            "skew_bp_max": SKEW_BP_MAX,
            "skew_inward_bp": SKEW_INWARD_BP,
            "pf_min_v2": PF_MIN_V2,
            "oos_min_n": OOS_MIN_N,
        },
        "train": train_m,
        "oos": oos_m,
        "overall_verdict": overall,
        "best_v2": best_v2,
        "notes": {
            "asof": "board_ts < entry_ts from liveparity_tape primitives",
            "offline_only": True,
            "pin_untouched": True,
        },
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, args.out)

    stdout_sha = hashlib.sha256(
        json.dumps({"train": train_m, "oos": oos_m}, sort_keys=True).encode("utf-8")
    ).hexdigest()[:8]
    for v in ("v2_A", "v2_B", "v2_C"):
        m = oos_m[v]
        delta = float(m["Total_Net_bp"]) - float(oos_m["v1"]["Total_Net_bp"])
        append_experiment_ledger(
            {
                "ts_jst": datetime.now(JST).isoformat(),
                "hypothesis_id": f"MM_MODEL_D_{v.upper()}_{datetime.now(JST).strftime('%Y%m%d_%H%M%S')}",
                "family": "MM_MODEL_D_V2_WHALE_IMB",
                "features": [s.feature_id for s in specs],
                "features_used_n": len(specs),
                "n_oos": int(m.get("N") or 0),
                "oos_n": int(m.get("N") or 0),
                "p_value": None,
                "net_delta_bp": round(delta, 6),
                "leave_top3_net_bp": m.get("Leave_top3_net_bp"),
                "PF": m.get("PF"),
                "verdict": m.get("verdict"),
                "WIRE": WIRE,
                "ENFORCE": ENFORCE,
                "LIVE": LIVE,
                "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
                "note": f"{v} vs v1 OOS; MaxDD={m.get('MaxDD_bp')}; overall={overall}",
                "stdout_sha256": stdout_sha,
                "report_path": str(args.out),
            }
        )
    print(
        f"[d_v2] saved={args.out} overall={overall} best={best_v2} sha8={stdout_sha}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
