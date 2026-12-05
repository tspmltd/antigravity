#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Inlet Microstructure Stability Gate BT on M2 + Model D.

As-of join: board_ts < entry_ts only (causal).
Primary board: data/feature_lake (queue_depletion_rate_bid/ask, book_replenish_ratio,
cancel_velocity_qty_1s). Gap-fill: data/parquet/orderbook_micro derived tip depletion.
WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False.
DuckDB: threads=1 memory_limit=512MB. Offline only.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from bisect import bisect_left
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Sequence, Tuple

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
FEATURE_LAKE = ROOT / "data" / "feature_lake"
ORDERBOOK_MICRO = ROOT / "data" / "parquet" / "orderbook_micro"
OBS_PATH = ROOT / "data" / "audit" / "entry_ev_observations.jsonl"
OUT_JSON = ROOT / "data" / "audit" / "inlet_stability_gate_bt.json"
W_M2 = 0.80
W_MD = 1.00
PASS_RATE_MIN = 50.0
TIER3_WINDOW = 100
TIER3_TAIL_Q = 0.75  # reject top 25% depletion / bottom 25% replenish
CANCEL_MAX = 1.5
IS_FRAC = 0.60


@dataclass
class BoardSnap:
    """Side-symmetric board snapshot (strict past candidate)."""

    ts: float
    queue_depletion_rate_bid: float
    queue_depletion_rate_ask: float
    book_replenish_ratio: float
    cancel_velocity_qty_1s: float
    source: str = "feature_lake"


@dataclass
class JoinedTrade:
    source: str
    side: str
    entry_ts: float
    exit_ts: float
    pnl_bp: float
    strategy_id: str
    board_ts: Optional[float]
    queue_depletion_rate_side: Optional[float]
    book_replenish_ratio_side: Optional[float]
    cancel_velocity_qty_1s: Optional[float]
    board_source: Optional[str] = None

    @property
    def joined(self) -> bool:
        return self.board_ts is not None


def _fmt_ts(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts), JST).isoformat()


def _duck() -> Any:
    import duckdb

    con = duckdb.connect()
    con.execute("SET threads TO 1")
    con.execute("SET memory_limit = '512MB'")
    return con


def load_feature_lake_snaps(
    t_min: float, t_max: float, path: Path = FEATURE_LAKE
) -> List[BoardSnap]:
    if not path.exists():
        return []
    con = _duck()
    try:
        rows = con.execute(
            f"""
            SELECT t_sec,
                   COALESCE(queue_depletion_rate_bid, 0.0),
                   COALESCE(queue_depletion_rate_ask, 0.0),
                   COALESCE(book_replenish_ratio, 0.0),
                   COALESCE(cancel_velocity_qty_1s, 0.0)
            FROM read_parquet('{path}/**/*.parquet')
            WHERE t_sec IS NOT NULL
              AND t_sec >= {float(t_min) - 120.0}
              AND t_sec < {float(t_max) + 1.0}
            ORDER BY t_sec
            """
        ).fetchall()
    finally:
        con.close()
    return [
        BoardSnap(
            ts=float(r[0]),
            queue_depletion_rate_bid=float(r[1]),
            queue_depletion_rate_ask=float(r[2]),
            book_replenish_ratio=float(r[3]),
            cancel_velocity_qty_1s=float(r[4]),
            source="feature_lake",
        )
        for r in rows
    ]


