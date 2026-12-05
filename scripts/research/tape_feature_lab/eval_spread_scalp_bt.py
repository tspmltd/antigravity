#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Isolated BT: spread_bp>=3.0 short-horizon scalping (maker).

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
Does NOT append experiment_ledger.jsonl.
Does NOT touch run_tf_live / agy-tf-dryrun / agy-unified-dryrun / agy-market-feeder.
Does NOT edit stage2_strategy / tf_dryrun / tf_live / GO flags.

Cost (fixed, no relaxation):
  HonestPaperBook(strict_own_size=True) + ToxicFillBias + FORCE_CROSS_SLIP_BP=-1.5
Exit re-peg (optional): exit_only P_fill<0.50 CD=2.5s (shared pfill helpers).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import resource
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from antigravity.quant_pipeline.honest_paper_fill import (  # noqa: E402
    HonestPaperBook,
    queue_ahead,
)
from antigravity.quant_pipeline.liveparity import ToxicFillBias  # noqa: E402
from scripts.research.tape_feature_lab.loaders import TapeChunk  # noqa: E402
from scripts.research.tape_feature_lab.pfill import (  # noqa: E402
    PFILL_THETA,
    REPEG_COOLDOWN_S,
    VEL_LOOKBACK_S,
    estimate_p_fill,
    opp_velocity_series,
    should_exit_pfill_repeg,
)
from scripts.research.tape_feature_lab.stage1_ic import (  # noqa: E402
    FORCE_CROSS_SLIP_BP,
    load_window_chunk,
    score_pnls,
    time_split_mask,
)
from scripts.research.tape_feature_lab.stage2_strategy import (  # noqa: E402
    COOLDOWN_S,
    SIZE_BTC,
    Pos,
    Trade,
    _adverse_cross_px,
    _enrich_score,
    _pnl_bp,
    _split_tag,
    _toxic_decide,
    p_value_greater_zero,
)

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False
assert FORCE_CROSS_SLIP_BP == -1.5
assert PFILL_THETA == 0.50
assert REPEG_COOLDOWN_S == 2.5

JST = timezone(timedelta(hours=9))
LEDGER = ROOT / "data" / "audit" / "experiment_ledger.jsonl"
DEFAULT_OUT = ROOT / "data" / "mm_research" / "tape_feature_lab" / "spread_scalp_bt"

SPREAD_THRESHOLDS = (3.0, 4.0)
FILTERS = ("neutral", "trend", "meanrev")
HORIZONS = (60, 90, 120, 300)
# 2 TP/SL patterns only (no large grid)
KNOBS: Tuple[Tuple[float, float], ...] = ((5.0, -10.0), (8.0, -20.0))
QUOTE_HOLD_S = 30.0  # short-scalp quote TTL while spread stays open
FLOW_LOOKBACK_S = 5.0


@dataclass(frozen=True)
class Combo:
    spread_min: float
    filt: str
    horizon_s: int
    tp_bp: float
    sl_bp: float
    exit_repeg: bool

    @property
    def name(self) -> str:
        rg = "repegON" if self.exit_repeg else "repegOFF"
        return (
            f"sp{self.spread_min:.1f}_{self.filt}_h{self.horizon_s}"
            f"_tp{self.tp_bp:.0f}_sl{abs(self.sl_bp):.0f}_{rg}"
        )


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _peak_rss_mb() -> float:
    return float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) / 1024.0


def build_combos() -> List[Combo]:
    out: List[Combo] = []
    for sp in SPREAD_THRESHOLDS:
        for filt in FILTERS:
            for h in HORIZONS:
                for tp, sl in KNOBS:
                    for rg in (False, True):
                        out.append(
                            Combo(
                                spread_min=float(sp),
                                filt=filt,
                                horizon_s=int(h),
                                tp_bp=float(tp),
                                sl_bp=float(sl),
                                exit_repeg=bool(rg),
                            )
                        )
    return out


