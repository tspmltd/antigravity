#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""3-strategy TF portfolio BT: parallel vs overlap-cap + internal netting.

Strategies:
  TF_OVERHEAT_STALL_900, TF_BREAKOUT_FLOW_EV_900, TF_TAKER_TREND_VR20_IMB85_120
Offline only. Does not touch live services.
WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False.
DuckDB threads=1 memory_limit=512MB (unused unless parquet fallback).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import defaultdict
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
TF_LEDGER = ROOT / "data" / "mm_research" / "tf_dryrun" / "tf_dryrun_ledger.jsonl"
OUT_JSON = ROOT / "data" / "audit" / "portfolio_3strategies_bt.json"

STRAT_OVERHEAT = "TF_OVERHEAT_STALL_900"
STRAT_BREAKOUT = "TF_BREAKOUT_FLOW_EV_900"
STRAT_TAKER = "TF_TAKER_TREND_VR20_IMB85_120"
TREND_STRATS = frozenset({STRAT_BREAKOUT, STRAT_TAKER})
ALL_STRATS = (STRAT_OVERHEAT, STRAT_BREAKOUT, STRAT_TAKER)

NETTING_SAVE_BP = 1.0  # spread cost saved per netted opposing unit-interval (bp of 1.0x notional)
BUCKET_15M = 900.0
BUCKET_1H = 3600.0


@dataclass
class Trade:
    strategy_id: str
    side: str  # BUY / SELL
    entry_ts: float  # unix seconds
    exit_ts: float
    pnl_bp: float
    entry_px: float
    exit_px: float

    @property
    def sign(self) -> int:
        return 1 if self.side.upper() in ("BUY", "LONG", "B") else -1


@dataclass
class SimResult:
    model: str
    trades_n: int
    skipped_dup_n: int
    netted_n: int
    total_net_bp: float
    mean_bp: float
    winrate_pct: float
    pf: Optional[float]
    max_dd_bp: float
    calmar: Optional[float]
    sharpe_trade: Optional[float]
    avg_size: float = 1.0
    net_per_unit_size: Optional[float] = None


def _to_unix_s(v: Any) -> Optional[float]:
    if v is None:
        return None
    try:
        if isinstance(v, (int, float)):
            fv = float(v)
            if fv > 1e14:  # ms
                return fv / 1000.0
            if fv > 1e12:  # ms borderline
                return fv / 1000.0
            return fv
        dt = datetime.fromisoformat(str(v))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=JST)
        return float(dt.timestamp())
    except Exception:
        return None


def load_trades(path: Path = TF_LEDGER) -> List[Trade]:
    out: List[Trade] = []
    if not path.exists():
        return out
    with path.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except Exception:
                continue
            sid = str(o.get("strategy_id") or "")
            if sid not in ALL_STRATS:
                continue
            if o.get("pnl_bp") is None:
                continue
            entry = _to_unix_s(o.get("entry_ts") or o.get("entry_time"))
            exit_ = _to_unix_s(o.get("exit_ts") or o.get("exit_time"))
            if entry is None or exit_ is None:
                continue
            if exit_ < entry:
                continue
            out.append(
                Trade(
                    strategy_id=sid,
                    side=str(o.get("side") or "BUY").upper(),
                    entry_ts=float(entry),
                    exit_ts=float(exit_),
                    pnl_bp=float(o["pnl_bp"]),
                    entry_px=float(o.get("entry_px") or o.get("entry_price") or 0.0),
                    exit_px=float(o.get("exit_px") or o.get("exit_price") or 0.0),
                )
            )
    out.sort(key=lambda t: (t.entry_ts, t.exit_ts, t.strategy_id))
    return out


def filter_common_window(trades: List[Trade]) -> Tuple[List[Trade], Optional[float], Optional[float]]:
    """Keep trades whose entry is after all 3 strategies have at least one trade started."""
    first: Dict[str, float] = {}
    for t in trades:
        if t.strategy_id not in first or t.entry_ts < first[t.strategy_id]:
            first[t.strategy_id] = t.entry_ts
    if len(first) < 3:
        return [], None, None
    start = max(first.values())
    end = max(t.exit_ts for t in trades) if trades else None
    common = [t for t in trades if t.entry_ts >= start]
    return common, start, end


