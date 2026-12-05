#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Strict forward-only X0 vs X3+R1 verification (no lookahead).

Replays liveparity tape through IncrementalM2Features + production owners.
Writes data/research/signal_interaction/r1_x3_forward_verify.{md,json}.

WIRE=NO LIVE=OFF — does not touch systemd units or venue.
"""
from __future__ import annotations


# --- AGY governance lock (Gate a) ---
WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False, "GOVERNANCE_VIOLATION"

import json
import math
import time
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = ROOT / "data" / "research" / "signal_interaction"
RT_COST_BP = 2.5  # realistic round-trip spread+slippage


@dataclass
class Trade:
    sid: str
    side: str
    entry_ts: float
    entry_mid: float
    exit_ts: float = 0.0
    exit_mid: float = 0.0
    exit_kind: str = ""
    pnl_bp: float = 0.0


@dataclass
class Book:
    trades: List[Trade] = field(default_factory=list)
    open: Dict[str, Trade] = field(default_factory=dict)
    oh_fires: int = 0
    entries: int = 0
    reentry_churn_10s: int = 0
    last_exit: Dict[str, Tuple[float, str]] = field(default_factory=dict)


def _pnl(side: str, entry: float, exit_px: float) -> float:
    if entry <= 0 or exit_px <= 0:
        return 0.0
    raw = (exit_px - entry) / entry * 1e4 if side == "BUY" else (entry - exit_px) / entry * 1e4
    return raw - RT_COST_BP


def _stats(trades: List[Trade]) -> Dict[str, Any]:
    if not trades:
        return {
            "N": 0,
            "WR%": 0.0,
            "PF": 0.0,
            "sum_bp": 0.0,
            "MaxDD_bp": 0.0,
            "median_hold_s": 0.0,
        }
    pnls = [t.pnl_bp for t in trades]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    gp = sum(wins)
    gl = abs(sum(losses))
    pf = (gp / gl) if gl > 1e-12 else (999.0 if gp > 0 else 0.0)
    eq = 0.0
    peak = 0.0
    maxdd = 0.0
    for p in pnls:
        eq += p
        peak = max(peak, eq)
        maxdd = min(maxdd, eq - peak)
    holds = sorted(max(0.0, t.exit_ts - t.entry_ts) for t in trades)
    mid_h = holds[len(holds) // 2]
    return {
        "N": len(trades),
        "WR%": 100.0 * len(wins) / len(trades),
        "PF": round(pf, 4),
        "sum_bp": round(sum(pnls), 3),
        "MaxDD_bp": round(maxdd, 3),
        "median_hold_s": round(mid_h, 2),
    }


def _close(book: Book, sid: str, ts: float, mid: float, kind: str) -> None:
    tr = book.open.pop(sid, None)
    if tr is None:
        return
    tr.exit_ts = ts
    tr.exit_mid = mid
    tr.exit_kind = kind
    tr.pnl_bp = _pnl(tr.side, tr.entry_mid, mid)
    book.trades.append(tr)
    book.last_exit[sid] = (ts, tr.side)


def _open(book: Book, sid: str, side: str, ts: float, mid: float) -> None:
    prev = book.last_exit.get(sid)
    if prev and (ts - prev[0]) <= 10.0 and prev[1] == side:
        book.reentry_churn_10s += 1
    book.open[sid] = Trade(sid, side, ts, mid)
    book.entries += 1


def run_x3(frames: List[Any]) -> Dict[str, Any]:
    from scripts.portfolio_runtime.a1_e2_brain import TfSingleOwnerSM
    from scripts.portfolio_runtime.features_incremental import IncrementalM2Features

    feats = IncrementalM2Features()
    sm = TfSingleOwnerSM()
    book = Book()
    mm_paused_ticks = 0
    mm_active_ticks = 0
    t0 = time.time()
    for fr in frames:
        tip = feats.on_tick(fr)
        ts = float(fr.wall_ms) / 1000.0
        mid = float(fr.mid)
        r = sm.step(tip, signal_ts=ts, mid=mid, bb=float(fr.bb), ba=float(fr.ba))
        if r.overheat_fires:
            book.oh_fires += 1
        if r.tf_active:
            mm_paused_ticks += 1
        else:
            mm_active_ticks += 1
        # Sync book from owner transitions
        for sid, des in r.desired_legs.items():
            open_tr = book.open.get(sid)
            if abs(des) > 0 and open_tr is None:
                side = "BUY" if des > 0 else "SELL"
                _open(book, sid, side, ts, mid)
            elif abs(des) < 1e-12 and open_tr is not None:
                kind = sm.last_exit_kind.get(sid) or "EXIT"
                _close(book, sid, ts, mid, kind)
    # Flatten leftovers at last mid
    if frames:
        last = frames[-1]
        ts = float(last.wall_ms) / 1000.0
        mid = float(last.mid)
        for sid in list(book.open.keys()):
            _close(book, sid, ts, mid, "EOD")
    st = _stats(book.trades)
    churn = (
        100.0 * book.reentry_churn_10s / max(1, book.entries)
        if book.entries
        else 0.0
    )
    st.update(
        {
            "OVERHEAT_fires": book.oh_fires,
            "reentry_churn_10s%": round(churn, 3),
            "mm_paused_ticks": mm_paused_ticks,
            "mm_active_ticks": mm_active_ticks,
            "r1_pause_frac": round(
                mm_paused_ticks / max(1, mm_paused_ticks + mm_active_ticks), 4
            ),
            "elapsed_s": round(time.time() - t0, 2),
            "design": "X3+R1",
        }
    )
    return st


def run_x0_legacy(frames: List[Any]) -> Dict[str, Any]:
    """Legacy stacked exits approximation: tip SM horizon/TP/SL + early wall/LUT flatten.

    Reimplemented as research baseline (not production path).
    """
    from scripts.portfolio_runtime.features_incremental import IncrementalM2Features
    from scripts.research.tf_dryrun.strategies import specs_by_id

    feats = IncrementalM2Features()
    specs = specs_by_id()
    feature = {
        "TF_OVERHEAT_STALL_900": "overheat_stall_rev",
        "TF_BREAKOUT_FLOW_EV_900": "breakout_flow_900s",
        "TF_TAKER_TREND_VR20_IMB85_120": "taker_trend_10s_vr20_imb85_long",
    }
    sids = list(feature.keys())
    book = Book()
    cool: Dict[str, float] = {s: 0.0 for s in sids}
    open_meta: Dict[str, Dict[str, Any]] = {}
    prev_pulse = {s: 0.0 for s in sids}
    t0 = time.time()

    for fr in frames:
        tip = feats.on_tick(fr)
        ts = float(fr.wall_ms) / 1000.0
        mid = float(fr.mid)
        # Legacy: level-ish with cooldown (not edge-reset)
        for sid in sids:
            pulse = float(tip.get(feature[sid]) or 0.0)
            if sid == "TF_OVERHEAT_STALL_900" and pulse != 0.0 and prev_pulse[sid] == 0.0:
                book.oh_fires += 1
            prev_pulse[sid] = pulse
            tr = book.open.get(sid)
            if tr is not None:
                spec = specs[sid]
                hold = ts - tr.entry_ts
                unreal = _pnl(tr.side, tr.entry_mid, mid) + RT_COST_BP  # raw mark
                # Fighting: wall soft + LUT-ish p from hold
                p_hard = min(1.0, 0.15 + 0.02 * hold + 0.08 * max(0.0, -unreal))
                wall = float(tip.get("wall_collapse_bid" if tr.side == "BUY" else "wall_collapse_ask") or 0)
                if unreal <= -90:
                    _close(book, sid, ts, mid, "CATASTROPHIC")
                    cool[sid] = ts + 60.0
                    continue
                if p_hard >= 0.65 or wall >= 1.0:
                    _close(book, sid, ts, mid, "LUT_OR_WALL")
                    cool[sid] = ts + 2.0  # legacy short CD → churn
                    continue
                if hold >= float(spec.horizon_s):
                    _close(book, sid, ts, mid, "HORIZON")
                    cool[sid] = ts + 60.0
                    continue
                if unreal <= float(spec.sl_bp):
                    _close(book, sid, ts, mid, "SL")
                    cool[sid] = ts + 60.0
                    continue
                if unreal >= float(spec.tp_bp):
                    _close(book, sid, ts, mid, "TP")
                    cool[sid] = ts + 60.0
                    continue
            else:
                if pulse == 0.0 or ts < cool[sid] or mid <= 0:
                    continue
                side = "BUY" if pulse > 0 else "SELL"
                _open(book, sid, side, ts, mid)

    if frames:
        last = frames[-1]
        ts = float(last.wall_ms) / 1000.0
        mid = float(last.mid)
        for sid in list(book.open.keys()):
            _close(book, sid, ts, mid, "EOD")
    st = _stats(book.trades)
    churn = 100.0 * book.reentry_churn_10s / max(1, book.entries) if book.entries else 0.0
    st.update(
        {
            "OVERHEAT_fires": book.oh_fires,
            "reentry_churn_10s%": round(churn, 3),
            "elapsed_s": round(time.time() - t0, 2),
            "design": "X0_legacy_stacked",
        }
    )
    return st


def load_frames(max_hours: float = 36.0) -> List[Any]:
    from antigravity.quant_pipeline.feeder_ipc import TickFrame
    from scripts.research.tf_dryrun.engine import load_recent_chunk

    chunk = load_recent_chunk(ring_minutes=max_hours * 60.0)
    if chunk is None or chunk.n <= 0:
        return []
    # Subsample if huge: keep causal order, stride to ~200ms already
    frames = []
    n = int(chunk.n)
    # Cap ~200k ticks (~11h @200ms) for runtime budget
    i0 = max(0, n - 200_000)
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
    return frames


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    print("[verify] loading frames…", flush=True)
    frames = load_frames()
    print(f"[verify] frames={len(frames)}", flush=True)
    if not frames:
        raise SystemExit("no tape frames")

    # OVERHEAT fire probe on features alone
    from scripts.portfolio_runtime.features_incremental import IncrementalM2Features

    feats = IncrementalM2Features()
    oh_n = 0
    for fr in frames:
        tip = feats.on_tick(fr)
        if float(tip.get("overheat_stall_rev") or 0.0) != 0.0:
            oh_n += 1
    print(f"[verify] incremental OVERHEAT tip pulses={oh_n}", flush=True)

    print("[verify] X3+R1…", flush=True)
    x3 = run_x3(frames)
    print("[verify] X0…", flush=True)
    x0 = run_x0_legacy(frames)

    report = {
        "cost_model_bp_rt": RT_COST_BP,
        "frames": len(frames),
        "span_h": round(
            (frames[-1].wall_ms - frames[0].wall_ms) / 3.6e6, 3
        ),
        "overheat_tip_pulses": oh_n,
        "X0": x0,
        "X3_R1": x3,
        "root_cause_overheat": {
            "was": "tick EMA α=0.15/tick + stall≥2s — decays before stall at 100–200ms",
            "fix": "dryrun/proverb parity: |ret5m|/|ret10m|≥20bp + stall30s + dry vol + opp flow",
        },
    }
    (OUT_DIR / "r1_x3_forward_verify.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )
    md = []
    md.append("# R1+X3 Forward-Only Verify\n")
    md.append(f"- frames={len(frames)} span_h={report['span_h']} RT_cost={RT_COST_BP}bp\n")
    md.append(f"- OVERHEAT tip pulses (fixed incremental)={oh_n}\n")
    md.append("\n| Design | N | WR% | PF | sum_bp | MaxDD | med_hold | churn10s% | OH_fires |\n")
    md.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|\n")
    for key in ("X0", "X3_R1"):
        s = report[key]
        md.append(
            f"| {s['design']} | {s['N']} | {s['WR%']:.1f} | {s['PF']} | {s['sum_bp']} | "
            f"{s['MaxDD_bp']} | {s['median_hold_s']} | {s['reentry_churn_10s%']} | {s['OVERHEAT_fires']} |\n"
        )
    md.append(
        "\n**Root cause:** tick-EMA α mismatched to 100–200ms cadence; "
        "fixed to dryrun proverb multi-horizon stall/dry/opp-flow.\n"
    )
    (OUT_DIR / "r1_x3_forward_verify.md").write_text("".join(md), encoding="utf-8")
    print("".join(md))
    print(f"wrote {OUT_DIR / 'r1_x3_forward_verify.md'}", flush=True)


if __name__ == "__main__":
    main()