def flow_sign_series(chunk: TapeChunk, *, lookback_s: float = FLOW_LOOKBACK_S) -> np.ndarray:
    """Causal flow sign: +1 buy-pressure, -1 sell-pressure, 0 flat.

    Uses print qty imbalance over lookback + micro_skew_bp tie-break.
    Window at i is [t_i - lookback, t_i] using cumsum (no future).
    """
    t = chunk.wall_ms.astype(np.float64) / 1000.0
    buy_c = np.cumsum(chunk.print_buy_qty.astype(np.float64))
    sell_c = np.cumsum(chunk.print_sell_qty.astype(np.float64))
    j = np.searchsorted(t, t - float(lookback_s), side="left")
    idx = np.arange(len(t))
    b = np.where(j > 0, buy_c - buy_c[j - 1], buy_c)
    s = np.where(j > 0, sell_c - sell_c[j - 1], sell_c)
    # empty window edge → instantaneous print
    empty = j >= idx
    b = np.where(empty, chunk.print_buy_qty.astype(np.float64), b)
    s = np.where(empty, chunk.print_sell_qty.astype(np.float64), s)
    imb = b - s
    skew = chunk.micro_skew_bp.astype(np.float64)
    sign = np.sign(imb)
    sign = np.where(sign == 0, np.sign(skew), sign)
    return sign.astype(np.float64)


def entry_side_at(
    filt: str,
    *,
    spread_ok: bool,
    flow: float,
) -> Tuple[bool, bool]:
    """Return (want_buy, want_sell). Neutral quotes both when spread open."""
    if not spread_ok:
        return False, False
    if filt == "neutral":
        return True, True
    if filt == "trend":
        if flow > 0:
            return True, False
        if flow < 0:
            return False, True
        return False, False
    if filt == "meanrev":
        if flow > 0:
            return False, True
        if flow < 0:
            return True, False
        return False, False
    return False, False


def _close_force(
    trades: List[Trade],
    pos: Pos,
    *,
    now: float,
    mid: float,
    exit_kind: str,
    split_mask: Optional[np.ndarray],
    profile: str,
    paper: HonestPaperBook,
) -> Tuple[Optional[Pos], float]:
    exit_px = _adverse_cross_px(pos.side, mid, FORCE_CROSS_SLIP_BP)
    trades.append(
        Trade(
            side=pos.side,
            entry_t=pos.entry_t,
            exit_t=now,
            entry_px=pos.entry_px,
            exit_px=exit_px,
            pnl_bp=_pnl_bp(pos.side, pos.entry_px, exit_px),
            hold_s=now - pos.entry_t,
            exit_kind=exit_kind,
            split=_split_tag(split_mask, pos.entry_i),
            profile=profile,
        )
    )
    paper.kill_side("BUY")
    paper.kill_side("SELL")
    return None, now + COOLDOWN_S