def load_orderbook_micro_snaps(
    dates: Sequence[str],
    t_min: float,
    t_max: float,
    path: Path = ORDERBOOK_MICRO,
) -> List[BoardSnap]:
    """Derive tip-queue depletion + refill/cancel proxies; 1s downsample."""
    snaps: List[BoardSnap] = []
    if not path.exists():
        return snaps
    con = _duck()
    try:
        for d in sorted(set(dates)):
            day = path / f"date={d}"
            if not day.exists():
                continue
            glob = str(day / "*.parquet")
            try:
                rows = con.execute(
                    f"""
                    WITH raw AS (
                      SELECT timestamp / 1000.0 AS t_sec,
                             bid_depth_1, ask_depth_1, cancel_rate, refill_rate
                      FROM read_parquet('{glob}', hive_partitioning=false)
                      WHERE timestamp IS NOT NULL
                        AND timestamp / 1000.0 >= {float(t_min) - 120.0}
                        AND timestamp / 1000.0 < {float(t_max) + 1.0}
                    ),
                    ds AS (
                      SELECT floor(t_sec) AS t_sec,
                             arg_max(bid_depth_1, t_sec) AS bid_depth_1,
                             arg_max(ask_depth_1, t_sec) AS ask_depth_1,
                             arg_max(cancel_rate, t_sec) AS cancel_rate,
                             arg_max(refill_rate, t_sec) AS refill_rate
                      FROM raw
                      GROUP BY 1
                    ),
                    feat AS (
                      SELECT t_sec,
                        (lag(bid_depth_1) OVER (ORDER BY t_sec) - bid_depth_1)
                          / greatest(t_sec - lag(t_sec) OVER (ORDER BY t_sec), 1e-6)
                          AS q_bid,
                        (lag(ask_depth_1) OVER (ORDER BY t_sec) - ask_depth_1)
                          / greatest(t_sec - lag(t_sec) OVER (ORDER BY t_sec), 1e-6)
                          AS q_ask,
                        COALESCE(refill_rate, 0.0) AS book_replenish_ratio,
                        COALESCE(cancel_rate, 0.0) AS cancel_velocity_qty_1s
                      FROM ds
                    )
                    SELECT t_sec, q_bid, q_ask, book_replenish_ratio, cancel_velocity_qty_1s
                    FROM feat
                    WHERE q_bid IS NOT NULL AND q_ask IS NOT NULL
                    ORDER BY t_sec
                    """
                ).fetchall()
            except Exception as exc:
                print(f"[inlet] orderbook skip date={d} err={type(exc).__name__}", flush=True)
                continue
            for r in rows:
                snaps.append(
                    BoardSnap(
                        ts=float(r[0]),
                        queue_depletion_rate_bid=float(r[1] or 0.0),
                        queue_depletion_rate_ask=float(r[2] or 0.0),
                        book_replenish_ratio=float(r[3] or 0.0),
                        cancel_velocity_qty_1s=float(r[4] or 0.0),
                        source="orderbook_micro",
                    )
                )
    finally:
        con.close()
    snaps.sort(key=lambda s: s.ts)
    return snaps


def merge_board_index(
    primary: Sequence[BoardSnap], fill: Sequence[BoardSnap]
) -> Tuple[List[float], List[BoardSnap]]:
    """Prefer feature_lake; fill gaps from orderbook_micro (no duplicate ts)."""
    by_ts: Dict[float, BoardSnap] = {}
    for s in fill:
        by_ts[float(s.ts)] = s
    for s in primary:
        by_ts[float(s.ts)] = s  # primary wins
    ts_sorted = sorted(by_ts.keys())
    return ts_sorted, [by_ts[t] for t in ts_sorted]


def asof_join(
    entry_ts: float,
    side: str,
    ts_list: Sequence[float],
    snaps: Sequence[BoardSnap],
) -> Optional[Tuple[BoardSnap, float, float, float]]:
    """Latest board with board_ts < entry_ts; return snap + side-local metrics."""
    if not ts_list:
        return None
    i = bisect_left(ts_list, float(entry_ts)) - 1
    if i < 0:
        return None
    snap = snaps[i]
    assert snap.ts < float(entry_ts), "ASOF_LEAK"
    side_u = str(side).upper()
    if side_u in ("BUY", "LONG", "B"):
        q = float(snap.queue_depletion_rate_bid)
    else:
        q = float(snap.queue_depletion_rate_ask)
    return snap, q, float(snap.book_replenish_ratio), float(snap.cancel_velocity_qty_1s)