def bucket_pnl(
    trades: List[Trade], bucket_s: float
) -> Dict[str, Dict[int, float]]:
    """strategy -> bucket_id -> sum pnl_bp (by entry bucket; causal)."""
    out: Dict[str, Dict[int, float]] = {s: defaultdict(float) for s in ALL_STRATS}
    for t in trades:
        b = int(math.floor(t.entry_ts / bucket_s))
        out[t.strategy_id][b] += t.pnl_bp
    return out


def corr_matrix(
    trades: List[Trade], bucket_s: float
) -> Dict[str, Any]:
    series = bucket_pnl(trades, bucket_s)
    # align buckets
    all_b = sorted(set().union(*(set(series[s].keys()) for s in ALL_STRATS)))
    if not all_b:
        empty = {a: {b: float("nan") for b in ALL_STRATS} for a in ALL_STRATS}
        return {"pearson": empty, "spearman": empty, "n_buckets": 0}
    mats_p = {a: {} for a in ALL_STRATS}
    mats_s = {a: {} for a in ALL_STRATS}
    vecs = {
        s: np.asarray([series[s].get(b, 0.0) for b in all_b], dtype=np.float64)
        for s in ALL_STRATS
    }
    for a in ALL_STRATS:
        for b in ALL_STRATS:
            if a == b:
                mats_p[a][b] = 1.0
                mats_s[a][b] = 1.0
                continue
            x, y = vecs[a], vecs[b]
            if x.size < 3 or np.allclose(x, x[0]) or np.allclose(y, y[0]):
                mats_p[a][b] = float("nan")
                mats_s[a][b] = float("nan")
                continue
            mats_p[a][b] = float(np.corrcoef(x, y)[0, 1])
            try:
                from scipy import stats

                rho, _ = stats.spearmanr(x, y)
                mats_s[a][b] = float(rho) if rho == rho else float("nan")
            except Exception:
                # rank corr fallback
                rx = x.argsort().argsort().astype(float)
                ry = y.argsort().argsort().astype(float)
                rx -= rx.mean()
                ry -= ry.mean()
                den = math.sqrt(float((rx ** 2).sum() * (ry ** 2).sum()))
                mats_s[a][b] = float((rx * ry).sum() / den) if den > 0 else float("nan")
    return {"pearson": mats_p, "spearman": mats_s, "n_buckets": len(all_b)}


def overlap_stats(trades: List[Trade]) -> Dict[str, Any]:
    """Causal overlap counting using interval intersections (no future beyond known exits)."""
    same_dir_bt = 0  # BREAKOUT ∩ TAKER same direction
    opp_oh_trend = 0  # OVERHEAT vs trend opposite
    # For each pair of trades from different strategies, if intervals overlap
    by = defaultdict(list)
    for t in trades:
        by[t.strategy_id].append(t)
    # BREAKOUT vs TAKER
    for a in by[STRAT_BREAKOUT]:
        for b in by[STRAT_TAKER]:
            if a.exit_ts <= b.entry_ts or b.exit_ts <= a.entry_ts:
                continue
            if a.sign == b.sign:
                same_dir_bt += 1
    # OVERHEAT vs each trend
    for oh in by[STRAT_OVERHEAT]:
        for tr_sid in (STRAT_BREAKOUT, STRAT_TAKER):
            for tr in by[tr_sid]:
                if oh.exit_ts <= tr.entry_ts or tr.exit_ts <= oh.entry_ts:
                    continue
                if oh.sign != tr.sign:
                    opp_oh_trend += 1
    return {
        "same_dir_breakout_taker_overlaps": same_dir_bt,
        "opp_dir_overheat_vs_trend_overlaps": opp_oh_trend,
        "n_overheat": len(by[STRAT_OVERHEAT]),
        "n_breakout": len(by[STRAT_BREAKOUT]),
        "n_taker": len(by[STRAT_TAKER]),
    }