def simulate(
    chunk: TapeChunk,
    *,
    combo: Combo,
    flow: np.ndarray,
    vel_buy: np.ndarray,
    vel_sell: np.ndarray,
    split_mask: Optional[np.ndarray],
) -> Tuple[List[Trade], Dict[str, int]]:
    n = chunk.n
    paper = HonestPaperBook(strict_own_size=True)
    toxic = ToxicFillBias()
    trades: List[Trade] = []
    n_exit_repeg = 0
    pos: Optional[Pos] = None
    cool_until = 0.0
    last_sig_t = -1e18
    last_exit_repeg_t = -1e18
    quoting = False
    t_sec = chunk.wall_ms.astype(np.float64) / 1000.0
    spread = chunk.spread_bp.astype(np.float64)
    mid_a = chunk.mid
    bb_a = chunk.bb
    ba_a = chunk.ba
    bid_d = chunk.bid_depth5
    ask_d = chunk.ask_depth5
    pb = chunk.print_buy_qty
    ps = chunk.print_sell_qty
    profile = combo.name
    sp_min = float(combo.spread_min)
    hor = float(combo.horizon_s)
    tp = float(combo.tp_bp)
    sl = float(combo.sl_bp)
    filt = combo.filt
    do_repeg = bool(combo.exit_repeg)
    qh = float(QUOTE_HOLD_S)

    for i in range(n):
        now = float(t_sec[i])
        mid = float(mid_a[i])
        bb = float(bb_a[i])
        ba = float(ba_a[i])
        if mid <= 0 or bb <= 0 or ba <= 0:
            continue

        spread_ok = float(spread[i]) >= sp_min
        if spread_ok:
            last_sig_t = now
        hold_alive = (now - last_sig_t) <= qh
        active = (
            pos is not None
            or quoting
            or spread_ok
            or hold_alive
            or (now < cool_until + 1.0)
        )
        if not active:
            continue

        bids = [{"price": bb, "size": max(float(bid_d[i]), SIZE_BTC)}]
        asks = [{"price": ba, "size": max(float(ask_d[i]), SIZE_BTC)}]
        prints: List[Dict[str, Any]] = []
        bq = float(pb[i])
        sq = float(ps[i])
        if bq > 0:
            prints.append({"side": "BUY", "price": ba, "size": bq})
        if sq > 0:
            prints.append({"side": "SELL", "price": bb, "size": sq})

        if pos is not None and (now - pos.entry_t) >= hor:
            pos, cool_until = _close_force(
                trades,
                pos,
                now=now,
                mid=mid,
                exit_kind="HORIZON_FORCE_CROSS",
                split_mask=split_mask,
                profile=profile,
                paper=paper,
            )
            quoting = False
            continue

        filled = paper.consume(prints, bb, ba, now) if (quoting or pos is not None) else []
        for order, hit in filled:
            dec = _toxic_decide(toxic, chunk, i, order.side)
            if not dec.allow:
                continue
            fill_px = float(order.price)
            fill_px, _ = toxic.apply_px_shift(order.side, fill_px, dec.fill_px_shift_bp)
            if pos is None:
                pos = Pos(side=order.side, entry_px=fill_px, entry_t=now, entry_i=i)
                paper.kill_side("BUY")
                paper.kill_side("SELL")
                quoting = False
            elif order.side != pos.side:
                kind = "TP_MAKER_EXIT" if pos.want_maker_exit else f"EXIT_{hit}"
                trades.append(
                    Trade(
                        side=pos.side,
                        entry_t=pos.entry_t,
                        exit_t=now,
                        entry_px=pos.entry_px,
                        exit_px=fill_px,
                        pnl_bp=_pnl_bp(pos.side, pos.entry_px, fill_px),
                        hold_s=now - pos.entry_t,
                        exit_kind=kind,
                        split=_split_tag(split_mask, pos.entry_i),
                        profile=profile,
                    )
                )
                paper.kill_side("BUY")
                paper.kill_side("SELL")
                pos = None
                cool_until = now + COOLDOWN_S
                quoting = False

        if pos is not None:
            unreal = _pnl_bp(pos.side, pos.entry_px, mid)
            if unreal <= sl:
                pos, cool_until = _close_force(
                    trades,
                    pos,
                    now=now,
                    mid=mid,
                    exit_kind="SL_FORCE_CROSS",
                    split_mask=split_mask,
                    profile=profile,
                    paper=paper,
                )
                quoting = False
                continue
            if unreal >= tp:
                pos.want_maker_exit = True

        allow_entry = pos is None and now >= cool_until
        # Single continuous path: entries tagged IS/OOS by entry_i via split_mask
        # (mask used only for Trade.split label in _split_tag / _close_force).

        if pos is not None and pos.want_maker_exit:
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = ba if exit_side == "SELL" else bb
            levels = asks if exit_side == "SELL" else bids
            live = paper.ask if exit_side == "SELL" else paper.bid
            if live is not None and live.cancel_at is None:
                q_left = float(live.queue_left)
                o_left = float(live.own_left)
                qpx = float(live.price)
            else:
                q_left = queue_ahead(levels, exit_px, exit_side)
                o_left = SIZE_BTC
                qpx = float(exit_px)
            rem_ttl = max(0.0, hor - (now - pos.entry_t))
            opp = float(vel_sell[i] if exit_side == "SELL" else vel_buy[i])
            p_f = estimate_p_fill(
                side=exit_side,
                quote_px=qpx,
                bb=bb,
                ba=ba,
                queue_left=q_left,
                own_left=o_left,
                opp_vel=opp,
                rem_ttl_s=rem_ttl,
            )
            if do_repeg and should_exit_pfill_repeg(
                p_f,
                now=now,
                last_repeg_t=last_exit_repeg_t,
                theta=PFILL_THETA,
                cooldown_s=REPEG_COOLDOWN_S,
            ):
                paper.kill_side("BUY")
                paper.kill_side("SELL")
                last_exit_repeg_t = now
                n_exit_repeg += 1
            if pos.side == "BUY":
                paper.sync_quote(False, 0.0, 0.0, True, ba, SIZE_BTC, bids, asks, now)
            else:
                paper.sync_quote(True, bb, SIZE_BTC, False, 0.0, 0.0, bids, asks, now)
            quoting = True
            continue

        want_buy = want_sell = False
        if allow_entry and hold_alive:
            want_buy, want_sell = entry_side_at(filt, spread_ok=True, flow=float(flow[i]))

        if want_buy and want_sell:
            paper.sync_quote(True, bb, SIZE_BTC, True, ba, SIZE_BTC, bids, asks, now)
            quoting = True
        elif want_buy:
            paper.sync_quote(True, bb, SIZE_BTC, False, 0.0, 0.0, bids, asks, now)
            quoting = True
        elif want_sell:
            paper.sync_quote(False, 0.0, 0.0, True, ba, SIZE_BTC, bids, asks, now)
            quoting = True
        elif pos is None:
            if quoting:
                paper.sync_quote(False, 0.0, 0.0, False, 0.0, 0.0, bids, asks, now)
            quoting = False

    if pos is not None and n > 0:
        _close_force(
            trades,
            pos,
            now=float(t_sec[-1]),
            mid=float(mid_a[-1]),
            exit_kind="EOD_FORCE_CROSS",
            split_mask=split_mask,
            profile=profile,
            paper=paper,
        )
    return trades, {"n_exit_repeg": n_exit_repeg}