def join_events(
    events: Sequence[Any],
    ts_list: Sequence[float],
    snaps: Sequence[BoardSnap],
) -> List[JoinedTrade]:
    out: List[JoinedTrade] = []
    for e in events:
        hit = asof_join(float(e.entry_ts), e.side, ts_list, snaps)
        if hit is None:
            out.append(
                JoinedTrade(
                    source=e.source,
                    side=e.side,
                    entry_ts=float(e.entry_ts),
                    exit_ts=float(e.exit_ts),
                    pnl_bp=float(e.pnl_bp),
                    strategy_id=str(getattr(e, "strategy_id", "")),
                    board_ts=None,
                    queue_depletion_rate_side=None,
                    book_replenish_ratio_side=None,
                    cancel_velocity_qty_1s=None,
                    board_source=None,
                )
            )
            continue
        snap, q, rep, cv = hit
        out.append(
            JoinedTrade(
                source=e.source,
                side=e.side,
                entry_ts=float(e.entry_ts),
                exit_ts=float(e.exit_ts),
                pnl_bp=float(e.pnl_bp),
                strategy_id=str(getattr(e, "strategy_id", "")),
                board_ts=float(snap.ts),
                queue_depletion_rate_side=float(q),
                book_replenish_ratio_side=float(rep),
                cancel_velocity_qty_1s=float(cv),
                board_source=snap.source,
            )
        )
    return out


def tier0_pass(_t: JoinedTrade, _hist: Deque[JoinedTrade]) -> bool:
    return True


def tier1_pass(t: JoinedTrade, _hist: Deque[JoinedTrade]) -> bool:
    if not t.joined:
        return False
    return (
        float(t.queue_depletion_rate_side) <= 0.0
        and float(t.book_replenish_ratio_side) >= 0.0
    )


def tier2_pass(t: JoinedTrade, _hist: Deque[JoinedTrade]) -> bool:
    if not tier1_pass(t, _hist):
        return False
    return float(t.cancel_velocity_qty_1s) <= CANCEL_MAX


def tier3_pass(t: JoinedTrade, hist: Deque[JoinedTrade]) -> bool:
    if not t.joined:
        return False
    past = [h for h in hist if h.joined]
    if len(past) < 20:
        return tier1_pass(t, hist)
    deps = np.asarray([float(h.queue_depletion_rate_side) for h in past], dtype=np.float64)
    reps = np.asarray([float(h.book_replenish_ratio_side) for h in past], dtype=np.float64)
    dep_hi = float(np.quantile(deps, TIER3_TAIL_Q))
    rep_lo = float(np.quantile(reps, 1.0 - TIER3_TAIL_Q))
    if float(t.queue_depletion_rate_side) > dep_hi:
        return False
    if float(t.book_replenish_ratio_side) < rep_lo:
        return False
    return True


TIER_FNS = {
    0: tier0_pass,
    1: tier1_pass,
    2: tier2_pass,
    3: tier3_pass,
}


def metrics(pnls: Sequence[float], *, attempted: int, passed: int) -> Dict[str, Any]:
    arr = np.asarray([float(x) for x in pnls], dtype=np.float64)
    n = int(arr.size)
    pass_rate = (100.0 * passed / attempted) if attempted > 0 else 0.0
    if n == 0:
        return {
            "Trades_N": 0,
            "Attempted_N": attempted,
            "Pass_Rate_pct": round(pass_rate, 4),
            "Total_Net_bp": 0.0,
            "WinRate_pct": 0.0,
            "PF": None,
            "Max_DD_bp": 0.0,
            "Calmar": None,
        }
    total = float(arr.sum())
    wins = int((arr > 0).sum())
    gp = float(arr[arr > 0].sum())
    gl = float((-arr[arr < 0]).sum())
    pf = (gp / gl) if gl > 0 else (float("inf") if gp > 0 else None)
    eq = np.cumsum(arr)
    peak = np.maximum.accumulate(eq)
    dd = float((eq - peak).min())
    calmar = (total / abs(dd)) if abs(dd) > 1e-12 else None
    return {
        "Trades_N": n,
        "Attempted_N": attempted,
        "Pass_Rate_pct": round(pass_rate, 4),
        "Total_Net_bp": round(total, 6),
        "WinRate_pct": round(100.0 * wins / n, 4),
        "PF": (None if pf is None or math.isinf(pf) else round(pf, 6)),
        "Max_DD_bp": round(dd, 6),
        "Calmar": (None if calmar is None else round(calmar, 6)),
    }