def _metrics_from_pnls(
    pnls: Sequence[float],
    *,
    skipped_dup_n: int = 0,
    netted_n: int = 0,
    model: str = "",
    avg_size: float = 1.0,
) -> SimResult:
    arr = np.asarray([float(x) for x in pnls], dtype=np.float64)
    n = int(arr.size)
    if n == 0:
        return SimResult(
            model=model,
            trades_n=0,
            skipped_dup_n=skipped_dup_n,
            netted_n=netted_n,
            total_net_bp=0.0,
            mean_bp=0.0,
            winrate_pct=0.0,
            pf=None,
            max_dd_bp=0.0,
            calmar=None,
            sharpe_trade=None,
            avg_size=avg_size,
            net_per_unit_size=None,
        )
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
    return SimResult(
        model=model,
        trades_n=n,
        skipped_dup_n=skipped_dup_n,
        netted_n=netted_n,
        total_net_bp=round(total, 6),
        mean_bp=round(float(arr.mean()), 6),
        winrate_pct=round(100.0 * wins / n, 4),
        pf=(None if pf is None or math.isinf(pf) else round(pf, 6)),
        max_dd_bp=round(dd, 6),
        calmar=(None if calmar is None else round(calmar, 6)),
        sharpe_trade=(None if sharpe is None else round(sharpe, 6)),
        avg_size=avg_size,
        net_per_unit_size=round(total / avg_size, 6) if avg_size > 1e-12 else None,
    )


def sim_model0(trades: List[Trade]) -> SimResult:
    oh = [t for t in trades if t.strategy_id == STRAT_OVERHEAT]
    return _metrics_from_pnls([t.pnl_bp for t in oh], model="Model0_OVERHEAT_ONLY")


def sim_model1(trades: List[Trade]) -> SimResult:
    """Independent 1.0x parallel — sum all realized pnls in entry order (causal)."""
    ordered = sorted(trades, key=lambda t: (t.entry_ts, t.exit_ts, t.strategy_id))
    return _metrics_from_pnls(
        [t.pnl_bp for t in ordered], model="Model1_PARALLEL_1x"
    )


def _open_trend_same_dir(
    open_pos: List[Tuple[Trade, float]], entry: Trade
) -> bool:
    """True if another TREND strat already open same direction at entry.entry_ts."""
    for tr, weight in open_pos:
        if tr.strategy_id not in TREND_STRATS:
            continue
        if tr.strategy_id == entry.strategy_id:
            continue
        # still open at entry time (causal: we know prior entries; exit known from ledger
        # for historical BT of completed trades — using recorded exit_ts is the trade's
        # actual lifetime, not a future label for decision beyond that trade's path)
        if tr.entry_ts <= entry.entry_ts < tr.exit_ts and tr.sign == entry.sign:
            return True
    return False


def sim_model2(trades: List[Trade]) -> SimResult:
    """Overlap cap on trend same-dir (skip later entry) + opposing netting credit."""
    ordered = sorted(trades, key=lambda t: (t.entry_ts, t.exit_ts, t.strategy_id))
    accepted: List[Trade] = []
    open_pos: List[Trade] = []
    skipped = 0
    pnls: List[float] = []
    netted_events = 0
    netting_credit = 0.0

    for t in ordered:
        # prune closed before this entry (causal by entry time)
        open_pos = [p for p in open_pos if p.exit_ts > t.entry_ts]

        if t.strategy_id in TREND_STRATS:
            if _open_trend_same_dir([(p, 1.0) for p in open_pos], t):
                skipped += 1
                continue

        # opposing netting: if OVERHEAT vs TREND opposite already open, credit 1bp once per pair join
        if t.strategy_id == STRAT_OVERHEAT:
            for p in open_pos:
                if p.strategy_id in TREND_STRATS and p.sign != t.sign:
                    # overlap length in seconds (using known exit endpoints of both completed trades)
                    ov_start = max(p.entry_ts, t.entry_ts)
                    ov_end = min(p.exit_ts, t.exit_ts)
                    if ov_end > ov_start:
                        netted_events += 1
                        netting_credit += NETTING_SAVE_BP
        elif t.strategy_id in TREND_STRATS:
            for p in open_pos:
                if p.strategy_id == STRAT_OVERHEAT and p.sign != t.sign:
                    ov_start = max(p.entry_ts, t.entry_ts)
                    ov_end = min(p.exit_ts, t.exit_ts)
                    if ov_end > ov_start:
                        netted_events += 1
                        netting_credit += NETTING_SAVE_BP

        accepted.append(t)
        open_pos.append(t)
        pnls.append(t.pnl_bp)

    # Apply netting credit as a single terminal adjustment (or distribute): add as extra pnl
    if netting_credit > 0 and pnls:
        pnls = list(pnls)
        pnls[-1] = pnls[-1] + netting_credit
    elif netting_credit > 0:
        pnls = [netting_credit]

    return _metrics_from_pnls(
        pnls,
        skipped_dup_n=skipped,
        netted_n=netted_events,
        model="Model2_CAP_NETTING_1x",
    )