def _exit_breakdown(trades: List[Trade]) -> Dict[str, int]:
    out = {"TP_MAKER": 0, "SL": 0, "HORIZON": 0, "OTHER": 0}
    for t in trades:
        k = t.exit_kind
        if k.startswith("TP_MAKER"):
            out["TP_MAKER"] += 1
        elif k.startswith("SL"):
            out["SL"] += 1
        elif k.startswith("HORIZON"):
            out["HORIZON"] += 1
        else:
            out["OTHER"] += 1
    return out


def _pack(trades: List[Trade], meta: Dict[str, int]) -> Dict[str, Any]:
    pnls = [t.pnl_bp for t in trades]
    sc = _enrich_score(score_pnls(pnls), pnls)
    sc["p_pnl"] = p_value_greater_zero(pnls)
    sc["exit"] = _exit_breakdown(trades)
    sc["n_exit_repeg"] = int(meta.get("n_exit_repeg", 0))
    return sc


def evaluate_combo(
    chunk: TapeChunk,
    combo: Combo,
    *,
    flow: np.ndarray,
    vel_buy: np.ndarray,
    vel_sell: np.ndarray,
) -> Dict[str, Any]:
    is_m, _oos_m = time_split_mask(chunk.wall_ms)
    # One continuous sim; trades tagged IS/OOS by entry_i (time 50/50).
    all_tr, meta = simulate(
        chunk, combo=combo, flow=flow, vel_buy=vel_buy, vel_sell=vel_sell, split_mask=is_m
    )
    is_tr = [t for t in all_tr if t.split == "IS"]
    oos_tr = [t for t in all_tr if t.split == "OOS"]
    # re-peg count is path-global; report on both for transparency
    return {
        "name": combo.name,
        "spread_min": combo.spread_min,
        "filter": combo.filt,
        "horizon_s": combo.horizon_s,
        "tp_bp": combo.tp_bp,
        "sl_bp": combo.sl_bp,
        "exit_repeg": combo.exit_repeg,
        "force_cross_slip_bp": FORCE_CROSS_SLIP_BP,
        "pfill_theta": PFILL_THETA,
        "repeg_cooldown_s": REPEG_COOLDOWN_S,
        "IS": _pack(is_tr, meta),
        "OOS": _pack(oos_tr, meta),
        "n_trades_all": len(all_tr),
    }


