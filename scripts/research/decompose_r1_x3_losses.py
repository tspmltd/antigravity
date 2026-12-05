#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""READ-ONLY loss decomposition of X3+R1 forward-only 125 trades.

Does not modify production code or touch live/shadow units.
Writes data/research/signal_interaction/r1_x3_loss_decomposition.{md,json}.
"""
from __future__ import annotations


# --- AGY governance lock (Gate a) ---
WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False, "GOVERNANCE_VIOLATION"

import json
import time
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = ROOT / "data" / "research" / "signal_interaction"
DRYRUN_LEDGER = ROOT / "data" / "mm_research" / "tf_dryrun" / "tf_dryrun_ledger.jsonl"

SIDS = (
    "TF_TAKER_TREND_VR20_IMB85_120",
    "TF_BREAKOUT_FLOW_EV_900",
    "TF_OVERHEAT_STALL_900",
)
FEAT = {
    "TF_TAKER_TREND_VR20_IMB85_120": "taker_trend_10s_vr20_imb85_long",
    "TF_BREAKOUT_FLOW_EV_900": "breakout_flow_900s",
    "TF_OVERHEAT_STALL_900": "overheat_stall_rev",
}
SHORT = {
    "TF_TAKER_TREND_VR20_IMB85_120": "TAKER_TREND",
    "TF_BREAKOUT_FLOW_EV_900": "BREAKOUT_FLOW",
    "TF_OVERHEAT_STALL_900": "OVERHEAT_STALL",
}
RT_SCENARIOS = (0.0, 1.25, 2.5)
CF_HORIZONS = (120.0, 300.0, 600.0)


@dataclass
class TradeRec:
    sid: str
    side: str
    entry_ts: float
    entry_mid: float
    exit_ts: float
    exit_mid: float
    exit_kind: str
    hold_s: float
    gross_bp: float
    # mid marks at CF horizons (forward-only from exit index)
    cf_mid_120: Optional[float] = None
    cf_mid_300: Optional[float] = None
    cf_mid_600: Optional[float] = None


def _gross(side: str, entry: float, exit_px: float) -> float:
    if entry <= 0 or exit_px <= 0:
        return 0.0
    if side == "BUY":
        return (exit_px - entry) / entry * 1e4
    return (entry - exit_px) / entry * 1e4


def _pf(pnls: List[float]) -> float:
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    gp, gl = sum(wins), abs(sum(losses))
    if gl < 1e-12:
        return 999.0 if gp > 0 else 0.0
    return gp / gl


def _median(xs: List[float]) -> float:
    if not xs:
        return 0.0
    s = sorted(xs)
    return s[len(s) // 2]


def _bucket_exit(kind: str) -> str:
    k = (kind or "").upper()
    if "CATASTROPHIC" in k:
        return "Catastrophe"
    if "OVERHEAT" in k:
        return "Opp_OVERHEAT"
    if "FLOW_SURGE" in k or "HARD" in k and "FLOW" in k:
        return "FlowDecay_HARD"
    if "FLOW_DECAY" in k or "CONTEV" in k or "SOFT" in k:
        return "FlowDecay_SOFT"
    if k == "EOD":
        return "EOD"
    return kind or "OTHER"


def load_frames(max_n: int = 200_000) -> Tuple[List[Any], float]:
    from antigravity.quant_pipeline.feeder_ipc import TickFrame
    from scripts.research.tf_dryrun.engine import load_recent_chunk

    chunk = load_recent_chunk(ring_minutes=48 * 60.0)
    if chunk is None or chunk.n <= 0:
        return [], 0.0
    n = int(chunk.n)
    i0 = max(0, n - max_n)
    frames = []
    for i in range(i0, n):
        buy = float(chunk.print_buy_qty[i])
        sell = float(chunk.print_sell_qty[i])
        prints = []
        if buy > 0:
            prints.append(("BUY", float(chunk.ba[i]), buy))
        if sell > 0:
            prints.append(("SELL", float(chunk.bb[i]), sell))
        frames.append(
            TickFrame(
                seq=i + 1,
                wall_ms=int(chunk.wall_ms[i]),
                board_wall_ms=int(chunk.wall_ms[i]),
                bb=float(chunk.bb[i]),
                ba=float(chunk.ba[i]),
                mid=float(chunk.mid[i]),
                bb_sz=float(chunk.bb_sz[i]),
                ba_sz=float(chunk.ba_sz[i]),
                bid_depth5=float(chunk.bid_depth5[i]),
                ask_depth5=float(chunk.ask_depth5[i]),
                micro_skew_bp=float(chunk.micro_skew_bp[i]),
                prints=prints,
            )
        )
    span_h = (frames[-1].wall_ms - frames[0].wall_ms) / 3.6e6 if frames else 0.0
    return frames, span_h


def run_x3_trades(frames: List[Any]) -> Tuple[List[TradeRec], Dict[str, int], List[float], List[float]]:
    """Replay production TfSingleOwnerSM; return trades + tip edge counts + mid/ts series."""
    from scripts.portfolio_runtime.a1_e2_brain import TfSingleOwnerSM
    from scripts.portfolio_runtime.features_incremental import IncrementalM2Features

    feats = IncrementalM2Features()
    sm = TfSingleOwnerSM()
    open_tr: Dict[str, Dict[str, Any]] = {}
    trades: List[TradeRec] = []
    tip_edges = {s: 0 for s in SIDS}
    prev_tip = {s: 0.0 for s in SIDS}
    mids: List[float] = []
    tss: List[float] = []

    for fr in frames:
        tip = feats.on_tick(fr)
        ts = float(fr.wall_ms) / 1000.0
        mid = float(fr.mid)
        mids.append(mid)
        tss.append(ts)

        for sid in SIDS:
            v = float(tip.get(FEAT[sid]) or 0.0)
            if prev_tip[sid] == 0.0 and v != 0.0:
                tip_edges[sid] += 1
            prev_tip[sid] = v

        r = sm.step(tip, signal_ts=ts, mid=mid, bb=float(fr.bb), ba=float(fr.ba))
        for sid in SIDS:
            des = float(r.desired_legs.get(sid) or 0.0)
            if abs(des) > 0 and sid not in open_tr:
                open_tr[sid] = {
                    "side": "BUY" if des > 0 else "SELL",
                    "entry_ts": ts,
                    "entry_mid": mid,
                    "entry_i": len(mids) - 1,
                }
            elif abs(des) < 1e-12 and sid in open_tr:
                o = open_tr.pop(sid)
                kind = sm.last_exit_kind.get(sid) or "EXIT"
                trades.append(
                    TradeRec(
                        sid=sid,
                        side=o["side"],
                        entry_ts=o["entry_ts"],
                        entry_mid=o["entry_mid"],
                        exit_ts=ts,
                        exit_mid=mid,
                        exit_kind=kind,
                        hold_s=max(0.0, ts - o["entry_ts"]),
                        gross_bp=_gross(o["side"], o["entry_mid"], mid),
                    )
                )
                # stash exit index for CF fill
                trades[-1].__dict__["_exit_i"] = len(mids) - 1  # type: ignore[attr-defined]

    if frames and open_tr:
        ts = tss[-1]
        mid = mids[-1]
        for sid, o in list(open_tr.items()):
            trades.append(
                TradeRec(
                    sid=sid,
                    side=o["side"],
                    entry_ts=o["entry_ts"],
                    entry_mid=o["entry_mid"],
                    exit_ts=ts,
                    exit_mid=mid,
                    exit_kind="EOD",
                    hold_s=max(0.0, ts - o["entry_ts"]),
                    gross_bp=_gross(o["side"], o["entry_mid"], mid),
                )
            )
            trades[-1].__dict__["_exit_i"] = len(mids) - 1

    # Fill counterfactual mids (forward-only search on ts series)
    for tr in trades:
        ei = int(tr.__dict__.get("_exit_i", -1))
        if ei < 0:
            continue
        t_exit = tss[ei]
        targets = {h: None for h in CF_HORIZONS}
        for j in range(ei, len(tss)):
            dt = tss[j] - t_exit
            for h in CF_HORIZONS:
                if targets[h] is None and dt >= h:
                    targets[h] = mids[j]
            if all(v is not None for v in targets.values()):
                break
        tr.cf_mid_120 = targets[120.0]
        tr.cf_mid_300 = targets[300.0]
        tr.cf_mid_600 = targets[600.0]
        tr.__dict__.pop("_exit_i", None)

    return trades, tip_edges, mids, tss


def count_batch_edges(frames_meta_span_h: float) -> Dict[str, Any]:
    """Batch dryrun feature edges on same recent tape window (parity check)."""
    import numpy as np
    from scripts.research.tf_dryrun.engine import load_recent_chunk
    from scripts.portfolio_runtime.features_m2 import compute_m2_features

    chunk = load_recent_chunk(ring_minutes=48 * 60.0)
    if chunk is None or chunk.n <= 0:
        return {}
    n = int(chunk.n)
    i0 = max(0, n - 200_000)
    # Slice chunk arrays for the same window as incremental
    # compute_m2_features needs a TapeChunk — use full then count on slice
    feats = compute_m2_features(chunk)
    out = {}
    span_h = (float(chunk.wall_ms[-1]) - float(chunk.wall_ms[i0])) / 3.6e6
    for sid, key in FEAT.items():
        arr = np.asarray(feats.get(key), dtype=float)
        if arr.size == 0:
            out[sid] = {"edges": 0, "per_h": 0.0}
            continue
        sl = arr[i0:]
        edges = int(((sl[1:] != 0) & (sl[:-1] == 0)).sum()) + (1 if sl[0] != 0 else 0)
        # also count nonzero pulses (cooldown makes most edges 1-tick)
        out[sid] = {
            "edges": edges,
            "nonzero_ticks": int((sl != 0).sum()),
            "per_h": round(edges / span_h, 3) if span_h > 0 else 0.0,
            "span_h": round(span_h, 3),
        }
    return out


def dryrun_ledger_rates() -> Dict[str, Any]:
    if not DRYRUN_LEDGER.exists():
        return {}
    by: Dict[str, List[dict]] = defaultdict(list)
    for line in DRYRUN_LEDGER.open():
        o = json.loads(line)
        sid = o.get("strategy_id")
        if sid in SIDS:
            by[sid].append(o)
    out = {}
    for sid in SIDS:
        rows = by.get(sid) or []
        if not rows:
            out[sid] = {"N": 0, "per_h": 0.0, "span_h": 0.0, "med_hold_s": 0.0, "sum_pnl_bp": 0.0}
            continue
        ts = [float(r["entry_ts"]) for r in rows]
        span_h = (max(ts) - min(ts)) / 3600.0
        holds = [float(r.get("hold_s") or 0.0) for r in rows]
        out[sid] = {
            "N": len(rows),
            "span_h": round(span_h, 3),
            "per_h": round(len(rows) / span_h, 3) if span_h > 0 else 0.0,
            "med_hold_s": round(_median(holds), 2),
            "sum_pnl_bp": round(sum(float(r.get("pnl_bp") or 0.0) for r in rows), 3),
        }
        ek: Dict[str, int] = defaultdict(int)
        for r in rows:
            ek[str(r.get("exit_kind") or "?")] += 1
        out[sid]["exit_kinds"] = dict(sorted(ek.items(), key=lambda kv: -kv[1])[:8])
    return out


def strat_table(trades: List[TradeRec], span_h: float, tip_edges: Dict[str, int]) -> Dict[str, Any]:
    out = {}
    for sid in SIDS:
        rows = [t for t in trades if t.sid == sid]
        gross = [t.gross_bp for t in rows]
        holds = [t.hold_s for t in rows]
        block: Dict[str, Any] = {
            "short": SHORT[sid],
            "N": len(rows),
            "WR%_gross": round(100.0 * sum(1 for g in gross if g > 0) / len(rows), 2) if rows else 0.0,
            "med_hold_s": round(_median(holds), 2),
            "Gross_sum_bp": round(sum(gross), 3),
            "Gross_EV_bp": round(sum(gross) / len(rows), 3) if rows else 0.0,
            "Gross_PF": round(_pf(gross), 4) if rows else 0.0,
            "tip_edges": tip_edges.get(sid, 0),
            "fires_per_h": round(tip_edges.get(sid, 0) / span_h, 3) if span_h > 0 else 0.0,
            "trades_per_h": round(len(rows) / span_h, 3) if span_h > 0 else 0.0,
            "by_rt": {},
        }
        for rt in RT_SCENARIOS:
            nets = [g - rt for g in gross]
            block["by_rt"][str(rt)] = {
                "Net_sum_bp": round(sum(nets), 3),
                "Net_EV_bp": round(sum(nets) / len(rows), 3) if rows else 0.0,
                "Net_PF": round(_pf(nets), 4) if rows else 0.0,
                "WR%_net": round(100.0 * sum(1 for n in nets if n > 0) / len(rows), 2) if rows else 0.0,
            }
        out[sid] = block
    # portfolio
    gross_all = [t.gross_bp for t in trades]
    port = {
        "N": len(trades),
        "Gross_sum_bp": round(sum(gross_all), 3),
        "Gross_PF": round(_pf(gross_all), 4) if trades else 0.0,
        "by_rt": {},
    }
    for rt in RT_SCENARIOS:
        nets = [g - rt for g in gross_all]
        port["by_rt"][str(rt)] = {
            "Net_sum_bp": round(sum(nets), 3),
            "Net_PF": round(_pf(nets), 4) if trades else 0.0,
        }
    out["PORTFOLIO"] = port
    return out


def exit_table(trades: List[TradeRec]) -> Dict[str, Any]:
    by: Dict[str, List[TradeRec]] = defaultdict(list)
    for t in trades:
        by[_bucket_exit(t.exit_kind)].append(t)
    total = max(1, len(trades))
    out = {}
    for kind, rows in sorted(by.items(), key=lambda kv: -len(kv[1])):
        gross = [t.gross_bp for t in rows]
        nets = [g - 2.5 for g in gross]
        # BadExit: actual exit gross < CF hold gross at horizon (cut a better path)
        bad = {h: 0 for h in CF_HORIZONS}
        cf_delta = {h: [] for h in CF_HORIZONS}
        for t in rows:
            for h, attr in ((120.0, "cf_mid_120"), (300.0, "cf_mid_300"), (600.0, "cf_mid_600")):
                m = getattr(t, attr)
                if m is None:
                    continue
                cf_g = _gross(t.side, t.entry_mid, m)
                delta = t.gross_bp - cf_g  # negative => actual worse than holding
                cf_delta[h].append(delta)
                # BadExit: cut a winning/recovering leg early (CF better by > RT barrier)
                if cf_g > t.gross_bp + 0.5:  # CF at least 0.5bp better
                    bad[h] += 1
        n = len(rows)
        out[kind] = {
            "N": n,
            "pct_exits": round(100.0 * n / total, 2),
            "med_hold_s": round(_median([t.hold_s for t in rows]), 2),
            "Gross_EV_bp": round(sum(gross) / n, 3) if n else 0.0,
            "Gross_sum_bp": round(sum(gross), 3),
            "Net_EV_bp_RT2.5": round(sum(nets) / n, 3) if n else 0.0,
            "Net_sum_bp_RT2.5": round(sum(nets), 3),
            "Gross_PF": round(_pf(gross), 4) if n else 0.0,
            "Net_PF_RT2.5": round(_pf(nets), 4) if n else 0.0,
            "BadExit%": {
                f"+{int(h)}s": round(100.0 * bad[h] / n, 2) if n else 0.0 for h in CF_HORIZONS
            },
            "Net_Exit_Delta_vs_CF_median": {
                f"+{int(h)}s": round(_median(cf_delta[h]), 3) if cf_delta[h] else None
                for h in CF_HORIZONS
            },
        }
        rk: Dict[str, int] = defaultdict(int)
        for t in rows:
            rk[t.exit_kind] += 1
        out[kind]["raw_kinds"] = dict(sorted(rk.items(), key=lambda kv: -kv[1]))
    return out


def diagnose(
    strat: Dict[str, Any],
    exits: Dict[str, Any],
    tip_edges: Dict[str, int],
    batch: Dict[str, Any],
    dry: Dict[str, Any],
    span_h: float,
) -> Dict[str, Any]:
    """Score A/B/C/D root causes."""
    scores = {"A_overfire_cadence": 0, "B_premature_flowdecay": 0, "C_toxic_strategy": 0, "D_taker_cost_mismatch": 0}
    evidence = []

    # A: firing rate vs dryrun / batch
    for sid in SIDS:
        inc_ph = tip_edges.get(sid, 0) / span_h if span_h else 0
        dry_ph = (dry.get(sid) or {}).get("per_h") or 0
        batch_ph = (batch.get(sid) or {}).get("per_h") or 0
        if dry_ph > 0 and inc_ph > 1.8 * dry_ph:
            scores["A_overfire_cadence"] += 2
            evidence.append(
                f"A: {SHORT[sid]} tip {inc_ph:.2f}/h vs dryrun {dry_ph:.2f}/h (>{1.8}x)"
            )
        if batch_ph > 0 and abs(inc_ph - batch_ph) / batch_ph > 0.5:
            scores["A_overfire_cadence"] += 1
            evidence.append(
                f"A: {SHORT[sid]} inc {inc_ph:.2f}/h vs batch {batch_ph:.2f}/h mismatch"
            )

    # B: FlowDecay soft BadExit and med hold ~55s
    soft = exits.get("FlowDecay_SOFT") or {}
    if soft:
        be120 = (soft.get("BadExit%") or {}).get("+120s") or 0
        if soft.get("med_hold_s", 0) < 90 and be120 >= 40:
            scores["B_premature_flowdecay"] += 3
            evidence.append(
                f"B: FlowDecay_SOFT med_hold={soft.get('med_hold_s')}s BadExit%+120s={be120} "
                f"Net_EV={soft.get('Net_EV_bp_RT2.5')}"
            )
        elif be120 >= 25:
            scores["B_premature_flowdecay"] += 2
            evidence.append(f"B: FlowDecay_SOFT BadExit%+120s={be120}")

    # C: one strategy dominates net loss
    nets = {
        sid: (strat[sid]["by_rt"]["2.5"]["Net_sum_bp"])
        for sid in SIDS
        if sid in strat
    }
    if nets:
        worst = min(nets, key=nets.get)
        best = max(nets, key=nets.get)
        total_neg = sum(v for v in nets.values() if v < 0)
        if total_neg < 0 and nets[worst] < 0.7 * total_neg:
            scores["C_toxic_strategy"] += 3
            evidence.append(
                f"C: {SHORT[worst]} Net_sum={nets[worst]} dominates portfolio drag "
                f"(share={nets[worst]/total_neg:.0%} of negative mass)"
            )
        elif nets[worst] < -50 and nets[best] > 0:
            scores["C_toxic_strategy"] += 2
            evidence.append(f"C: {SHORT[worst]} toxic while {SHORT[best]} positive")

    # D: gross PF OK / net PF bad under RT 2.5; improves at 1.25/0
    port = strat.get("PORTFOLIO") or {}
    gpf = port.get("Gross_PF") or 0
    npf25 = (port.get("by_rt") or {}).get("2.5", {}).get("Net_PF") or 0
    npf125 = (port.get("by_rt") or {}).get("1.25", {}).get("Net_PF") or 0
    npf0 = (port.get("by_rt") or {}).get("0.0", {}).get("Net_PF") or 0
    if gpf >= 1.0 and npf25 < 1.0:
        scores["D_taker_cost_mismatch"] += 3
        evidence.append(f"D: Gross_PF={gpf:.3f} >=1 but Net_PF@2.5={npf25:.3f} <1")
    elif gpf >= 0.9 and npf25 < gpf * 0.85:
        scores["D_taker_cost_mismatch"] += 2
        evidence.append(f"D: cost erodes PF Gross={gpf:.3f} → Net2.5={npf25:.3f}")
    if npf125 >= 1.0 and npf25 < 1.0:
        scores["D_taker_cost_mismatch"] += 2
        evidence.append(f"D: Net_PF@1.25={npf125:.3f} viable; @2.5={npf25:.3f} not — Maker/SOFT exit needed")
    if npf0 >= 1.0 and npf25 < 0.85:
        scores["D_taker_cost_mismatch"] += 1
        evidence.append(f"D: pure Gross PF={npf0:.3f}; Taker RT kills edge")

    # primary
    primary = max(scores, key=scores.get)
    labels = {
        "A_overfire_cadence": "A",
        "B_premature_flowdecay": "B",
        "C_toxic_strategy": "C",
        "D_taker_cost_mismatch": "D",
    }
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    return {
        "scores": scores,
        "primary": labels[primary],
        "primary_key": primary,
        "ranked": [(labels[k], v) for k, v in ranked],
        "evidence": evidence,
        "portfolio_gross_pf": gpf,
        "portfolio_net_pf": {"0.0": npf0, "1.25": npf125, "2.5": npf25},
    }


def render_md(report: Dict[str, Any]) -> str:
    lines = []
    lines.append("# R1+X3 Loss Decomposition (READ-ONLY)\n")
    lines.append(
        f"- frames={report['frames']} span_h={report['span_h']} N={report['N']} "
        f"(forward-only, no production edits)\n"
    )
    lines.append("\n## Table 1 — Strategy Gross vs Net + Firing Rate\n\n")
    lines.append(
        "| Strategy | N | WR%G | med_hold | Gross_sum | Gross_EV | Gross_PF | "
        "Net0 | PF0 | Net1.25 | PF1.25 | Net2.5 | PF2.5 | tip/h | dry/h | batch/h |\n"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|\n")
    strat = report["by_strategy"]
    dry = report.get("dryrun_ledger") or {}
    batch = report.get("batch_feature_edges") or {}
    for sid in SIDS:
        s = strat[sid]
        d = dry.get(sid) or {}
        b = batch.get(sid) or {}
        r0, r1, r2 = s["by_rt"]["0.0"], s["by_rt"]["1.25"], s["by_rt"]["2.5"]
        lines.append(
            f"| {s['short']} | {s['N']} | {s['WR%_gross']} | {s['med_hold_s']} | "
            f"{s['Gross_sum_bp']} | {s['Gross_EV_bp']} | {s['Gross_PF']} | "
            f"{r0['Net_sum_bp']} | {r0['Net_PF']} | {r1['Net_sum_bp']} | {r1['Net_PF']} | "
            f"{r2['Net_sum_bp']} | {r2['Net_PF']} | {s['fires_per_h']} | "
            f"{d.get('per_h', '—')} | {b.get('per_h', '—')} |\n"
        )
    p = strat["PORTFOLIO"]
    lines.append(
        f"| PORTFOLIO | {p['N']} |  |  | {p['Gross_sum_bp']} |  | {p['Gross_PF']} | "
        f"{p['by_rt']['0.0']['Net_sum_bp']} | {p['by_rt']['0.0']['Net_PF']} | "
        f"{p['by_rt']['1.25']['Net_sum_bp']} | {p['by_rt']['1.25']['Net_PF']} | "
        f"{p['by_rt']['2.5']['Net_sum_bp']} | {p['by_rt']['2.5']['Net_PF']} |  |  |  |\n"
    )

    lines.append("\n## Table 2 — Exit-Reason Breakdown\n\n")
    lines.append(
        "| Exit | N | % | med_hold | Gross_EV | Net_EV@2.5 | Gross_PF | Net_PF@2.5 | "
        "BadExit%+120 | +300 | +600 |\n"
    )
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|\n")
    for kind, e in report["by_exit"].items():
        be = e["BadExit%"]
        lines.append(
            f"| {kind} | {e['N']} | {e['pct_exits']} | {e['med_hold_s']} | "
            f"{e['Gross_EV_bp']} | {e['Net_EV_bp_RT2.5']} | {e['Gross_PF']} | {e['Net_PF_RT2.5']} | "
            f"{be['+120s']} | {be['+300s']} | {be['+600s']} |\n"
        )

    dgn = report["diagnosis"]
    lines.append("\n## Diagnosis\n\n")
    lines.append(f"**Primary:** `{dgn['primary']}` ({dgn['primary_key']})  \n")
    lines.append(f"Scores: `{dgn['scores']}`  \n")
    lines.append(f"Ranked: `{dgn['ranked']}`  \n\n")
    for ev in dgn["evidence"]:
        lines.append(f"- {ev}\n")
    lines.append(
        "\nLabels: (A) 100ms cadence over-fire (B) FlowDecay premature ~55s "
        "(C) single toxic strategy (D) Taker cost on Maker/longer-hold designs\n"
    )
    return "".join(lines)


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    print("[decomp] loading frames…", flush=True)
    frames, span_h = load_frames()
    print(f"[decomp] frames={len(frames)} span_h={span_h:.3f}", flush=True)
    if not frames:
        raise SystemExit("no frames")

    print("[decomp] X3 replay…", flush=True)
    trades, tip_edges, _, _ = run_x3_trades(frames)
    print(f"[decomp] trades={len(trades)} tip_edges={tip_edges}", flush=True)

    print("[decomp] batch feature edges…", flush=True)
    try:
        batch = count_batch_edges(span_h)
    except Exception as exc:  # noqa: BLE001
        print(f"[decomp] batch failed: {exc}", flush=True)
        batch = {"error": str(exc)}

    dry = dryrun_ledger_rates()
    strat = strat_table(trades, span_h, tip_edges)
    exits = exit_table(trades)
    dgn = diagnose(strat, exits, tip_edges, batch if "error" not in batch else {}, dry, span_h)

    report = {
        "frames": len(frames),
        "span_h": round(span_h, 3),
        "N": len(trades),
        "tip_edges": tip_edges,
        "by_strategy": strat,
        "by_exit": exits,
        "batch_feature_edges": batch,
        "dryrun_ledger": dry,
        "diagnosis": dgn,
        "trades_sample": [
            {
                "sid": t.sid,
                "side": t.side,
                "hold_s": round(t.hold_s, 2),
                "exit_kind": t.exit_kind,
                "gross_bp": round(t.gross_bp, 3),
                "net_2.5": round(t.gross_bp - 2.5, 3),
            }
            for t in trades[:30]
        ],
    }
    (OUT_DIR / "r1_x3_loss_decomposition.json").write_text(
        json.dumps(report, indent=2, default=str), encoding="utf-8"
    )
    md = render_md(report)
    (OUT_DIR / "r1_x3_loss_decomposition.md").write_text(md, encoding="utf-8")
    print(md)
    print(f"wrote {OUT_DIR / 'r1_x3_loss_decomposition.md'}", flush=True)


if __name__ == "__main__":
    main()