def apply_tier(
    trades: Sequence[JoinedTrade], tier: int
) -> Tuple[Dict[str, Any], List[JoinedTrade]]:
    fn = TIER_FNS[tier]
    hist: Deque[JoinedTrade] = deque(maxlen=TIER3_WINDOW)
    kept: List[JoinedTrade] = []
    ordered = sorted(trades, key=lambda t: (t.entry_ts, t.exit_ts, t.source))
    for t in ordered:
        ok = fn(t, hist)
        hist.append(t)
        if ok:
            kept.append(t)
    m = metrics([t.pnl_bp for t in kept], attempted=len(trades), passed=len(kept))
    m["tier"] = tier
    return m, kept


def verdict(m: Dict[str, Any], base: Dict[str, Any]) -> str:
    pr = float(m.get("Pass_Rate_pct") or 0.0)
    if pr < PASS_RATE_MIN and int(m.get("tier") or 0) > 0:
        return "FAIL_PASS_RATE"
    pf = m.get("PF")
    bpf = base.get("PF")
    cal = m.get("Calmar")
    bcal = base.get("Calmar")
    pf_ok = pf is not None and bpf is not None and float(pf) > float(bpf)
    cal_ok = cal is not None and bcal is not None and float(cal) >= float(bcal)
    if int(m.get("tier") or 0) == 0:
        return "BASELINE"
    if pf_ok and cal_ok and pr >= PASS_RATE_MIN:
        return "PASS"
    return "FAIL_SHADOW_ONLY"


def weighted_merge(
    m2: Sequence[JoinedTrade],
    md: Sequence[JoinedTrade],
    w_m2: float = W_M2,
    w_md: float = W_MD,
) -> List[JoinedTrade]:
    from scripts.research.backtest_m2_plus_model_d import Event

    evs: List[Any] = []
    for t in m2:
        evs.append(
            Event("M2", t.side, t.entry_ts, t.exit_ts, t.pnl_bp * w_m2, t.strategy_id)
        )
    for t in md:
        evs.append(
            Event(
                "MODEL_D",
                t.side,
                t.entry_ts,
                t.exit_ts,
                t.pnl_bp * w_md,
                t.strategy_id,
            )
        )
    ordered = sorted(evs, key=lambda e: (e.entry_ts, e.exit_ts, e.source))
    open_pos: List[Any] = []
    credit = 0.0
    credit_unit = 1.0 * min(w_m2, w_md)
    out_e: List[Any] = []
    for e in ordered:
        open_pos = [p for p in open_pos if p.exit_ts > e.entry_ts]
        for p in open_pos:
            if p.source != e.source and p.sign != e.sign:
                if min(p.exit_ts, e.exit_ts) > max(p.entry_ts, e.entry_ts):
                    credit += credit_unit
        open_pos.append(e)
        out_e.append(e)
    if credit > 0 and out_e:
        out_e[-1].pnl_bp = float(out_e[-1].pnl_bp) + credit
    return [
        JoinedTrade(
            source=e.source,
            side=e.side,
            entry_ts=e.entry_ts,
            exit_ts=e.exit_ts,
            pnl_bp=e.pnl_bp,
            strategy_id=e.strategy_id,
            board_ts=0.0,
            queue_depletion_rate_side=0.0,
            book_replenish_ratio_side=0.0,
            cancel_velocity_qty_1s=0.0,
        )
        for e in out_e
    ]