def _fmt(sc: Dict[str, Any]) -> str:
    def f(k: str, nd: int = 3) -> str:
        v = sc.get(k)
        if v is None:
            return "NA"
        if isinstance(v, float):
            if not math.isfinite(v):
                return "inf" if v > 0 else str(v)
            return f"{v:.{nd}f}"
        return str(v)

    ex = sc.get("exit") or {}
    return (
        f"N={f('N',0):>5s} WR={f('WR',3)} med={f('median_bp'):>7s} "
        f"L3={f('leave_top3_net_bp'):>8s} PF={f('PF'):>6s} "
        f"DD={f('maxDD'):>8s} sum={f('sum_bp'):>8s} p={f('p_pnl',4)} "
        f"exit(TP={ex.get('TP_MAKER',0)} SL={ex.get('SL',0)} "
        f"HZ={ex.get('HORIZON',0)} O={ex.get('OTHER',0)}) "
        f"repegX={sc.get('n_exit_repeg',0)}"
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    os.environ.setdefault("MKL_NUM_THREADS", "1")
    os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

    ap = argparse.ArgumentParser(description="Isolated spread scalp BT (no ledger)")
    ap.add_argument(
        "--hours",
        type=float,
        default=240.0,
        help="Tape lookback hours (default 240 ≈ full liveparity span)",
    )
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    ap.add_argument(
        "--spread-only",
        type=float,
        default=0.0,
        help="If >0, only run that spread threshold (debug)",
    )
    args = ap.parse_args(list(argv) if argv is not None else None)

    sha_before = _sha256(LEDGER) if LEDGER.exists() else "MISSING"
    print(f"LEDGER_SHA_BEFORE={sha_before}", flush=True)
    print(
        f"COST HonestPaperBook(strict_own_size=True)+ToxicFillBias "
        f"FORCE_CROSS={FORCE_CROSS_SLIP_BP} PFILL_THETA={PFILL_THETA} "
        f"REPEG_CD={REPEG_COOLDOWN_S} SIZE={SIZE_BTC}",
        flush=True,
    )

    t0 = time.time()
    chunk = load_window_chunk(hours=float(args.hours), strict=True)
    t_sec = chunk.wall_ms.astype(np.float64) / 1000.0
    t_min = datetime.fromtimestamp(float(t_sec[0]), tz=JST)
    t_max = datetime.fromtimestamp(float(t_sec[-1]), tz=JST)
    sp = chunk.spread_bp.astype(np.float64)
    rate3 = float(np.mean(sp >= 3.0) * 100.0) if chunk.n else 0.0
    rate4 = float(np.mean(sp >= 4.0) * 100.0) if chunk.n else 0.0
    print(
        f"TAPE rows={chunk.n} oldest={t_min.isoformat()} newest={t_max.isoformat()} "
        f"span_h={(t_sec[-1] - t_sec[0]) / 3600.0:.2f}",
        flush=True,
    )
    print(
        f"SPREAD_RATE pct_ge_3={rate3:.4f}% pct_ge_4={rate4:.4f}% "
        f"med_spread={float(np.median(sp)):.4f} p95={float(np.percentile(sp,95)):.4f}",
        flush=True,
    )

    flow = flow_sign_series(chunk)
    vel_buy, vel_sell = opp_velocity_series(
        t_sec, chunk.print_buy_qty, chunk.print_sell_qty, lookback_s=VEL_LOOKBACK_S
    )
    print(
        f"PRECOMPUTE flow_nonzero={float(np.mean(flow != 0)*100):.2f}% "
        f"rss={_peak_rss_mb():.1f}MB load_s={time.time()-t0:.1f}",
        flush=True,
    )

    combos = build_combos()
    if args.spread_only > 0:
        combos = [c for c in combos if abs(c.spread_min - float(args.spread_only)) < 1e-9]
    print(f"COMBOS n={len(combos)}", flush=True)

    rows: List[Dict[str, Any]] = []
    for i, combo in enumerate(combos, 1):
        t1 = time.time()
        row = evaluate_combo(chunk, combo, flow=flow, vel_buy=vel_buy, vel_sell=vel_sell)
        rows.append(row)
        dt = time.time() - t1
        print(
            f"[{i}/{len(combos)}] {combo.name} ({dt:.1f}s)\n"
            f"  IS  {_fmt(row['IS'])}\n"
            f"  OOS {_fmt(row['OOS'])}",
            flush=True,
        )

    # rank by OOS L3 then PF among N>=20
    def _oos_key(r: Dict[str, Any]) -> Tuple[float, float, float]:
        o = r["OOS"]
        n = float(o.get("N") or 0)
        l3 = float(o.get("leave_top3_net_bp") or -1e18)
        pf = o.get("PF")
        pf_v = float(pf) if pf is not None and math.isfinite(float(pf)) else -1.0
        med = float(o.get("median_bp") or -1e18)
        return (l3 if n >= 20 else -1e18, pf_v, med)

    ranked = sorted(rows, key=_oos_key, reverse=True)

    args.out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(JST).strftime("%Y%m%d_%H%M%S")
    out_path = args.out_dir / f"spread_scalp_bt_{stamp}.json"
    latest = args.out_dir / "spread_scalp_bt_latest.json"
    payload = {
        "ts_jst": datetime.now(JST).isoformat(),
        "WIRE": WIRE,
        "LIVE": LIVE,
        "force_cross_slip_bp": FORCE_CROSS_SLIP_BP,
        "tape": {
            "rows": chunk.n,
            "oldest_jst": t_min.isoformat(),
            "newest_jst": t_max.isoformat(),
            "span_h": (t_sec[-1] - t_sec[0]) / 3600.0,
            "pct_spread_ge_3": rate3,
            "pct_spread_ge_4": rate4,
        },
        "knobs": {
            "spread_thresholds": list(SPREAD_THRESHOLDS),
            "filters": list(FILTERS),
            "horizons": list(HORIZONS),
            "tp_sl": [list(x) for x in KNOBS],
            "quote_hold_s": QUOTE_HOLD_S,
            "pfill_theta": PFILL_THETA,
            "repeg_cooldown_s": REPEG_COOLDOWN_S,
        },
        "rows": rows,
        "ranked_oos_top10": [r["name"] for r in ranked[:10]],
        "elapsed_s": time.time() - t0,
        "peak_rss_mb": _peak_rss_mb(),
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    latest.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("\n===== TOP10 by OOS L3 (N>=20 preferred) =====", flush=True)
    for r in ranked[:10]:
        print(f"{r['name']}\n  IS  {_fmt(r['IS'])}\n  OOS {_fmt(r['OOS'])}", flush=True)

    sha_after = _sha256(LEDGER) if LEDGER.exists() else "MISSING"
    print(f"LEDGER_SHA_AFTER={sha_after}", flush=True)
    print(f"LEDGER_SHA_MATCH={sha_before == sha_after}", flush=True)
    print(f"OUT={out_path}", flush=True)
    print(f"DONE elapsed_s={time.time()-t0:.1f} rss={_peak_rss_mb():.1f}MB", flush=True)
    return 0 if sha_before == sha_after else 3


if __name__ == "__main__":
    raise SystemExit(main())
