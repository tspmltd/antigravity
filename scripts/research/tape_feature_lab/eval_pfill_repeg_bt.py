#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Isolated BT: P_fill-triggered maker re-peg threshold sweep.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
Does NOT append experiment_ledger.jsonl.
Does NOT touch agy-unified-dryrun / agy-market-feeder / agy-tf-dryrun.

Cost model (strict, no relaxation):
  HonestPaperBook(strict_own_size=True) + ToxicFillBias + FORCE_CROSS=-1.5bp
  Re-peg = hard cancel → rejoin current bb/ba queue tail (ToxicFillBias still applies;
  SL / MaxHold still FORCE_CROSS -1.5).

Causal P_fill ∈ [0,1] (explicit):
  need = queue_left + own_left
  opp_vel = opposing print BTC / s over lookback (default 20s)
  rem_ttl = remaining quote TTL (entry: quote_hold leftover; exit: time-to-horizon)
  ticks_off = how many ticks worse than current BBO (bb for BUY, ba for SELL)
  p_at = 1 - exp(-(opp_vel * rem_ttl) / max(need, eps))   # Poisson eat model
  P_fill = clip(p_at * exp(-2 * ticks_off), 0, 1)          # off-BBO → P_fill drops
"""
from __future__ import annotations

import argparse
import json
import math
import os
import resource
import sys
import time
from dataclasses import dataclass, field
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
from scripts.research.tape_feature_lab.features.micro_alpha_v6 import (  # noqa: E402
    compute_micro_alpha_v6,
)
from scripts.research.tape_feature_lab.features.proverb_setups import (  # noqa: E402
    compute_proverb_setups,
)
from scripts.research.tape_feature_lab.loaders import TapeChunk  # noqa: E402
from scripts.research.tape_feature_lab.pfill import (  # noqa: E402
    OFF_BBO_DECAY,
    PFILL_THETA,
    REPEG_COOLDOWN_S,
    TICK_JPY,
    VEL_LOOKBACK_S,
    estimate_p_fill,
    opp_velocity_series,
)
from scripts.research.tape_feature_lab.stage1_ic import (  # noqa: E402
    FORCE_CROSS_SLIP_BP,
    load_window_chunk,
    score_pnls,
    time_split_mask,
)
from scripts.research.tape_feature_lab.stage2_strategy import (  # noqa: E402
    COOLDOWN_S,
    QUOTE_HOLD_S,
    SIZE_BTC,
    SL_BP_WIDE,
    TP_BP_WIDE,
    Trade,
    Pos,
    _adverse_cross_px,
    _enrich_score,
    _mid_mom_1s,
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

JST = timezone(timedelta(hours=9))
LEDGER = ROOT / "data" / "audit" / "experiment_ledger.jsonl"
DEFAULT_OUT = ROOT / "data" / "mm_research" / "tape_feature_lab" / "pfill_repeg_bt"

TARGETS: Tuple[Tuple[str, int], ...] = (
    ("bollinger_band_reentry", 900),
    ("overheat_stall_rev", 900),
    ("rsi_extreme_stall", 1200),
)

PFILL_THETAS: Tuple[float, ...] = (0.70, 0.50, 0.30, 0.15)
# REPEG_COOLDOWN_S / VEL_LOOKBACK_S / OFF_BBO_DECAY / TICK_JPY / estimate_p_fill
# imported from tape_feature_lab.pfill (BT-identical shared module).


@dataclass
class SimStats:
    n_repeg_entry: int = 0
    n_repeg_exit: int = 0
    n_entry_quote_sessions: int = 0
    n_entry_fills: int = 0
    n_exit_quote_sessions: int = 0
    n_exit_fills: int = 0

    @property
    def n_repeg(self) -> int:
        return int(self.n_repeg_entry + self.n_repeg_exit)

    @property
    def entry_fill_rate(self) -> Optional[float]:
        if self.n_entry_quote_sessions <= 0:
            return None
        return float(self.n_entry_fills) / float(self.n_entry_quote_sessions)

    @property
    def exit_fill_rate(self) -> Optional[float]:
        if self.n_exit_quote_sessions <= 0:
            return None
        return float(self.n_exit_fills) / float(self.n_exit_quote_sessions)


@dataclass
class Pattern:
    name: str
    mode: str  # none | fixed | pfill
    scope: str  # none | entry | exit | both
    theta: Optional[float] = None
    interval_s: float = 10.0


def build_patterns() -> List[Pattern]:
    out = [
        Pattern("baseline", "none", "none"),
        Pattern("fixed_10s_entry", "fixed", "entry", interval_s=10.0),
        Pattern("fixed_10s_both", "fixed", "both", interval_s=10.0),
    ]
    for th in PFILL_THETAS:
        for scope in ("entry", "exit", "both"):
            out.append(
                Pattern(
                    name=f"pfill_{th:.2f}_{scope}",
                    mode="pfill",
                    scope=scope,
                    theta=float(th),
                )
            )
    return out


def _sha256(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _peak_rss_mb() -> float:
    return float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) / 1024.0


def _opp_velocity_series(
    chunk: TapeChunk, *, lookback_s: float = VEL_LOOKBACK_S
) -> Tuple[np.ndarray, np.ndarray]:
    """Wrapper: shared causal opp_velocity_series on TapeChunk columns."""
    t = chunk.wall_ms.astype(np.float64) / 1000.0
    return opp_velocity_series(
        t, chunk.print_buy_qty, chunk.print_sell_qty, lookback_s=lookback_s
    )


def _scope_allows(scope: str, which: str) -> bool:
    if scope == "both":
        return True
    return scope == which


def _should_repeg(
    pattern: Pattern,
    *,
    which: str,
    now: float,
    last_repeg_t: float,
    p_fill: float,
) -> bool:
    if pattern.mode == "none":
        return False
    if not _scope_allows(pattern.scope, which):
        return False
    if (now - last_repeg_t) < REPEG_COOLDOWN_S:
        return False
    if pattern.mode == "fixed":
        return (now - last_repeg_t) >= float(pattern.interval_s)
    if pattern.mode == "pfill":
        th = float(pattern.theta if pattern.theta is not None else 0.0)
        return float(p_fill) < th
    return False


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


def simulate_pfill(
    chunk: TapeChunk,
    feature: np.ndarray,
    *,
    horizon_s: int,
    pattern: Pattern,
    vel_buy: np.ndarray,
    vel_sell: np.ndarray,
    split_mask: Optional[np.ndarray] = None,
    tp_bp: float = TP_BP_WIDE,
    sl_bp: float = SL_BP_WIDE,
    quote_hold_s: float = QUOTE_HOLD_S,
) -> Tuple[List[Trade], SimStats]:
    n = chunk.n
    paper = HonestPaperBook(strict_own_size=True)
    toxic = ToxicFillBias()
    trades: List[Trade] = []
    stats = SimStats()
    pos: Optional[Pos] = None
    cool_until = 0.0
    last_sig_side: Optional[str] = None
    last_sig_t = -1e18
    last_repeg_t = -1e18
    entry_quoting = False
    exit_quoting = False
    t_sec = chunk.wall_ms.astype(np.float64) / 1000.0
    profile = pattern.name

    for i in range(n):
        now = float(t_sec[i])
        mid = float(chunk.mid[i])
        bb = float(chunk.bb[i])
        ba = float(chunk.ba[i])
        if mid <= 0 or bb <= 0 or ba <= 0:
            continue

        bids = [{"price": bb, "size": max(float(chunk.bid_depth5[i]), SIZE_BTC)}]
        asks = [{"price": ba, "size": max(float(chunk.ask_depth5[i]), SIZE_BTC)}]
        prints: List[Dict[str, Any]] = []
        bq = float(chunk.print_buy_qty[i])
        sq = float(chunk.print_sell_qty[i])
        if bq > 0:
            prints.append({"side": "BUY", "price": ba, "size": bq})
        if sq > 0:
            prints.append({"side": "SELL", "price": bb, "size": sq})

        if pos is not None and (now - pos.entry_t) >= float(horizon_s):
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
            last_sig_side = None
            entry_quoting = False
            exit_quoting = False
            continue

        filled = paper.consume(prints, bb, ba, now)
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
                last_sig_side = None
                if entry_quoting:
                    stats.n_entry_fills += 1
                entry_quoting = False
                exit_quoting = False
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
                if exit_quoting:
                    stats.n_exit_fills += 1
                paper.kill_side("BUY")
                paper.kill_side("SELL")
                pos = None
                cool_until = now + COOLDOWN_S
                entry_quoting = False
                exit_quoting = False

        if pos is not None:
            unreal = _pnl_bp(pos.side, pos.entry_px, mid)
            if unreal <= float(sl_bp):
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
                last_sig_side = None
                entry_quoting = False
                exit_quoting = False
                continue
            if unreal >= float(tp_bp):
                pos.want_maker_exit = True

        allow_entry = pos is None and now >= cool_until
        if split_mask is not None:
            allow_entry = allow_entry and bool(split_mask[i])
        feat = float(feature[i]) if np.isfinite(feature[i]) else 0.0

        # --- maker exit quoting + optional re-peg ---
        if pos is not None and pos.want_maker_exit:
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = ba if exit_side == "SELL" else bb
            levels = asks if exit_side == "SELL" else bids
            live = paper.ask if exit_side == "SELL" else paper.bid
            if not exit_quoting:
                stats.n_exit_quote_sessions += 1
                exit_quoting = True
            rem_ttl = max(0.0, float(horizon_s) - (now - pos.entry_t))
            if live is not None and live.cancel_at is None:
                q_left = float(live.queue_left)
                o_left = float(live.own_left)
                qpx = float(live.price)
            else:
                q_left = queue_ahead(levels, exit_px, exit_side)
                o_left = SIZE_BTC
                qpx = float(exit_px)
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
            if _should_repeg(
                pattern, which="exit", now=now, last_repeg_t=last_repeg_t, p_fill=p_f
            ):
                paper.kill_side("BUY")
                paper.kill_side("SELL")
                last_repeg_t = now
                stats.n_repeg_exit += 1
            if pos.side == "BUY":
                paper.sync_quote(False, 0.0, 0.0, True, ba, SIZE_BTC, bids, asks, now)
            else:
                paper.sync_quote(True, bb, SIZE_BTC, False, 0.0, 0.0, bids, asks, now)
            continue

        # --- maker entry quoting + optional re-peg ---
        if feat > 0:
            last_sig_side = "BUY"
            last_sig_t = now
        elif feat < 0:
            last_sig_side = "SELL"
            last_sig_t = now
        hold_alive = last_sig_side is not None and (now - last_sig_t) <= float(quote_hold_s)
        want_buy = allow_entry and hold_alive and last_sig_side == "BUY"
        want_sell = allow_entry and hold_alive and last_sig_side == "SELL"

        if want_buy or want_sell:
            side = "BUY" if want_buy else "SELL"
            qpx_target = bb if side == "BUY" else ba
            levels = bids if side == "BUY" else asks
            if not entry_quoting:
                stats.n_entry_quote_sessions += 1
                entry_quoting = True
            rem_ttl = max(0.0, float(quote_hold_s) - (now - last_sig_t))
            live = paper.bid if side == "BUY" else paper.ask
            if live is not None and live.cancel_at is None:
                q_left = float(live.queue_left)
                o_left = float(live.own_left)
                qpx = float(live.price)
            else:
                q_left = queue_ahead(levels, qpx_target, side)
                o_left = SIZE_BTC
                qpx = float(qpx_target)
            opp = float(vel_buy[i] if side == "BUY" else vel_sell[i])
            p_f = estimate_p_fill(
                side=side,
                quote_px=qpx,
                bb=bb,
                ba=ba,
                queue_left=q_left,
                own_left=o_left,
                opp_vel=opp,
                rem_ttl_s=rem_ttl,
            )
            if _should_repeg(
                pattern,
                which="entry",
                now=now,
                last_repeg_t=last_repeg_t,
                p_fill=p_f,
            ):
                paper.kill_side("BUY")
                paper.kill_side("SELL")
                last_repeg_t = now
                stats.n_repeg_entry += 1
            if want_buy:
                paper.sync_quote(True, bb, SIZE_BTC, False, 0.0, 0.0, bids, asks, now)
            else:
                paper.sync_quote(False, 0.0, 0.0, True, ba, SIZE_BTC, bids, asks, now)
        elif pos is None:
            paper.sync_quote(False, 0.0, 0.0, False, 0.0, 0.0, bids, asks, now)
            if not hold_alive:
                last_sig_side = None
                last_repeg_t = -1e18
                entry_quoting = False

    if pos is not None and n > 0:
        now = float(t_sec[-1])
        mid = float(chunk.mid[-1])
        _close_force(
            trades,
            pos,
            now=now,
            mid=mid,
            exit_kind="EOD_FORCE_CROSS",
            split_mask=split_mask,
            profile=profile,
            paper=paper,
        )
    return trades, stats


def _pack_split(trades: List[Trade], stats: SimStats) -> Dict[str, Any]:
    pnls = [t.pnl_bp for t in trades]
    sc = _enrich_score(score_pnls(pnls), pnls)
    return {
        **sc,
        "p_pnl": p_value_greater_zero(pnls),
        "fill_rate_entry": stats.entry_fill_rate,
        "fill_rate_exit": stats.exit_fill_rate,
        "n_repeg": stats.n_repeg,
        "n_repeg_entry": stats.n_repeg_entry,
        "n_repeg_exit": stats.n_repeg_exit,
        "n_entry_quote_sessions": stats.n_entry_quote_sessions,
        "n_entry_fills": stats.n_entry_fills,
        "n_exit_quote_sessions": stats.n_exit_quote_sessions,
        "n_exit_fills": stats.n_exit_fills,
    }


def evaluate_pattern(
    chunk: TapeChunk,
    feature: np.ndarray,
    *,
    feature_name: str,
    horizon_s: int,
    pattern: Pattern,
    vel_buy: np.ndarray,
    vel_sell: np.ndarray,
) -> Dict[str, Any]:
    is_m, oos_m = time_split_mask(chunk.wall_ms)
    is_trades, is_stats = simulate_pfill(
        chunk,
        feature,
        horizon_s=horizon_s,
        pattern=pattern,
        vel_buy=vel_buy,
        vel_sell=vel_sell,
        split_mask=is_m,
    )
    oos_trades, oos_stats = simulate_pfill(
        chunk,
        feature,
        horizon_s=horizon_s,
        pattern=pattern,
        vel_buy=vel_buy,
        vel_sell=vel_sell,
        split_mask=oos_m,
    )
    for t in is_trades:
        t.split = "IS"
    for t in oos_trades:
        t.split = "OOS"
    is_sc = _pack_split(is_trades, is_stats)
    oos_sc = _pack_split(oos_trades, oos_stats)

    def _stable(sc: Dict[str, Any]) -> bool:
        pf = sc.get("PF")
        l3 = sc.get("leave_top3_net_bp")
        med = sc.get("median_bp")
        if pf is None or l3 is None or med is None:
            return False
        return float(pf) > 1.2 and float(l3) > 0.0 and float(med) > 0.0

    return {
        "feature": feature_name,
        "horizon_s": int(horizon_s),
        "pattern": pattern.name,
        "mode": pattern.mode,
        "scope": pattern.scope,
        "theta": pattern.theta,
        "tp_bp": TP_BP_WIDE,
        "sl_bp": SL_BP_WIDE,
        "quote_hold_s": QUOTE_HOLD_S,
        "repeg_cooldown_s": REPEG_COOLDOWN_S,
        "vel_lookback_s": VEL_LOOKBACK_S,
        "force_cross_slip_bp": FORCE_CROSS_SLIP_BP,
        "IS": is_sc,
        "OOS": oos_sc,
        "stable_IS": _stable(is_sc),
        "stable_OOS": _stable(oos_sc),
        "stable_both": _stable(is_sc) and _stable(oos_sc),
    }


def _fmt_row(r: Dict[str, Any], split: str) -> str:
    sc = r[split]
    def f(k: str, nd: int = 3) -> str:
        v = sc.get(k)
        if v is None:
            return "NA"
        if isinstance(v, float):
            return f"{v:.{nd}f}"
        return str(v)

    return (
        f"{r['feature']:24s} h={r['horizon_s']:<4d} {r['pattern']:22s} {split:3s} "
        f"N={f('N',0):>4s} WR={f('WR',3)} med={f('median_bp')} L3={f('leave_top3_net_bp')} "
        f"PF={f('PF')} DD={f('maxDD')} sum={f('sum_bp')} p={f('p_pnl',4)} "
        f"fillE={f('fill_rate_entry',3)} fillX={f('fill_rate_exit',3)} "
        f"repeg={f('n_repeg',0)}(E{f('n_repeg_entry',0)}/X{f('n_repeg_exit',0)})"
    )


def main(argv: Optional[Sequence[str]] = None) -> int:
    os.environ.setdefault("OMP_NUM_THREADS", "1")
    os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
    os.environ.setdefault("MKL_NUM_THREADS", "1")
    os.environ["DISABLE_DISCORD_NOTIFY"] = "1"

    ap = argparse.ArgumentParser(description="Isolated P_fill re-peg BT (no ledger)")
    ap.add_argument("--hours", type=float, default=168.0)
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    ap.add_argument(
        "--patterns",
        type=str,
        default="all",
        help="all | primary (baseline+fixed_10s_entry+pfill_*_both only)",
    )
    args = ap.parse_args(list(argv) if argv is not None else None)

    sha_before = _sha256(LEDGER) if LEDGER.exists() else "MISSING"
    print(f"LEDGER_SHA_BEFORE={sha_before}", flush=True)
    print(
        f"COST force_cross={FORCE_CROSS_SLIP_BP} strict_own_size=True ToxicFillBias=ON "
        f"tp={TP_BP_WIDE} sl={SL_BP_WIDE} qh={QUOTE_HOLD_S} cooldown_repeg={REPEG_COOLDOWN_S}",
        flush=True,
    )

    t0 = time.time()
    chunk = load_window_chunk(hours=float(args.hours), strict=True)
    t_sec = chunk.wall_ms.astype(np.float64) / 1000.0
    t_min = datetime.fromtimestamp(float(t_sec[0]), tz=JST)
    t_max = datetime.fromtimestamp(float(t_sec[-1]), tz=JST)
    print(
        f"TAPE rows={chunk.n} oldest={t_min.isoformat()} newest={t_max.isoformat()} "
        f"span_h={(t_sec[-1]-t_sec[0])/3600.0:.2f}",
        flush=True,
    )

    # Only the 3 target features (avoid full feature lake cost).
    print("Computing target features only...", flush=True)
    feats: Dict[str, np.ndarray] = {}
    feats.update(compute_micro_alpha_v6(chunk))
    feats.update(compute_proverb_setups(chunk))
    for name, _h in TARGETS:
        if name not in feats:
            raise KeyError(
                f"missing feature {name}; available sample={sorted(feats)[:40]}"
            )

    print("Computing opposing velocity series...", flush=True)
    vel_buy, vel_sell = _opp_velocity_series(chunk)

    patterns = build_patterns()
    if args.patterns == "primary":
        patterns = [
            p
            for p in patterns
            if p.name in ("baseline", "fixed_10s_entry")
            or (p.mode == "pfill" and p.scope == "both")
        ]

    results: List[Dict[str, Any]] = []
    for feat_name, horizon_s in TARGETS:
        feat = feats[feat_name]
        for pat in patterns:
            print(f"RUN {feat_name}@{horizon_s}s {pat.name} ...", flush=True)
            t1 = time.time()
            row = evaluate_pattern(
                chunk,
                feat,
                feature_name=feat_name,
                horizon_s=horizon_s,
                pattern=pat,
                vel_buy=vel_buy,
                vel_sell=vel_sell,
            )
            results.append(row)
            print(
                f"  done {time.time()-t1:.1f}s stable_both={row['stable_both']} "
                f"OOS PF={row['OOS'].get('PF')} L3={row['OOS'].get('leave_top3_net_bp')}",
                flush=True,
            )
            print(_fmt_row(row, "IS"), flush=True)
            print(_fmt_row(row, "OOS"), flush=True)

    # Conclusion: stable_both among pfill both / compare to baseline
    stable = [r for r in results if r["stable_both"]]
    over_repeg = []
    for r in results:
        if r["mode"] != "pfill":
            continue
        # adverse selection heuristic: high repeg + OOS med<=0 or PF<1
        oos = r["OOS"]
        if (oos.get("n_repeg") or 0) > 0 and (
            (oos.get("median_bp") is not None and float(oos["median_bp"]) <= 0)
            or (oos.get("PF") is not None and float(oos["PF"]) < 1.0)
        ):
            over_repeg.append(r)

    # best by min(IS PF, OOS PF) among stable_both; else best OOS L3 among pfill both
    best = None
    if stable:
        best = max(
            stable,
            key=lambda r: (
                min(float(r["IS"].get("PF") or 0), float(r["OOS"].get("PF") or 0)),
                min(
                    float(r["IS"].get("leave_top3_net_bp") or -1e18),
                    float(r["OOS"].get("leave_top3_net_bp") or -1e18),
                ),
            ),
        )
    pfill_both = [r for r in results if r["mode"] == "pfill" and r["scope"] == "both"]
    # boundary: first θ (descending) where OOS PF collapses vs next lower frequency
    boundary_note = ""
    by_th: Dict[float, Dict[str, Any]] = {}
    for r in pfill_both:
        th = float(r["theta"])
        by_th.setdefault(th, {"rows": []})["rows"].append(r)
    # aggregate mean OOS PF across 3 strategies
    th_summary = []
    for th in sorted(PFILL_THETAS, reverse=True):
        rows = by_th.get(th, {}).get("rows") or []
        if not rows:
            continue
        mean_pf = float(np.mean([float(x["OOS"].get("PF") or 0) for x in rows]))
        mean_repeg = float(np.mean([float(x["OOS"].get("n_repeg") or 0) for x in rows]))
        mean_med = float(np.mean([float(x["OOS"].get("median_bp") or 0) for x in rows]))
        n_stable = sum(1 for x in rows if x["stable_both"])
        th_summary.append(
            {
                "theta": th,
                "mean_oos_pf": mean_pf,
                "mean_oos_med": mean_med,
                "mean_oos_repeg": mean_repeg,
                "n_stable_both": n_stable,
            }
        )
    # adverse boundary: highest θ where mean_oos_med<=0 or mean_pf<1 while repeg high
    for s in th_summary:
        if s["mean_oos_med"] <= 0 or s["mean_oos_pf"] < 1.0:
            boundary_note = (
                f"adverse_selection_boundary_near_theta={s['theta']} "
                f"(mean_oos_pf={s['mean_oos_pf']:.3f} mean_med={s['mean_oos_med']:.3f} "
                f"mean_repeg={s['mean_oos_repeg']:.1f})"
            )
            break
    if not boundary_note and th_summary:
        # else: most aggressive (lowest θ) that still doesn't help vs baseline
        boundary_note = (
            "no hard PF<1 collapse across θ; check high-θ over-repeg vs baseline med/PF"
        )

    sha_after = _sha256(LEDGER) if LEDGER.exists() else "MISSING"
    print(f"LEDGER_SHA_AFTER={sha_after}", flush=True)
    print(f"LEDGER_SHA_MATCH={sha_before == sha_after}", flush=True)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(JST).strftime("%Y%m%d_%H%M%S")
    report = {
        "run_id": stamp,
        "hours_requested": float(args.hours),
        "tape": {
            "rows": int(chunk.n),
            "oldest_jst": t_min.isoformat(),
            "newest_jst": t_max.isoformat(),
            "span_h": float((t_sec[-1] - t_sec[0]) / 3600.0),
        },
        "cost": {
            "honest_paper_strict_own_size": True,
            "toxic_fill_bias": True,
            "force_cross_slip_bp": FORCE_CROSS_SLIP_BP,
            "tp_bp": TP_BP_WIDE,
            "sl_bp": SL_BP_WIDE,
            "quote_hold_s": QUOTE_HOLD_S,
        },
        "p_fill_def": {
            "formula": "P=clip((1-exp(-(opp_vel*rem_ttl)/need))*exp(-2*ticks_off),0,1)",
            "vel_lookback_s": VEL_LOOKBACK_S,
            "repeg_cooldown_s": REPEG_COOLDOWN_S,
            "off_bbo_decay": OFF_BBO_DECAY,
        },
        "ledger_sha_before": sha_before,
        "ledger_sha_after": sha_after,
        "ledger_sha_match": sha_before == sha_after,
        "elapsed_s": time.time() - t0,
        "peak_rss_mb": _peak_rss_mb(),
        "theta_summary_pfill_both": th_summary,
        "best_stable": best,
        "boundary_note": boundary_note,
        "n_over_repeg_adverse_rows": len(over_repeg),
        "results": results,
    }
    def _json_default(o: Any) -> Any:
        if isinstance(o, float) and (math.isinf(o) or math.isnan(o)):
            return None
        raise TypeError(type(o))

    out_path = out_dir / f"pfill_repeg_bt_{stamp}.json"
    payload = json.dumps(report, ensure_ascii=False, indent=2, default=_json_default)
    out_path.write_text(payload, encoding="utf-8")
    latest = out_dir / "pfill_repeg_bt_latest.json"
    latest.write_text(payload, encoding="utf-8")
    print(f"WROTE {out_path}", flush=True)
    print(f"BEST_STABLE={best['pattern'] if best else None} feat={best['feature'] if best else None}", flush=True)
    print(f"BOUNDARY {boundary_note}", flush=True)
    print(f"THETA_SUMMARY {json.dumps(th_summary)}", flush=True)
    return 0 if sha_before == sha_after else 2


if __name__ == "__main__":
    raise SystemExit(main())