def eval_ladder(trades: Sequence[JoinedTrade], label: str) -> Dict[str, Any]:
    tiers = {}
    base = None
    for tier in range(0, 4):
        m, _kept = apply_tier(trades, tier)
        if tier == 0:
            base = m
        m["Verdict"] = verdict(m, base or m)
        tiers[f"Tier{tier}"] = m
    return {"label": label, "n_input": len(trades), "tiers": tiers}


def coverage(trades: Sequence[JoinedTrade]) -> Dict[str, Any]:
    n = len(trades)
    j = sum(1 for t in trades if t.joined)
    by_src: Dict[str, int] = {}
    for t in trades:
        if t.joined:
            by_src[str(t.board_source)] = by_src.get(str(t.board_source), 0) + 1
    return {
        "N": n,
        "joined_n": j,
        "join_rate_pct": round(100.0 * j / n, 4) if n else 0.0,
        "by_board_source": by_src,
    }


def time_split(
    trades: Sequence[JoinedTrade], frac: float = IS_FRAC
) -> Tuple[List[JoinedTrade], List[JoinedTrade], float]:
    ordered = sorted(trades, key=lambda t: t.entry_ts)
    if not ordered:
        return [], [], 0.0
    cut_i = max(1, min(len(ordered) - 1, int(math.floor(len(ordered) * frac))))
    cut = ordered[cut_i].entry_ts
    is_ = [t for t in ordered if t.entry_ts < cut]
    oos = [t for t in ordered if t.entry_ts >= cut]
    return is_, oos, cut