def sim_model3(trades: List[Trade]) -> SimResult:
    """Model2 rules + OVERHEAT 1.5x, others 1.0x (report avg size)."""
    ordered = sorted(trades, key=lambda t: (t.entry_ts, t.exit_ts, t.strategy_id))
    open_pos: List[Trade] = []
    skipped = 0
    pnls: List[float] = []
    sizes: List[float] = []
    netted_events = 0
    netting_credit = 0.0

    for t in ordered:
        open_pos = [p for p in open_pos if p.exit_ts > t.entry_ts]
        if t.strategy_id in TREND_STRATS:
            if _open_trend_same_dir([(p, 1.0) for p in open_pos], t):
                skipped += 1
                continue

        w = 1.5 if t.strategy_id == STRAT_OVERHEAT else 1.0

        if t.strategy_id == STRAT_OVERHEAT:
            for p in open_pos:
                if p.strategy_id in TREND_STRATS and p.sign != t.sign:
                    ov_start = max(p.entry_ts, t.entry_ts)
                    ov_end = min(p.exit_ts, t.exit_ts)
                    if ov_end > ov_start:
                        netted_events += 1
                        # credit scaled by min weight overlapping
                        netting_credit += NETTING_SAVE_BP * min(w, 1.0)
        elif t.strategy_id in TREND_STRATS:
            for p in open_pos:
                if p.strategy_id == STRAT_OVERHEAT and p.sign != t.sign:
                    ov_start = max(p.entry_ts, t.entry_ts)
                    ov_end = min(p.exit_ts, t.exit_ts)
                    if ov_end > ov_start:
                        netted_events += 1
                        netting_credit += NETTING_SAVE_BP * min(w, 1.5)

        open_pos.append(t)
        pnls.append(t.pnl_bp * w)
        sizes.append(w)

    if netting_credit > 0 and pnls:
        pnls = list(pnls)
        pnls[-1] = pnls[-1] + netting_credit
    avg_size = float(sum(sizes) / len(sizes)) if sizes else 1.0
    res = _metrics_from_pnls(
        pnls,
        skipped_dup_n=skipped,
        netted_n=netted_events,
        model="Model3_CAP_NETTING_WEIGHTED",
        avg_size=avg_size,
    )
    return res


def result_to_dict(r: SimResult) -> Dict[str, Any]:
    return {
        "model": r.model,
        "Trades_N": r.trades_n,
        "Skipped_Dup_N": r.skipped_dup_n,
        "Netted_N": r.netted_n,
        "Total_Net_bp": r.total_net_bp,
        "Mean_bp_per_trade": r.mean_bp,
        "WinRate_pct": r.winrate_pct,
        "Profit_Factor": r.pf,
        "Max_DD_bp": r.max_dd_bp,
        "Calmar_Ratio": r.calmar,
        "Sharpe_Trade": r.sharpe_trade,
        "Avg_Size": round(r.avg_size, 6),
        "Net_per_unit_size": r.net_per_unit_size,
    }


