#!/usr/bin/env python3
"""MS1 Entry Signal Comprehensive Matrix Backtest (BUY-only / SELL-BUY / SELL-only).

Evaluates diverse feature sets from docs/ops/ms1_entry_signal_inventory.md
(A: Book Engine, B: Feeder Flow, C: Queue, E: Thresholds, F: Directional Derivations).
Selects TOP 3 feature combinations for:
  1. BUY-only (D1)
  2. SELL-BUY (D2)
  3. SELL-only (D3)

Outputs quantitative markout metrics:
  - n (sample count)
  - ev_mk05 (0.5s markout bp)
  - ev_mk1s (1.0s markout bp - primary yardstick D03)
  - ev_mk3s (3.0s markout bp)
  - wr_mk1s (1.0s win rate %)
  - mae_1s / mfe_1s (1.0s adverse / favorable excursion)
  - sharpe_1s (ev / stdev proxy)
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

AG = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.run_dryrun_tf2b_wobi3 import (  # noqa: E402
    WOBIDirectionalEngine3,
)

MK_HORIZONS = (0.5, 1.0, 3.0)
JST = timezone(timedelta(hours=9))


@dataclass
class Pending:
    side: str
    set_id: str
    dir_id: str
    t0: float
    entry: float
    mid0: float


@dataclass
class CellStats:
    n: int = 0
    sum_mk05: float = 0.0
    sum_mk1: float = 0.0
    sum_mk3: float = 0.0
    sum_mk1_sq: float = 0.0
    wins_mk1: int = 0
    sum_mae1: float = 0.0
    sum_mfe1: float = 0.0

    def summary(self) -> Dict[str, Any]:
        if self.n == 0:
            return {
                "n": 0,
                "ev_mk05": None,
                "ev_mk1s": None,
                "ev_mk3s": None,
                "wr_mk1s": None,
                "mae_1s": None,
                "mfe_1s": None,
                "sharpe_1s": None,
                "judge": "UNJUDGED",
            }
        ev1 = self.sum_mk1 / self.n
        var1 = max(0.0, (self.sum_mk1_sq / self.n) - (ev1 ** 2))
        std1 = math.sqrt(var1)
        sharpe = (ev1 / std1) if std1 > 1e-6 else 0.0
        return {
            "n": self.n,
            "ev_mk05": round(self.sum_mk05 / self.n, 4),
            "ev_mk1s": round(ev1, 4),
            "ev_mk3s": round(self.sum_mk3 / self.n, 4),
            "wr_mk1s": round(100.0 * self.wins_mk1 / self.n, 2),
            "mae_1s": round(self.sum_mae1 / self.n, 4),
            "mfe_1s": round(self.sum_mfe1 / self.n, 4),
            "sharpe_1s": round(sharpe, 4),
            "judge": "UNJUDGED" if self.n < 20 else "OK",
        }


def _book_apply(book: Dict[float, float], levels: List[Dict[str, Any]], side: str) -> None:
    for lv in levels or []:
        px = float(lv.get("price") or 0.0)
        sz = float(lv.get("size") or 0.0)
        if px <= 0:
            continue
        if sz <= 0:
            book.pop(px, None)
        else:
            book[px] = sz


def _top(book: Dict[float, float], side: str, n: int = 8) -> List[Dict[str, float]]:
    if not book:
        return []
    keys = sorted(book.keys(), reverse=(side == "bid"))[:n]
    return [{"price": k, "size": book[k]} for k in keys]


def _side_flow(prev: Dict[float, float], curr: Dict[float, float]) -> Tuple[float, float]:
    cancel = 0.0
    refill = 0.0
    for p, pv in prev.items():
        cv = curr.get(p, 0.0)
        if cv < pv:
            cancel += pv - cv
        elif cv > pv:
            refill += cv - pv
    for p, cv in curr.items():
        if p not in prev:
            refill += cv
    return cancel, refill


# =========================================================================
# Feature Set Definitions (12 Distinct Combinations)
# =========================================================================

FEATURE_SET_DESCRIPTIONS = {
    "S01_OFI_CORE": "OFI Core (F02: ofi_aligned > 0)",
    "S02_WOBI_OFI": "Standard WOBI+OFI (F02 ∧ wobi_aligned >= 0.20)",
    "S03_WOBI_OFI_TAKER": "WOBI+OFI + Net Taker Delta (S02 ∧ taker_delta > 0)",
    "S04_TOXIC_VETO": "Toxic Flow Veto (S02 ∧ Adverse Taker Vol == 0 ∧ No Adverse Run)",
    "S05_DEPLETION_BREAKOUT": "Symmetric Queue Depletion Breakout (OFI ∧ Opponent Depletion Vel >= 0.20 ∧ Taker Delta > 0)",
    "S06_MICRO_DEV_FLOW": "Micro-Dev Dislocation + Flow (micro_dev_aligned >= 0.25 ∧ taker_ratio >= 0.25 ∧ OFI)",
    "S07_REFILL_DOMINANCE": "Own-Side Refill Dominance (S02 ∧ own_refill_ratio >= 0.60 ∧ taker_delta > 0)",
    "S08_STRICT_TRIPLE_LOCK": "Strict Triple-Lock High Precision (wobi >= 0.25 ∧ ofi >= 0.05 ∧ taker_ratio >= 0.40 ∧ adverse_taker < 0.005)",
    "S09_MOMENTUM_RUN": "Taker Run Momentum (Taker Run >= 2 ∧ taker_delta > 0 ∧ OFI > 0)",
    "S10_SPREAD_SCALPER": "Wide Spread Scalper (spread >= 1.5bp ∧ S02 ∧ cancel_spread_aligned > 0 ∧ taker_delta >= 0)",
    "S11_CVD_SLOPE_ALIGNED": "CVD Multi-Horizon Alignment (taker_delta_2s > 0 ∧ taker_delta_5s > 0 ∧ S02)",
    "S12_DIVERGENCE_BREAKOUT": "Trap/Divergence Breakout (OFI > 0 ∧ taker_ratio >= 0.45 ∧ depletion_vel_opp >= 0.20)",
}


def evaluate_features(
    set_id: str,
    side: str,
    ofi: float,
    wobi: float,
    micro_dev: float,
    spread_bp: float,
    depletion_vel_opp: float,
    taker_delta_2s: float,
    taker_delta_5s: float,
    taker_ratio_2s: float,
    adverse_taker_2s: float,
    taker_run_count: int,
    taker_run_side: str,
    cancel_rate_total: float,
    refill_rate_total: float,
    own_refill_ratio: float,
    cancel_spread_aligned: float,
    imbalance_top8: float,
) -> bool:
    """Evaluate whether candidate feature set triggers entry for given side."""
    sign = 1.0 if side == "BUY" else -1.0
    wobi_aln = wobi * sign
    ofi_aln = ofi * sign
    micro_aln = micro_dev * sign
    td_aln = taker_delta_2s * sign
    tr_aln = taker_ratio_2s * sign
    imb_aln = imbalance_top8 * sign

    # Base S01: OFI aligned
    if set_id == "S01_OFI_CORE":
        return ofi_aln > 0.0

    # Base S02: WOBI + OFI
    if set_id == "S02_WOBI_OFI":
        return ofi_aln > 0.0 and wobi_aln >= 0.20

    # S03: S02 + Taker Delta
    if set_id == "S03_WOBI_OFI_TAKER":
        return ofi_aln > 0.0 and wobi_aln >= 0.20 and td_aln > 0.0

    # S04: Toxic Flow Veto (No adverse taker volume and no adverse run)
    if set_id == "S04_TOXIC_VETO":
        adverse_run = (taker_run_side != side and taker_run_count >= 2)
        return (
            ofi_aln > 0.0
            and wobi_aln >= 0.20
            and adverse_taker_2s <= 0.001
            and not adverse_run
        )

    # S05: Symmetric Queue Depletion Breakout (Opponent wall eroding + taker delta)
    if set_id == "S05_DEPLETION_BREAKOUT":
        return (
            ofi_aln > 0.0
            and depletion_vel_opp >= 0.20
            and td_aln > 0.0
        )

    # S06: Micro-Dev Dislocation + Flow
    if set_id == "S06_MICRO_DEV_FLOW":
        return (
            ofi_aln > 0.0
            and micro_aln >= 0.25
            and tr_aln >= 0.25
        )

    # S07: Own-Side Refill Dominance
    if set_id == "S07_REFILL_DOMINANCE":
        return (
            ofi_aln > 0.0
            and wobi_aln >= 0.20
            and own_refill_ratio >= 0.60
            and td_aln > 0.0
        )

    # S08: Strict Triple Lock High Precision
    if set_id == "S08_STRICT_TRIPLE_LOCK":
        return (
            ofi_aln >= 0.05
            and wobi_aln >= 0.25
            and tr_aln >= 0.40
            and adverse_taker_2s <= 0.005
        )

    # S09: Momentum Run
    if set_id == "S09_MOMENTUM_RUN":
        return (
            ofi_aln > 0.0
            and td_aln > 0.0
            and taker_run_side == side
            and taker_run_count >= 2
        )

    # S10: Spread Scalper
    if set_id == "S10_SPREAD_SCALPER":
        return (
            spread_bp >= 1.5
            and ofi_aln > 0.0
            and wobi_aln >= 0.20
            and cancel_spread_aligned > 0.0
            and td_aln >= 0.0
        )

    # S11: CVD Slope Aligned
    if set_id == "S11_CVD_SLOPE_ALIGNED":
        td5_aln = taker_delta_5s * sign
        return (
            ofi_aln > 0.0
            and wobi_aln >= 0.20
            and td_aln > 0.0
            and td5_aln > 0.0
        )

    # S12: Trap/Divergence Breakout
    if set_id == "S12_DIVERGENCE_BREAKOUT":
        return (
            ofi_aln > 0.0
            and tr_aln >= 0.45
            and depletion_vel_opp >= 0.20
        )

    return False


def allowed_sides(dir_id: str) -> List[str]:
    if dir_id == "D1":
        return ["BUY"]
    if dir_id == "D3":
        return ["SELL"]
    return ["BUY", "SELL"]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--dates",
        default="2026-11-10,2026-11-11",
        help="comma dates under data/market_feeder/raw/date=",
    )
    ap.add_argument("--min-dt-ms", type=int, default=250, help="sample board every N ms")
    ap.add_argument(
        "--out",
        default=str(AG / "data/mm_research/ms1_wobi_live/entry_signal_matrix_bt.json"),
    )
    args = ap.parse_args()
    dates = [d.strip() for d in args.dates.split(",") if d.strip()]
    raw_root = AG / "data" / "market_feeder" / "raw"

    # Preload public executions window
    t0 = int(datetime.fromisoformat(f"{dates[0]}T00:00:00+09:00").timestamp() * 1000)
    t1 = int(
        (
            datetime.fromisoformat(f"{dates[-1]}T00:00:00+09:00") + timedelta(days=1)
        ).timestamp()
        * 1000
    )
    exec_q: Deque[Tuple[int, str, float]] = deque()
    exec_path = AG / "data" / "market_feeder" / "executions.jsonl"
    if exec_path.exists():
        print(f"LOAD execs {exec_path} window=[{t0},{t1})", flush=True)
        with exec_path.open("r", encoding="utf-8", errors="replace") as ef:
            for line in ef:
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                w = int(o.get("wall_ms") or 0)
                if w < t0:
                    continue
                if w >= t1:
                    break
                for r in o.get("rows") or []:
                    side = str(r.get("side") or "").upper()
                    sz = float(r.get("size") or 0.0)
                    if side in ("BUY", "SELL") and sz > 0:
                        exec_q.append((w, side, sz))
        print(f"exec_events={len(exec_q)}", flush=True)

    engine = WOBIDirectionalEngine3(depth_k=6, lambda_decay=0.5, alpha=1.0, beta=0.5, gamma=0.3)
    bids: Dict[float, float] = {}
    asks: Dict[float, float] = {}
    prev_bids: Optional[Dict[float, float]] = None
    prev_asks: Optional[Dict[float, float]] = None
    last_sample_ms = 0
    mid_hist: Deque[Tuple[float, float]] = deque()  # (t_sec, mid)
    pending: List[Pending] = []
    cells: Dict[str, CellStats] = defaultdict(CellStats)

    # Multi-horizon taker tracking
    recent_execs: Deque[Tuple[float, str, float]] = deque()  # (t_sec, side, sz)
    last_exec_side = ""
    taker_run_count = 0

    # Symmetric Wall Depletion tracking
    prev_bid_wall_vol = 0.0
    prev_ask_wall_vol = 0.0
    last_wall_t = 0.0

    snaps = 0
    fires = 0

    def drain_execs(wall_ms: int) -> None:
        nonlocal last_exec_side, taker_run_count
        now_sec = wall_ms / 1000.0
        while exec_q and exec_q[0][0] <= wall_ms:
            _w, side, sz = exec_q.popleft()
            recent_execs.append((now_sec, side, sz))
            if side == last_exec_side:
                taker_run_count += 1
            else:
                last_exec_side = side
                taker_run_count = 1

    def prune_execs(now_sec: float) -> None:
        while recent_execs and now_sec - recent_execs[0][0] > 6.0:
            recent_execs.popleft()

    def settle(now: float) -> None:
        nonlocal pending
        keep: List[Pending] = []
        for p in pending:
            age = now - p.t0
            if age < 3.0:
                keep.append(p)
                continue

            # Find mid prices at horizons
            def mid_at(dt: float) -> Optional[float]:
                target = p.t0 + dt
                best = None
                best_d = 1e9
                for t, m in mid_hist:
                    d = abs(t - target)
                    if d < best_d:
                        best_d = d
                        best = m
                if best is None or best_d > 0.35:
                    return None
                return best

            m05 = mid_at(0.5)
            m1 = mid_at(1.0)
            m3 = mid_at(3.0)
            if m1 is None:
                continue

            sign = 1.0 if p.side == "BUY" else -1.0
            mk05 = sign * (m05 - p.entry) / p.entry * 1e4 if m05 else 0.0
            mk1 = sign * (m1 - p.entry) / p.entry * 1e4
            mk3 = sign * (m3 - p.entry) / p.entry * 1e4 if m3 else 0.0

            # Excursions within 1s window
            target_1s = p.t0 + 1.0
            mids_1s = [m for t, m in mid_hist if p.t0 <= t <= target_1s]
            if mids_1s:
                returns_1s = [sign * (m - p.entry) / p.entry * 1e4 for m in mids_1s]
                mfe1 = max(max(returns_1s), 0.0)
                mae1 = max(-min(returns_1s), 0.0)
            else:
                mfe1 = max(mk1, 0.0)
                mae1 = max(-mk1, 0.0)

            key = f"{p.dir_id}x{p.set_id}"
            c = cells[key]
            c.n += 1
            c.sum_mk05 += mk05
            c.sum_mk1 += mk1
            c.sum_mk3 += mk3
            c.sum_mk1_sq += (mk1 ** 2)
            c.sum_mae1 += mae1
            c.sum_mfe1 += mfe1
            if mk1 > 0:
                c.wins_mk1 += 1

        pending = keep

    for date in dates:
        path = raw_root / f"date={date}" / "raw.jsonl"
        if not path.exists():
            print(f"MISS {path}", file=sys.stderr)
            continue
        print(f"READ {path}", flush=True)
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                wall_ms = int(o.get("recv_wall_ms") or 0)
                if wall_ms <= 0:
                    continue
                payload = o.get("payload")
                if not isinstance(payload, dict):
                    continue
                kind = str(o.get("kind") or "")
                pl_bids = payload.get("bids") or []
                pl_asks = payload.get("asks") or []
                if not pl_bids and not pl_asks and kind != "snapshot":
                    continue
                if kind == "snapshot":
                    bids = {}
                    asks = {}
                _book_apply(bids, pl_bids, "bid")
                _book_apply(asks, pl_asks, "ask")

                if last_sample_ms and wall_ms - last_sample_ms < args.min_dt_ms:
                    continue
                last_sample_ms = wall_ms
                now = wall_ms / 1000.0
                drain_execs(wall_ms)
                prune_execs(now)

                tb = _top(bids, "bid")
                ta = _top(asks, "ask")
                if not tb or not ta:
                    continue
                bb, ba = float(tb[0]["price"]), float(ta[0]["price"])
                if bb <= 0 or ba <= 0 or ba <= bb:
                    continue
                mid = 0.5 * (bb + ba)
                spread_bp = (ba - bb) / bb * 1e4
                mid_hist.append((now, mid))
                while mid_hist and now - mid_hist[0][0] > 10.0:
                    mid_hist.popleft()

                eng = engine.update_and_evaluate(tb, ta, bb, ba, now=now) or {}
                ofi = float(eng.get("recent_ofi") or 0.0)
                wobi = float(eng.get("wobi") or 0.0)
                micro_dev = float(eng.get("micro_dev_bp") or eng.get("norm_disloc") or 0.0)

                # Symmetric wall depletion calculation (Top 3 levels)
                top_b_vol = sum(x["size"] for x in tb[:3])
                top_a_vol = sum(x["size"] for x in ta[:3])
                dt_wall = (now - last_wall_t) if last_wall_t > 0 else 0.0
                if dt_wall > 0 and dt_wall < 1.0:
                    bid_depletion = max(0.0, (prev_bid_wall_vol - top_b_vol) / (prev_bid_wall_vol + 1e-6) / dt_wall) if prev_bid_wall_vol > 0 else 0.0
                    ask_depletion = max(0.0, (prev_ask_wall_vol - top_a_vol) / (prev_ask_wall_vol + 1e-6) / dt_wall) if prev_ask_wall_vol > 0 else 0.0
                else:
                    bid_depletion = 0.0
                    ask_depletion = 0.0
                prev_bid_wall_vol = top_b_vol
                prev_ask_wall_vol = top_a_vol
                last_wall_t = now

                # Cancel and refill rates
                curr_b = {float(x["price"]): float(x["size"]) for x in tb}
                curr_a = {float(x["price"]): float(x["size"]) for x in ta}
                if prev_bids is None or prev_asks is None:
                    cancel_rate_total = refill_rate_total = 0.0
                    refill_bid = refill_ask = cancel_bid = cancel_ask = 0.0
                else:
                    cancel_bid, refill_bid = _side_flow(prev_bids, curr_b)
                    cancel_ask, refill_ask = _side_flow(prev_asks, curr_a)
                    denom = cancel_bid + cancel_ask + refill_bid + refill_ask + 1e-12
                    cancel_rate_total = (cancel_bid + cancel_ask) / denom
                    refill_rate_total = (refill_bid + refill_ask) / denom
                prev_bids, prev_asks = curr_b, curr_a

                # Top 8 depth imbalance
                tot_b_sz = sum(curr_b.values())
                tot_a_sz = sum(curr_a.values())
                imbalance_top8 = (tot_b_sz - tot_a_sz) / (tot_b_sz + tot_a_sz + 1e-12)

                # Multi-window Taker aggregates
                tb_2s = sum(sz for t, s, sz in recent_execs if now - t <= 2.0 and s == "BUY")
                ta_2s = sum(sz for t, s, sz in recent_execs if now - t <= 2.0 and s == "SELL")
                td_2s = tb_2s - ta_2s
                tr_2s = td_2s / (tb_2s + ta_2s + 1e-6)

                tb_5s = sum(sz for t, s, sz in recent_execs if now - t <= 5.0 and s == "BUY")
                ta_5s = sum(sz for t, s, sz in recent_execs if now - t <= 5.0 and s == "SELL")
                td_5s = tb_5s - ta_5s

                snaps += 1
                settle(now)

                # Iterate directional configurations and feature sets
                for dir_id in ("D1", "D2", "D3"):
                    for side in allowed_sides(dir_id):
                        entry = bb if side == "BUY" else ba
                        # Opponent depletion: for BUY, opponent is ASK; for SELL, opponent is BID
                        depletion_opp = ask_depletion if side == "BUY" else bid_depletion
                        adverse_taker = ta_2s if side == "BUY" else tb_2s
                        own_refill = refill_bid if side == "BUY" else refill_ask
                        opp_refill = refill_ask if side == "BUY" else refill_bid
                        own_rf_ratio = own_refill / (own_refill + opp_refill + 1e-12)
                        c_spread = (cancel_ask - cancel_bid) if side == "BUY" else (cancel_bid - cancel_ask)

                        for set_id in FEATURE_SET_DESCRIPTIONS.keys():
                            ok = evaluate_features(
                                set_id=set_id,
                                side=side,
                                ofi=ofi,
                                wobi=wobi,
                                micro_dev=micro_dev,
                                spread_bp=spread_bp,
                                depletion_vel_opp=depletion_opp,
                                taker_delta_2s=td_2s,
                                taker_delta_5s=td_5s,
                                taker_ratio_2s=tr_2s,
                                adverse_taker_2s=adverse_taker,
                                taker_run_count=taker_run_count,
                                taker_run_side=last_exec_side,
                                cancel_rate_total=cancel_rate_total,
                                refill_rate_total=refill_rate_total,
                                own_refill_ratio=own_rf_ratio,
                                cancel_spread_aligned=c_spread,
                                imbalance_top8=imbalance_top8,
                            )
                            if not ok:
                                continue

                            # 1.0s cooldown per cell per side
                            if any(
                                p.dir_id == dir_id and p.set_id == set_id and p.side == side and now - p.t0 < 1.0
                                for p in pending
                            ):
                                continue

                            pending.append(
                                Pending(
                                    side=side,
                                    set_id=set_id,
                                    dir_id=dir_id,
                                    t0=now,
                                    entry=entry,
                                    mid0=mid,
                                )
                            )
                            fires += 1

        if mid_hist:
            settle(mid_hist[-1][0] + 4.0)

    # Compile results
    results_by_dir: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    all_rows = []

    for dir_id in ("D1", "D2", "D3"):
        for set_id, desc in FEATURE_SET_DESCRIPTIONS.items():
            key = f"{dir_id}x{set_id}"
            stats = cells[key].summary()
            row = {
                "cell": key,
                "dir": dir_id,
                "set_id": set_id,
                "desc": desc,
                **stats,
            }
            results_by_dir[dir_id].append(row)
            all_rows.append(row)

    # Compute TOP 3 for each direction
    top3_by_dir: Dict[str, List[Dict[str, Any]]] = {}
    for dir_id in ("D1", "D2", "D3"):
        candidates = [
            r for r in results_by_dir[dir_id]
            if r["judge"] == "OK" and r["ev_mk1s"] is not None
        ]
        # Rank by ev_mk1s desc, then by sharpe_1s desc
        ranked = sorted(
            candidates,
            key=lambda r: (float(r["ev_mk1s"]), float(r["sharpe_1s"] or 0.0)),
            reverse=True,
        )
        top3_by_dir[dir_id] = ranked[:3]

    out = {
        "dates": dates,
        "min_dt_ms": args.min_dt_ms,
        "snaps": snaps,
        "fires": fires,
        "descriptions": FEATURE_SET_DESCRIPTIONS,
        "top3_by_mode": {
            "BUY_only_D1": top3_by_dir["D1"],
            "SELL_BUY_D2": top3_by_dir["D2"],
            "SELL_only_D3": top3_by_dir["D3"],
        },
        "all_cells": all_rows,
        "economic_pass": False,
    }

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"WROTE {out_path}", flush=True)

    # Output concise terminal summary
    for dir_name, dir_id in [("BUY-only (D1)", "D1"), ("SELL-BUY (D2)", "D2"), ("SELL-only (D3)", "D3")]:
        print(f"\n==================== {dir_name} TOP 3 ====================")
        for i, row in enumerate(top3_by_dir[dir_id], 1):
            print(
                f"#{i} [{row['set_id']}] {row['desc']}\n"
                f"    n={row['n']} | EV_mk1s={row['ev_mk1s']:+.4f}bp | EV_mk05={row['ev_mk05']:+.4f}bp | "
                f"EV_mk3s={row['ev_mk3s']:+.4f}bp | WinRate={row['wr_mk1s']}% | Sharpe={row['sharpe_1s']:.3f}"
            )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