def print_ladder(block: Dict[str, Any]) -> None:
    n = block.get("n_input", "?")
    print(f"[inlet] === {block['label']} n={n} ===", flush=True)
    for k, m in block["tiers"].items():
        print(
            f"[inlet] {k} N={m['Trades_N']} Pass={m['Pass_Rate_pct']:.1f}% "
            f"Net={m['Total_Net_bp']:+.3f} WR={m['WinRate_pct']:.1f}% "
            f"PF={m['PF']} MaxDD={m['Max_DD_bp']:+.3f} Calmar={m['Calmar']} "
            f"Verdict={m['Verdict']}",
            flush=True,
        )


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Inlet stability gate BT")
    ap.add_argument("--out", type=Path, default=OUT_JSON)
    args = ap.parse_args(argv)

    print(
        f"[inlet] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )
    _ = _duck()  # resource lock touch

    from scripts.research.backtest_m2_plus_model_d import (
        evaluate_m2_portfolio,
        evaluate_model_d_events,
    )

    m2_raw = evaluate_m2_portfolio()
    md_raw, md_meta = evaluate_model_d_events()
    print(f"[inlet] raw M2_N={len(m2_raw)} MODEL_D_N={len(md_raw)}", flush=True)

    all_e = list(m2_raw) + list(md_raw)
    t_min = min(float(e.entry_ts) for e in all_e)
    t_max = max(float(e.entry_ts) for e in all_e)
    dates = sorted(
        {
            datetime.fromtimestamp(float(e.entry_ts), JST).strftime("%Y-%m-%d")
            for e in all_e
        }
    )
    print(f"[inlet] window=[{_fmt_ts(t_min)} .. {_fmt_ts(t_max)}] dates={dates}", flush=True)

    fl = load_feature_lake_snaps(t_min, t_max)
    print(f"[inlet] feature_lake snaps={len(fl)}", flush=True)
    ob = load_orderbook_micro_snaps(dates, t_min, t_max)
    print(f"[inlet] orderbook_micro snaps={len(ob)}", flush=True)
    ts_list, snaps = merge_board_index(fl, ob)
    print(f"[inlet] merged board snaps={len(snaps)}", flush=True)

    m2 = join_events(m2_raw, ts_list, snaps)
    md = join_events(md_raw, ts_list, snaps)
    cov_m2 = coverage(m2)
    cov_md = coverage(md)
    print(f"[inlet] coverage M2={cov_m2} MODEL_D={cov_md}", flush=True)

    r_m2 = eval_ladder(m2, "M2_ONLY")
    r_md = eval_ladder(md, "MODEL_D_ONLY")
    print_ladder(r_m2)
    print_ladder(r_md)

    port_all: Dict[str, Any] = {
        "label": "PORT_M2_0.80_MD_1.00_ALL",
        "n_input": len(m2) + len(md),
        "tiers": {},
    }
    base_port = None
    for tier in range(0, 4):
        _, m2k = apply_tier(m2, tier)
        _, mdk = apply_tier(md, tier)
        merged = weighted_merge(m2k, mdk, W_M2, W_MD)
        attempted = len(m2) + len(md)
        passed = len(m2k) + len(mdk)
        m = metrics([t.pnl_bp for t in merged], attempted=attempted, passed=passed)
        m["tier"] = tier
        m["w_M2"] = W_M2
        m["w_MD"] = W_MD
        if tier == 0:
            base_port = m
        m["Verdict"] = verdict(m, base_port or m)
        port_all["tiers"][f"Tier{tier}"] = m
    print_ladder(port_all)

    combined = sorted(list(m2) + list(md), key=lambda t: t.entry_ts)
    _is, _oos_all, cut = time_split(combined, IS_FRAC)
    oos_m2 = [t for t in m2 if t.entry_ts >= cut]
    oos_md = [t for t in md if t.entry_ts >= cut]
    port_oos: Dict[str, Any] = {
        "label": "PORT_M2_0.80_MD_1.00_OOS40",
        "n_input": len(oos_m2) + len(oos_md),
        "cut_ts_jst": _fmt_ts(cut),
        "tiers": {},
    }
    base_oos = None
    for tier in range(0, 4):
        _, m2k = apply_tier(oos_m2, tier)
        _, mdk = apply_tier(oos_md, tier)
        merged = weighted_merge(m2k, mdk, W_M2, W_MD)
        attempted = len(oos_m2) + len(oos_md)
        passed = len(m2k) + len(mdk)
        m = metrics([t.pnl_bp for t in merged], attempted=attempted, passed=passed)
        m["tier"] = tier
        if tier == 0:
            base_oos = m
        m["Verdict"] = verdict(m, base_oos or m)
        port_oos["tiers"][f"Tier{tier}"] = m
    print(
        f"[inlet] OOS cut={_fmt_ts(cut)} m2={len(oos_m2)} md={len(oos_md)}",
        flush=True,
    )
    print_ladder(port_oos)

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "sources": {
            "feature_lake": str(FEATURE_LAKE),
            "orderbook_micro": str(ORDERBOOK_MICRO),
            "obs_fallback_unused_primary": str(OBS_PATH),
            "model_d_meta": md_meta,
            "weights": {"w_M2": W_M2, "w_MD": W_MD},
            "board_snaps": {"feature_lake": len(fl), "orderbook_micro": len(ob), "merged": len(snaps)},
        },
        "coverage": {"M2": cov_m2, "MODEL_D": cov_md},
        "gate_defs": {
            "Tier0": "none",
            "Tier1": "queue_depletion_rate_side<=0 AND book_replenish_ratio_side>=0",
            "Tier2": "Tier1 AND cancel_velocity_qty_1s<=1.5",
            "Tier3": f"adaptive past{TIER3_WINDOW} reject top25% depletion OR bottom25% replenish",
            "asof": "board_ts < entry_ts; BUY->queue_depletion_rate_bid; SELL->queue_depletion_rate_ask",
            "pass_rate_min_pct": PASS_RATE_MIN,
        },
        "M2_ONLY": r_m2,
        "MODEL_D_ONLY": r_md,
        "PORT_ALL": port_all,
        "PORT_OOS40": port_oos,
        "notes": {"offline_only": True, "duckdb": "threads=1 memory_limit=512MB"},
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, args.out)
    print(f"[inlet] saved={args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
