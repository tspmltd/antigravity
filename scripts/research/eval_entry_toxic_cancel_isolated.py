# -*- coding: utf-8 -*-
"""Isolated Backtest: Entry Toxic Flow Immediate Cancel Verification.

Tests baseline vs Pattern A, B, C across bollinger_band_reentry@900,
overheat_stall_rev@900, regime_flow_1s@900 on full liveparity_tape (50/50 IS/OOS).

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
No writes to experiment_ledger.jsonl or live/dryrun code.
Cost model: HonestPaperBook(strict_own_size=True) + ToxicFillBias + FORCE_CROSS_SLIP_BP=-1.5.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
from scipy import stats

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from antigravity.quant_pipeline.honest_paper_fill import HonestPaperBook, queue_ahead
from antigravity.quant_pipeline.liveparity import ToxicFillBias
from scripts.research.tape_feature_lab.features.micro_alpha_v6 import compute_micro_alpha_v6
from scripts.research.tape_feature_lab.features.proverb_setups import compute_proverb_setups
from scripts.research.tape_feature_lab.features.regime_flow import compute_regime_flow
from scripts.research.tape_feature_lab.loaders import (
    DEFAULT_TAPE_ROOT,
    TapeChunk,
    concat_chunks,
    iter_tape_chunks,
)
from scripts.research.tape_feature_lab.pfill import (
    PFILL_THETA,
    REPEG_COOLDOWN_S as PFILL_REPEG_COOLDOWN_S,
    VEL_LOOKBACK_S,
    estimate_p_fill,
    opp_velocity_series,
    should_exit_pfill_repeg,
)
from scripts.research.tape_feature_lab.stage1_ic import (
    FORCE_CROSS_SLIP_BP,
    score_pnls,
    time_split_mask,
)

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

JST = timezone(timedelta(hours=9))
SIZE_BTC = 0.001
COOLDOWN_S = 2.0
TP_BP_WIDE = 15.0
SL_BP_WIDE = -35.0
QUOTE_HOLD_S = 60.0
HORIZON_S = 900
PROFILE = "maker_exit_pfill_repeg_wide"
TICK_JPY = 1.0


@dataclass
class Pos:
    side: str
    entry_px: float
    entry_t: float
    entry_i: int
    want_maker_exit: bool = False


@dataclass
class Trade:
    side: str
    entry_t: float
    exit_t: float
    entry_px: float
    exit_px: float
    pnl_bp: float
    hold_s: float
    exit_kind: str
    split: str
    pattern: str


def _pnl_bp(side: str, entry: float, exit_px: float) -> float:
    if side == "BUY":
        return (exit_px - entry) / entry * 1e4
    return (entry - exit_px) / entry * 1e4


def _adverse_cross_px(side: str, mid: float, slip_bp: float = FORCE_CROSS_SLIP_BP) -> float:
    adv = abs(float(slip_bp))
    if side == "BUY":
        return mid * (1.0 - adv / 1e4)
    return mid * (1.0 + adv / 1e4)


def _mid_mom_1s(mid: np.ndarray, i: int, lag: int = 5) -> float:
    if i < lag or mid[i - lag] <= 0:
        return 0.0
    return float((mid[i] - mid[i - lag]) / mid[i - lag] * 1e4)


def _toxic_decide(toxic: ToxicFillBias, chunk: TapeChunk, i: int, side: str) -> Any:
    mom = _mid_mom_1s(chunk.mid, i)
    tape_adv = float(chunk.print_sell_qty[i] if side == "BUY" else chunk.print_buy_qty[i])
    return toxic.decide(side, mid_mom_1s_bp=mom, adverse_tape=tape_adv, queue_depleted=True)


def p_value_greater_zero(pnls: Sequence[float]) -> float:
    arr = np.asarray([x for x in pnls if math.isfinite(float(x))], dtype=float)
    if arr.size < 2:
        return 1.0
    res = stats.ttest_1samp(arr, 0.0, alternative="greater")
    if res.pvalue is None or np.isnan(res.pvalue):
        return 1.0
    return float(res.pvalue)


def simulate_toxic_cancel_strategy(
    chunk: TapeChunk,
    feature: np.ndarray,
    *,
    split_mask: Optional[np.ndarray],
    pattern: str,
    horizon_s: int = HORIZON_S,
    tp_bp: float = TP_BP_WIDE,
    sl_bp: float = SL_BP_WIDE,
    quote_hold_s: float = QUOTE_HOLD_S,
    pfill_theta: float = PFILL_THETA,
    pfill_cd: float = PFILL_REPEG_COOLDOWN_S,
    vel_lookback_s: float = VEL_LOOKBACK_S,
) -> Tuple[List[Trade], int, int]:
    """Simulate strategy with different entry toxic cancel patterns.

    Patterns:
      - 'baseline': qh=60s fixed wait, no entry cancel.
      - 'plan_a': opp_vel burst cancel (>= 2.5x base, min 0.5 BTC/s).
      - 'plan_b': BBO drift cancel (ticks_off >= 1).
      - 'plan_c': plan_a OR plan_b.

    Returns:
      (trades, n_signal_events, n_entry_fills)
    """
    n = chunk.n
    paper = HonestPaperBook(strict_own_size=True)
    toxic = ToxicFillBias()
    trades: List[Trade] = []
    pos: Optional[Pos] = None
    cool_until = 0.0

    last_sig_side: Optional[str] = None
    last_sig_t = -1e18
    entry_quote_px = 0.0
    entry_opp_vel_base = 0.0
    last_exit_repeg_t = -1e18

    n_signal_events = 0
    n_entry_fills = 0

    t_sec = chunk.wall_ms.astype(np.float64) / 1000.0
    vel_buy, vel_sell = opp_velocity_series(
        t_sec, chunk.print_buy_qty, chunk.print_sell_qty, lookback_s=vel_lookback_s
    )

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

        # --- hard horizon: FORCE_CROSS ---
        if pos is not None and (now - pos.entry_t) >= float(horizon_s):
            exit_px = _adverse_cross_px(pos.side, mid, FORCE_CROSS_SLIP_BP)
            sp_tag = "IS" if (split_mask is not None and bool(split_mask[pos.entry_i])) else "OOS"
            trades.append(
                Trade(
                    side=pos.side,
                    entry_t=pos.entry_t,
                    exit_t=now,
                    entry_px=pos.entry_px,
                    exit_px=exit_px,
                    pnl_bp=_pnl_bp(pos.side, pos.entry_px, exit_px),
                    hold_s=now - pos.entry_t,
                    exit_kind="HORIZON_FORCE_CROSS",
                    split=sp_tag,
                    pattern=pattern,
                )
            )
            paper.kill_side("BUY")
            paper.kill_side("SELL")
            pos = None
            cool_until = now + COOLDOWN_S
            last_sig_side = None
            continue

        # --- consume maker fills ---
        filled = paper.consume(prints, bb, ba, now)
        for order, hit in filled:
            dec = _toxic_decide(toxic, chunk, i, order.side)
            if not dec.allow:
                continue
            fill_px = float(order.price)
            fill_px, _ = toxic.apply_px_shift(order.side, fill_px, dec.fill_px_shift_bp)

            if pos is None:
                # Entry fill
                pos = Pos(side=order.side, entry_px=fill_px, entry_t=now, entry_i=i)
                n_entry_fills += 1
                paper.kill_side("BUY")
                paper.kill_side("SELL")
                last_sig_side = None
            elif order.side != pos.side:
                # Maker exit fill
                kind = "TP_MAKER_EXIT" if pos.want_maker_exit else f"EXIT_{hit}"
                sp_tag = "IS" if (split_mask is not None and bool(split_mask[pos.entry_i])) else "OOS"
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
                        split=sp_tag,
                        pattern=pattern,
                    )
                )
                paper.kill_side("BUY")
                paper.kill_side("SELL")
                pos = None
                cool_until = now + COOLDOWN_S

        # --- SL force-cross; TP arms maker exit ---
        if pos is not None:
            unreal = _pnl_bp(pos.side, pos.entry_px, mid)
            if unreal <= float(sl_bp):
                exit_px = _adverse_cross_px(pos.side, mid, FORCE_CROSS_SLIP_BP)
                sp_tag = "IS" if (split_mask is not None and bool(split_mask[pos.entry_i])) else "OOS"
                trades.append(
                    Trade(
                        side=pos.side,
                        entry_t=pos.entry_t,
                        exit_t=now,
                        entry_px=pos.entry_px,
                        exit_px=exit_px,
                        pnl_bp=_pnl_bp(pos.side, pos.entry_px, exit_px),
                        hold_s=now - pos.entry_t,
                        exit_kind="SL_FORCE_CROSS",
                        split=sp_tag,
                        pattern=pattern,
                    )
                )
                paper.kill_side("BUY")
                paper.kill_side("SELL")
                pos = None
                cool_until = now + COOLDOWN_S
                last_sig_side = None
                continue
            if unreal >= float(tp_bp):
                pos.want_maker_exit = True

        # --- Exit Re-peg management ---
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
            rem_ttl = max(0.0, float(horizon_s) - (now - pos.entry_t))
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
            if should_exit_pfill_repeg(
                p_f,
                now=now,
                last_repeg_t=last_exit_repeg_t,
                theta=pfill_theta,
                cooldown_s=pfill_cd,
            ):
                paper.kill_side("BUY")
                paper.kill_side("SELL")
                last_exit_repeg_t = now

            if pos.side == "BUY":
                paper.sync_quote(False, 0.0, 0.0, True, ba, SIZE_BTC, bids, asks, now)
            else:
                paper.sync_quote(True, bb, SIZE_BTC, False, 0.0, 0.0, bids, asks, now)
            continue

        # --- Entry Quoting & Toxic Cancel Logic ---
        allow_entry = pos is None and now >= cool_until
        if split_mask is not None:
            allow_entry = allow_entry and bool(split_mask[i])
        feat = float(feature[i]) if np.isfinite(feature[i]) else 0.0

        # Trigger new signal
        if feat > 0 and allow_entry and last_sig_side is None:
            last_sig_side = "BUY"
            last_sig_t = now
            entry_quote_px = bb
            entry_opp_vel_base = float(vel_sell[i])
            n_signal_events += 1
        elif feat < 0 and allow_entry and last_sig_side is None:
            last_sig_side = "SELL"
            last_sig_t = now
            entry_quote_px = ba
            entry_opp_vel_base = float(vel_buy[i])
            n_signal_events += 1

        hold_alive = (
            last_sig_side is not None
            and (now - last_sig_t) <= float(quote_hold_s)
            and allow_entry
        )

        if hold_alive:
            cur_side = last_sig_side
            cur_opp_vel = float(vel_sell[i] if cur_side == "BUY" else vel_buy[i])

            # Toxic burst cancel conditions
            toxic_cancel = False
            if pattern == "plan_a":
                # Opposing velocity burst (>= 2.5x entry baseline and >= 0.5 BTC/s)
                burst_th = max(2.5 * entry_opp_vel_base, 0.50)
                if cur_opp_vel >= burst_th:
                    toxic_cancel = True
            elif pattern == "plan_b":
                # BBO drift (ticks_off >= 1.0): quote left behind
                if cur_side == "BUY":
                    drift = max(0.0, (bb - entry_quote_px) / TICK_JPY)
                else:
                    drift = max(0.0, (entry_quote_px - ba) / TICK_JPY)
                if drift >= 1.0:
                    toxic_cancel = True
            elif pattern == "plan_c":
                # Composite: plan_a OR plan_b
                burst_th = max(2.5 * entry_opp_vel_base, 0.50)
                if cur_side == "BUY":
                    drift = max(0.0, (bb - entry_quote_px) / TICK_JPY)
                else:
                    drift = max(0.0, (entry_quote_px - ba) / TICK_JPY)
                if cur_opp_vel >= burst_th or drift >= 1.0:
                    toxic_cancel = True

            if toxic_cancel:
                # Immediate entry cancel
                paper.kill_side("BUY")
                paper.kill_side("SELL")
                last_sig_side = None
                cool_until = now + COOLDOWN_S
            else:
                if cur_side == "BUY":
                    paper.sync_quote(True, entry_quote_px, SIZE_BTC, False, 0.0, 0.0, bids, asks, now)
                else:
                    paper.sync_quote(False, 0.0, 0.0, True, entry_quote_px, SIZE_BTC, bids, asks, now)
        elif pos is None:
            paper.sync_quote(False, 0.0, 0.0, False, 0.0, 0.0, bids, asks, now)
            if not hold_alive:
                last_sig_side = None

    # End of data: force close any open position
    if pos is not None and n > 0:
        now = float(t_sec[-1])
        mid = float(chunk.mid[-1])
        exit_px = _adverse_cross_px(pos.side, mid, FORCE_CROSS_SLIP_BP)
        sp_tag = "IS" if (split_mask is not None and bool(split_mask[pos.entry_i])) else "OOS"
        trades.append(
            Trade(
                side=pos.side,
                entry_t=pos.entry_t,
                exit_t=now,
                entry_px=pos.entry_px,
                exit_px=exit_px,
                pnl_bp=_pnl_bp(pos.side, pos.entry_px, exit_px),
                hold_s=now - pos.entry_t,
                exit_kind="EOD_FORCE_CROSS",
                split=sp_tag,
                pattern=pattern,
            )
        )

    return trades, n_signal_events, n_entry_fills


def calc_scorecard(trades: List[Trade], total_signals: int) -> Dict[str, Any]:
    pnls = [t.pnl_bp for t in trades]
    sc = score_pnls(pnls)
    n = int(sc.get("N") or 0)
    arr = [float(x) for x in pnls if math.isfinite(float(x))]
    wr = (sum(1 for x in arr if x > 0) / len(arr)) if arr else 0.0
    sc["WR"] = wr
    sc["fill_rate"] = (n / total_signals) if total_signals > 0 else 0.0
    sc["total_signals"] = total_signals
    sc["p_pnl"] = p_value_greater_zero(pnls)

    # Exit breakdown
    exits: Dict[str, int] = {}
    for t in trades:
        exits[t.exit_kind] = exits.get(t.exit_kind, 0) + 1
    sc["exit_kinds"] = exits
    return sc


def main() -> int:
    t0 = time.time()
    ts_jst = datetime.now(JST).isoformat()
    print(f"=== Isolated Toxic Cancel Backtest Start ({ts_jst}) ===", flush=True)

    # 1. Load full tape
    print("[1/4] Loading full liveparity_tape...", flush=True)
    chunks = list(iter_tape_chunks(DEFAULT_TAPE_ROOT, since_wall_ms=0, strict=False))
    if not chunks:
        print("ERROR: No tape chunks loaded!", file=sys.stderr)
        return 1
    chunk = concat_chunks(chunks)
    print(
        f"Loaded full tape: {chunk.n:,} rows across {len(chunks)} files. "
        f"Span: {datetime.fromtimestamp(chunk.wall_ms[0]/1000, tz=JST)} -> "
        f"{datetime.fromtimestamp(chunk.wall_ms[-1]/1000, tz=JST)}",
        flush=True,
    )

    # 2. Compute 50/50 IS/OOS split
    is_mask, oos_mask = time_split_mask(chunk.wall_ms)
    print(f"Split: IS rows={int(np.sum(is_mask)):,}, OOS rows={int(np.sum(oos_mask)):,}", flush=True)

    # 3. Compute the 3 target features
    print("[2/4] Computing features...", flush=True)
    feats: Dict[str, np.ndarray] = {}

    t_f = time.time()
    v6 = compute_micro_alpha_v6(chunk)
    feats["bollinger_band_reentry"] = v6["bollinger_band_reentry"]
    print(f" - bollinger_band_reentry computed in {time.time()-t_f:.1f}s", flush=True)

    t_f = time.time()
    prov = compute_proverb_setups(chunk)
    feats["overheat_stall_rev"] = prov["overheat_stall_rev"]
    print(f" - overheat_stall_rev computed in {time.time()-t_f:.1f}s", flush=True)

    t_f = time.time()
    rf = compute_regime_flow(chunk)
    feats["regime_flow_1s"] = rf["regime_flow_1s"]
    print(f" - regime_flow_1s computed in {time.time()-t_f:.1f}s", flush=True)

    # 4. Run simulations across strategies and patterns
    print("[3/4] Running simulations across patterns...", flush=True)
    strategies = ["bollinger_band_reentry", "overheat_stall_rev", "regime_flow_1s"]
    patterns = ["baseline", "plan_a", "plan_b", "plan_c"]

    results: Dict[str, Dict[str, Any]] = {}

    for strat in strategies:
        results[strat] = {}
        feat = feats[strat]
        for pat in patterns:
            # IS run
            trades_is, sig_is, fill_is = simulate_toxic_cancel_strategy(
                chunk, feat, split_mask=is_mask, pattern=pat
            )
            sc_is = calc_scorecard(trades_is, sig_is)

            # OOS run
            trades_oos, sig_oos, fill_oos = simulate_toxic_cancel_strategy(
                chunk, feat, split_mask=oos_mask, pattern=pat
            )
            sc_oos = calc_scorecard(trades_oos, sig_oos)

            results[strat][pat] = {
                "IS": sc_is,
                "OOS": sc_oos,
                "trades_is_count": len(trades_is),
                "trades_oos_count": len(trades_oos),
            }
            print(
                f"[{strat} | {pat:8s}] "
                f"IS : N={sc_is['N']:3d} fill={sc_is['fill_rate']:.1%} WR={sc_is['WR']:.1%} "
                f"med={sc_is['median_bp']:+6.2f} L3={sc_is['leave_top3_net_bp']:+7.2f} PF={sc_is['PF']:.3f} sum={sc_is['sum_bp']:+7.2f} | "
                f"OOS: N={sc_oos['N']:3d} fill={sc_oos['fill_rate']:.1%} WR={sc_oos['WR']:.1%} "
                f"med={sc_oos['median_bp']:+6.2f} L3={sc_oos['leave_top3_net_bp']:+7.2f} PF={sc_oos['PF']:.3f} sum={sc_oos['sum_bp']:+7.2f}",
                flush=True,
            )

    # 5. Output results to isolated artifact/data directory
    print("[4/4] Saving results...", flush=True)
    out_dir = Path("/home/azureuser/antigravity/data/mm_research/toxic_cancel_isolated")
    out_dir.mkdir(parents=True, exist_ok=True)
    run_id = datetime.now(JST).strftime("%Y%m%d_%H%M%S")
    out_path = out_dir / f"toxic_cancel_eval_{run_id}.json"

    report = {
        "ts_jst": ts_jst,
        "run_id": run_id,
        "elapsed_s": round(time.time() - t0, 1),
        "total_rows": chunk.n,
        "total_files": len(chunks),
        "strategies": strategies,
        "patterns": {
            "baseline": "qh=60s fixed, no entry cancel",
            "plan_a": "opp_vel burst cancel (>= 2.5x base, min 0.5 BTC/s)",
            "plan_b": "BBO drift cancel (ticks_off >= 1.0)",
            "plan_c": "composite (plan_a OR plan_b)",
        },
        "results": results,
    }
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved report to: {out_path}", flush=True)
    print(f"=== Isolated Toxic Cancel Backtest Complete in {time.time()-t0:.1f}s ===", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