def run_suite(trades: List[Trade], label: str) -> Dict[str, Any]:
    by_n = {s: sum(1 for t in trades if t.strategy_id == s) for s in ALL_STRATS}
    corr_15 = corr_matrix(trades, BUCKET_15M)
    corr_1h = corr_matrix(trades, BUCKET_1H)
    ov = overlap_stats(trades)
    models = [
        sim_model0(trades),
        sim_model1(trades),
        sim_model2(trades),
        sim_model3(trades),
    ]
    return {
        "label": label,
        "n_trades_total": len(trades),
        "trades_by_strategy": by_n,
        "entry_ts_min": min((t.entry_ts for t in trades), default=None),
        "entry_ts_max": max((t.entry_ts for t in trades), default=None),
        "exit_ts_max": max((t.exit_ts for t in trades), default=None),
        "corr_15m": corr_15,
        "corr_1h": corr_1h,
        "overlap": ov,
        "models": {m.model: result_to_dict(m) for m in models},
    }


def _fmt_ts(ts: Optional[float]) -> Optional[str]:
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts), JST).isoformat()


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="3-strategy portfolio BT")
    ap.add_argument("--ledger", type=Path, default=TF_LEDGER)
    ap.add_argument("--out", type=Path, default=OUT_JSON)
    args = ap.parse_args(argv)

    print(
        f"[port3] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} "
        f"AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )
    trades = load_trades(args.ledger)
    print(
        f"[port3] ledger={args.ledger} n={len(trades)} "
        f"by={ {s: sum(1 for t in trades if t.strategy_id==s) for s in ALL_STRATS} }",
        flush=True,
    )
    common, c_start, c_end = filter_common_window(trades)
    print(
        f"[port3] common_n={len(common)} start={_fmt_ts(c_start)} end={_fmt_ts(c_end)}",
        flush=True,
    )

    all_res = run_suite(trades, "ALL_PERIOD")
    common_res = run_suite(common, "COMMON_PERIOD")

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "source": str(args.ledger),
        "strategies": list(ALL_STRATS),
        "all_period": {
            **all_res,
            "entry_ts_min_jst": _fmt_ts(all_res["entry_ts_min"]),
            "entry_ts_max_jst": _fmt_ts(all_res["entry_ts_max"]),
            "exit_ts_max_jst": _fmt_ts(all_res["exit_ts_max"]),
        },
        "common_period": {
            **common_res,
            "window_start_jst": _fmt_ts(c_start),
            "window_end_jst": _fmt_ts(c_end),
            "entry_ts_min_jst": _fmt_ts(common_res["entry_ts_min"]),
            "entry_ts_max_jst": _fmt_ts(common_res["entry_ts_max"]),
            "exit_ts_max_jst": _fmt_ts(common_res["exit_ts_max"]),
        },
        "notes": {
            "causal": "events processed in entry_ts order; overlap uses recorded [entry,exit]",
            "netting_save_bp": NETTING_SAVE_BP,
            "model3_weights": {STRAT_OVERHEAT: 1.5, STRAT_BREAKOUT: 1.0, STRAT_TAKER: 1.0},
            "offline_only": True,
        },
    }

    args.out.parent.mkdir(parents=True, exist_ok=True)
    tmp = args.out.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, args.out)

    def _print_block(tag: str, block: Dict[str, Any]) -> None:
        print(f"[port3] === {tag} n={block['n_trades_total']} ===", flush=True)
        print(f"[port3] overlap {block['overlap']}", flush=True)
        # 1h pearson abbreviated
        p = block["corr_1h"]["pearson"]
        print(
            f"[port3] corr_1h_pearson "
            f"OH-BO={p[STRAT_OVERHEAT][STRAT_BREAKOUT]:.4f} "
            f"OH-TK={p[STRAT_OVERHEAT][STRAT_TAKER]:.4f} "
            f"BO-TK={p[STRAT_BREAKOUT][STRAT_TAKER]:.4f}",
            flush=True,
        )
        for mid, m in block["models"].items():
            print(
                f"[port3] {mid} Trades={m['Trades_N']} SkipDup={m['Skipped_Dup_N']} "
                f"Netted={m['Netted_N']} Net={m['Total_Net_bp']:+.4f} "
                f"WR={m['WinRate_pct']:.2f}% PF={m['Profit_Factor']} "
                f"MaxDD={m['Max_DD_bp']:+.4f} Calmar={m['Calmar_Ratio']}",
                flush=True,
            )

    _print_block("ALL_PERIOD", report["all_period"])
    _print_block("COMMON_PERIOD", report["common_period"])
    print(f"[port3] saved={args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
