# -*- coding: utf-8 -*-
"""Stage2 — independent TF_ entry hypotheses on liveparity tape (strict paper).

Profiles:
  - maker_patient: Maker entry (QUOTE_HOLD=60s) + Maker TP exit; SL/horizon FORCE_CROSS -1.5
    knobs TP=+8 / SL=-20
  - maker_patient_wide: same Maker path; knobs TP=+15 / SL=-35 (overheat 72h IS+OOS stable)
  - maker_repeg_wide: Maker entry TP=+15 / SL=-35; every 10s cancel→rejoin current bb/ba queue tail
  - maker_exit_pfill_repeg_wide: Maker entry like patient_wide; exit TP only P_fill<0.50
    (CD=2.5s) cancel→rejoin bb/ba queue tail (BT-stable exit_only)
  - taker_entry_maker_exit: Taker entry (-1.5) + Maker TP/near-horizon exit; SL/horizon FORCE_CROSS -1.5
    knobs TP=+8 / SL=-20

Simulator: HonestPaperBook(strict_own_size=True) + ToxicFillBias + FORCE_CROSS=-1.5.
No CH_* clones. No elite-lane injection. LIVE=OFF.
WIRE=NO ENFORCE=0 AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
from scipy import stats

from antigravity.quant_pipeline.honest_paper_fill import HonestPaperBook, queue_ahead
from antigravity.quant_pipeline.liveparity import ToxicFillBias

from scripts.research.tape_feature_lab.features import compute_all_features
from scripts.research.tape_feature_lab.loaders import DEFAULT_TAPE_ROOT, TapeChunk
from scripts.research.tape_feature_lab.pfill import (
    PFILL_THETA,
    REPEG_COOLDOWN_S as PFILL_REPEG_COOLDOWN_S,
    VEL_LOOKBACK_S,
    estimate_p_fill,
    opp_velocity_series,
    should_exit_pfill_repeg,
)
from scripts.research.tape_feature_lab.queue_io import QueueItem, upsert_queue_item
from scripts.research.tape_feature_lab.schema import assert_no_leak_feature_name
from scripts.research.tape_feature_lab.stage1_ic import (
    DEFAULT_OUT_DIR,
    FORCE_CROSS_SLIP_BP,
    score_pnls,
    time_split_mask,
)

JST = timezone(timedelta(hours=9))
SIZE_BTC = 0.001
PASS_MIN_N = 30
PASS_MIN_MED = 0.0
PASS_MIN_L3 = 0.0
PASS_MIN_PF = 1.2
PASS_MAX_P = 0.05
MAX_STAGE2_HYPS = 6  # leave room for v2 experience features in one cycle
# Phase C: reserve Stage2 slots so auto Stage1 passers are not always crowded out
AUTO_RESERVED_SLOTS = 2  # fill up to this many auto hyps when available
HAND_MAX_SLOTS = MAX_STAGE2_HYPS - AUTO_RESERVED_SLOTS  # 4 when defaults

# Trend-capable exit/entry thresholds (no TP force-cross self-destruct)
# maker_patient: 72h sensitivity qh=60 / TP=+8 / SL=-20
# maker_patient_wide: overheat_stall_rev IS+OOS stable qh=60 / TP=+15 / SL=-35
TP_BP = 8.0
SL_BP = -20.0
TP_BP_WIDE = 15.0
SL_BP_WIDE = -35.0
COOLDOWN_S = 2.0
QUOTE_HOLD_S = 60.0  # maker entry TTL (all maker_* profiles)
MAKER_EXIT_LEAD_S = 10.0  # taker_entry_maker_exit: start maker exit this long before horizon
REPEG_INTERVAL_S = 10.0  # maker_repeg_wide: cancel→rejoin BBO queue tail

PROFILE_MAKER_PATIENT = "maker_patient"
PROFILE_MAKER_PATIENT_WIDE = "maker_patient_wide"
PROFILE_MAKER_REPEG_WIDE = "maker_repeg_wide"
PROFILE_MAKER_EXIT_PFILL_REPEG_WIDE = "maker_exit_pfill_repeg_wide"
PROFILE_TAKER_ENTRY_MAKER_EXIT = "taker_entry_maker_exit"
DEFAULT_PROFILES: Tuple[str, ...] = (
    PROFILE_MAKER_PATIENT,
    PROFILE_MAKER_PATIENT_WIDE,
    PROFILE_MAKER_REPEG_WIDE,
    PROFILE_MAKER_EXIT_PFILL_REPEG_WIDE,
    PROFILE_TAKER_ENTRY_MAKER_EXIT,
)
MAKER_ENTRY_PROFILES: Tuple[str, ...] = (
    PROFILE_MAKER_PATIENT,
    PROFILE_MAKER_PATIENT_WIDE,
    PROFILE_MAKER_REPEG_WIDE,
    PROFILE_MAKER_EXIT_PFILL_REPEG_WIDE,
)
WIDE_PROFILES: Tuple[str, ...] = (
    PROFILE_MAKER_PATIENT_WIDE,
    PROFILE_MAKER_REPEG_WIDE,
    PROFILE_MAKER_EXIT_PFILL_REPEG_WIDE,
)


def profile_knobs(profile: str) -> Dict[str, float]:
    """Per-profile TP/SL/quote-hold. SL/horizon always FORCE_CROSS -1.5 regardless."""
    if profile in WIDE_PROFILES:
        out = {
            "tp_bp": float(TP_BP_WIDE),
            "sl_bp": float(SL_BP_WIDE),
            "quote_hold_s": float(QUOTE_HOLD_S),
        }
        if profile == PROFILE_MAKER_REPEG_WIDE:
            out["repeg_interval_s"] = float(REPEG_INTERVAL_S)
        if profile == PROFILE_MAKER_EXIT_PFILL_REPEG_WIDE:
            out["pfill_theta"] = float(PFILL_THETA)
            out["repeg_cooldown_s"] = float(PFILL_REPEG_COOLDOWN_S)
            out["vel_lookback_s"] = float(VEL_LOOKBACK_S)
        return out
    if profile in (PROFILE_MAKER_PATIENT, PROFILE_TAKER_ENTRY_MAKER_EXIT):
        return {
            "tp_bp": float(TP_BP),
            "sl_bp": float(SL_BP),
            "quote_hold_s": float(QUOTE_HOLD_S),
        }
    raise ValueError(f"unknown profile={profile!r}; expected one of {DEFAULT_PROFILES}")

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

DEFAULT_LEDGER = (
    Path(__file__).resolve().parents[3] / "data" / "audit" / "experiment_ledger.jsonl"
)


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
    split: str = ""
    profile: str = ""


@dataclass
class Pos:
    side: str
    entry_px: float
    entry_t: float
    entry_i: int
    want_maker_exit: bool = False


def _pnl_bp(side: str, entry: float, exit_px: float) -> float:
    if side == "BUY":
        return (exit_px - entry) / entry * 1e4
    return (entry - exit_px) / entry * 1e4


def _adverse_cross_px(side: str, mid: float, slip_bp: float = FORCE_CROSS_SLIP_BP) -> float:
    adv = abs(float(slip_bp))
    if side == "BUY":
        return mid * (1.0 - adv / 1e4)
    return mid * (1.0 + adv / 1e4)


def _taker_entry_px(side: str, mid: float, slip_bp: float = FORCE_CROSS_SLIP_BP) -> float:
    """Marketable-limit entry: BUY pays up, SELL sells down."""
    adv = abs(float(slip_bp))
    if side == "BUY":
        return mid * (1.0 + adv / 1e4)
    return mid * (1.0 - adv / 1e4)


def _mid_mom_1s(mid: np.ndarray, i: int, lag: int = 5) -> float:
    if i < lag or mid[i - lag] <= 0:
        return 0.0
    return float((mid[i] - mid[i - lag]) / mid[i - lag] * 1e4)


def _split_tag(split_mask: Optional[np.ndarray], entry_i: int) -> str:
    if split_mask is None:
        return ""
    return "IS" if bool(split_mask[entry_i]) else "OOS"


def _toxic_decide(
    toxic: ToxicFillBias,
    chunk: TapeChunk,
    i: int,
    side: str,
) -> Any:
    mom = _mid_mom_1s(chunk.mid, i)
    if side == "BUY":
        tape_adv = float(chunk.print_sell_qty[i])
    else:
        tape_adv = float(chunk.print_buy_qty[i])
    return toxic.decide(
        side,
        mid_mom_1s_bp=mom,
        adverse_tape=tape_adv,
        queue_depleted=True,
    )


def oos_gate(sc: Dict[str, Any], p_value: float) -> bool:
    n = int(sc.get("N") or 0)
    med = sc.get("median_bp")
    l3 = sc.get("leave_top3_net_bp")
    pf = sc.get("PF")
    if n < PASS_MIN_N:
        return False
    if med is None or not (float(med) > PASS_MIN_MED):
        return False
    if l3 is None or not (float(l3) > PASS_MIN_L3):
        return False
    if pf is None or not math.isfinite(float(pf)) or not (float(pf) > PASS_MIN_PF):
        return False
    if p_value >= PASS_MAX_P:
        return False
    return True


def p_value_greater_zero(pnls: Sequence[float]) -> float:
    arr = np.asarray([x for x in pnls if math.isfinite(float(x))], dtype=float)
    if arr.size < 2:
        return 1.0
    res = stats.ttest_1samp(arr, 0.0, alternative="greater")
    if res.pvalue is None or np.isnan(res.pvalue):
        return 1.0
    return float(res.pvalue)


def _cand_sort_key(c: Dict[str, Any]) -> Tuple[int, float]:
    """Higher streak / L3 first (auto sub-list)."""
    return (
        -int(c.get("forward_pass_streak") or 0),
        -float((c.get("stage1_oos") or {}).get("leave_top3_net_bp") or -1e18),
    )


def select_stage1_passers(
    stage1_report: Dict[str, Any],
    *,
    max_hyps: int = MAX_STAGE2_HYPS,
    auto_reserved: int = AUTO_RESERVED_SLOTS,
) -> List[Dict[str, Any]]:
    """Pick Stage1 OOS passers for Stage2.

    Phase C: if any auto passers exist, reserve up to ``auto_reserved`` slots
    (default 2) for them (streak → Stage1 L3). Remaining slots go to hand-written
    features (L3 order). Total always ``<= max_hyps``.
    """
    try:
        from scripts.research.tape_feature_lab.auto_gen.lifecycle import max_forward_streak
    except Exception:  # pragma: no cover
        def max_forward_streak(feat: str) -> int:  # type: ignore
            return 0

    cands: List[Dict[str, Any]] = []
    for row in stage1_report.get("results") or []:
        if not row.get("any_oos_pass"):
            continue
        passing = [h for h in (row.get("horizons") or []) if h.get("OOS_pass")]
        best = None
        if passing:
            best = max(
                passing,
                key=lambda e: float((e.get("OOS") or {}).get("leave_top3_net_bp") or -1e18),
            )
        elif row.get("best_horizon"):
            best = row["best_horizon"]
        if best is None:
            continue
        feat = str(row.get("feature") or "")
        assert_no_leak_feature_name(feat)
        origin = str(row.get("origin") or ("auto" if feat.startswith("auto_") else "hand"))
        streak = int(max_forward_streak(feat)) if origin == "auto" else 0
        cands.append(
            {
                "feature": feat,
                "origin": origin,
                "forward_pass_streak": streak,
                "horizon_s": int(best.get("horizon_s") or 60),
                "stage1_oos": best.get("OOS") or {},
            }
        )

    max_hyps = max(0, int(max_hyps))
    if max_hyps == 0:
        return []

    hand = [c for c in cands if c.get("origin") != "auto"]
    auto = [c for c in cands if c.get("origin") == "auto"]
    hand.sort(
        key=lambda c: -float((c.get("stage1_oos") or {}).get("leave_top3_net_bp") or -1e18)
    )
    auto.sort(key=_cand_sort_key)

    reserve = min(max(0, int(auto_reserved)), max_hyps)
    n_auto_take = min(len(auto), reserve) if auto else 0
    hand_cap = max_hyps - n_auto_take
    # If fewer hand than hand_cap, fill remainder with extra auto (still ≤ max_hyps)
    selected_hand = hand[:hand_cap]
    selected_auto = auto[:n_auto_take]
    remaining = max_hyps - len(selected_hand) - len(selected_auto)
    if remaining > 0 and len(auto) > n_auto_take:
        selected_auto = auto[: n_auto_take + remaining]

    # Preserve hand-first ordering in the returned list for readability / ledger
    out = list(selected_hand) + list(selected_auto)
    return out[:max_hyps]


def _enrich_score(sc: Dict[str, Any], pnls: Sequence[float]) -> Dict[str, Any]:
    out = dict(sc)
    arr = [float(x) for x in pnls if math.isfinite(float(x))]
    out["WR"] = (sum(1 for x in arr if x > 0) / len(arr)) if arr else None
    return out


def _exit_kinds(trades: Sequence[Trade]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for t in trades:
        out[t.exit_kind] = out.get(t.exit_kind, 0) + 1
    return dict(sorted(out.items()))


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
    cool_until: float,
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


def simulate_feature_strategy(
    chunk: TapeChunk,
    feature: np.ndarray,
    *,
    horizon_s: int,
    split_mask: Optional[np.ndarray] = None,
    profile: str = PROFILE_MAKER_PATIENT,
    tp_bp: Optional[float] = None,
    sl_bp: Optional[float] = None,
    quote_hold_s: Optional[float] = None,
    maker_exit_lead_s: float = MAKER_EXIT_LEAD_S,
) -> List[Trade]:
    """Single-position strategy for one execution profile.

    Maker exits (TP / near-horizon) go through HonestPaperBook + ToxicFillBias.
    SL and hard horizon always pay FORCE_CROSS -1.5. No free 0bp exit.
    TP/SL/qh default from profile_knobs(profile); explicit overrides allowed.
    """
    if profile not in DEFAULT_PROFILES:
        raise ValueError(f"unknown profile={profile!r}; expected one of {DEFAULT_PROFILES}")
    knobs = profile_knobs(profile)
    tp_bp = float(knobs["tp_bp"] if tp_bp is None else tp_bp)
    sl_bp = float(knobs["sl_bp"] if sl_bp is None else sl_bp)
    quote_hold_s = float(knobs["quote_hold_s"] if quote_hold_s is None else quote_hold_s)

    n = chunk.n
    paper = HonestPaperBook(strict_own_size=True)
    toxic = ToxicFillBias()
    trades: List[Trade] = []
    pos: Optional[Pos] = None
    cool_until = 0.0
    last_sig_side: Optional[str] = None
    last_sig_t = -1e18
    last_repeg_t = -1e18
    last_exit_repeg_t = -1e18
    t_sec = chunk.wall_ms.astype(np.float64) / 1000.0
    is_maker_entry = profile in MAKER_ENTRY_PROFILES
    is_taker_entry = profile == PROFILE_TAKER_ENTRY_MAKER_EXIT
    is_repeg = profile == PROFILE_MAKER_REPEG_WIDE
    is_exit_pfill_repeg = profile == PROFILE_MAKER_EXIT_PFILL_REPEG_WIDE
    repeg_interval_s = float(knobs.get("repeg_interval_s") or REPEG_INTERVAL_S)
    pfill_theta = float(knobs.get("pfill_theta") or PFILL_THETA)
    pfill_cd = float(knobs.get("repeg_cooldown_s") or PFILL_REPEG_COOLDOWN_S)
    vel_buy = vel_sell = None
    if is_exit_pfill_repeg:
        vel_buy, vel_sell = opp_velocity_series(
            t_sec,
            chunk.print_buy_qty,
            chunk.print_sell_qty,
            lookback_s=float(knobs.get("vel_lookback_s") or VEL_LOOKBACK_S),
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

        # --- hard horizon: FORCE_CROSS (no free exit) ---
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
                cool_until=cool_until,
            )
            last_sig_side = None
            continue

        # --- consume maker fills (entry or exit) ---
        filled = paper.consume(prints, bb, ba, now)
        for order, hit in filled:
            dec = _toxic_decide(toxic, chunk, i, order.side)
            if not dec.allow:
                continue
            fill_px = float(order.price)
            fill_px, _ = toxic.apply_px_shift(order.side, fill_px, dec.fill_px_shift_bp)

            if pos is None:
                # entry fill (maker_patient only)
                if not is_maker_entry:
                    continue
                pos = Pos(side=order.side, entry_px=fill_px, entry_t=now, entry_i=i)
                paper.kill_side("BUY")
                paper.kill_side("SELL")
                last_sig_side = None
            elif order.side != pos.side:
                # maker exit fill
                kind = "TP_MAKER_EXIT" if pos.want_maker_exit else f"EXIT_{hit}"
                # near-horizon maker exit tagging
                if pos.want_maker_exit and (now - pos.entry_t) >= max(
                    0.0, float(horizon_s) - float(maker_exit_lead_s) - 1e-9
                ):
                    if _pnl_bp(pos.side, pos.entry_px, mid) < float(tp_bp):
                        kind = "HORIZON_MAKER_EXIT"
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

        # --- SL force-cross; TP arms maker exit (never TP force-cross) ---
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
                    cool_until=cool_until,
                )
                last_sig_side = None
                continue
            held = now - pos.entry_t
            near_horizon = held >= max(0.0, float(horizon_s) - float(maker_exit_lead_s))
            # TP → Maker exit. Profile B also arms Maker exit near horizon.
            if unreal >= float(tp_bp):
                pos.want_maker_exit = True
            elif is_taker_entry and near_horizon:
                pos.want_maker_exit = True

        # --- quoting ---
        allow_entry = pos is None and now >= cool_until
        if split_mask is not None:
            allow_entry = allow_entry and bool(split_mask[i])
        feat = float(feature[i]) if np.isfinite(feature[i]) else 0.0

        if pos is not None and pos.want_maker_exit:
            # Maker exit: flatten via opposite join (+ optional exit-only P_fill re-peg)
            if is_exit_pfill_repeg and vel_buy is not None and vel_sell is not None:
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
                # sell to exit → join ask
                paper.sync_quote(False, 0.0, 0.0, True, ba, SIZE_BTC, bids, asks, now)
            else:
                paper.sync_quote(True, bb, SIZE_BTC, False, 0.0, 0.0, bids, asks, now)
            continue

        if is_taker_entry:
            # Immediate taker entry on signal (no maker wait)
            if allow_entry and feat > 0:
                entry_px = _taker_entry_px("BUY", mid, FORCE_CROSS_SLIP_BP)
                pos = Pos(side="BUY", entry_px=entry_px, entry_t=now, entry_i=i)
                paper.kill_side("BUY")
                paper.kill_side("SELL")
            elif allow_entry and feat < 0:
                entry_px = _taker_entry_px("SELL", mid, FORCE_CROSS_SLIP_BP)
                pos = Pos(side="SELL", entry_px=entry_px, entry_t=now, entry_i=i)
                paper.kill_side("BUY")
                paper.kill_side("SELL")
            else:
                paper.sync_quote(False, 0.0, 0.0, False, 0.0, 0.0, bids, asks, now)
            continue

        # maker_* entry quoting (patient / patient_wide / repeg_wide)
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
            # maker_repeg_wide: every REPEG_INTERVAL_S, hard-cancel then rejoin
            # current BBO queue tail (never keep stale queue_ahead snapshot).
            if is_repeg and (now - last_repeg_t) >= float(repeg_interval_s):
                paper.kill_side("BUY")
                paper.kill_side("SELL")
                last_repeg_t = now
            if want_buy:
                paper.sync_quote(True, bb, SIZE_BTC, False, 0.0, 0.0, bids, asks, now)
            else:
                paper.sync_quote(False, 0.0, 0.0, True, ba, SIZE_BTC, bids, asks, now)
        elif pos is None:
            paper.sync_quote(False, 0.0, 0.0, False, 0.0, 0.0, bids, asks, now)
            if not hold_alive:
                last_sig_side = None
                last_repeg_t = -1e18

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
            cool_until=cool_until,
        )
    return trades


def evaluate_hypothesis(
    chunk: TapeChunk,
    feature_name: str,
    feature: np.ndarray,
    horizon_s: int,
    *,
    profile: str = PROFILE_MAKER_PATIENT,
) -> Dict[str, Any]:
    knobs = profile_knobs(profile)
    is_m, oos_m = time_split_mask(chunk.wall_ms)
    is_trades = simulate_feature_strategy(
        chunk,
        feature,
        horizon_s=horizon_s,
        split_mask=is_m,
        profile=profile,
        tp_bp=knobs["tp_bp"],
        sl_bp=knobs["sl_bp"],
        quote_hold_s=knobs["quote_hold_s"],
    )
    oos_trades = simulate_feature_strategy(
        chunk,
        feature,
        horizon_s=horizon_s,
        split_mask=oos_m,
        profile=profile,
        tp_bp=knobs["tp_bp"],
        sl_bp=knobs["sl_bp"],
        quote_hold_s=knobs["quote_hold_s"],
    )
    for t in is_trades:
        t.split = "IS"
    for t in oos_trades:
        t.split = "OOS"

    is_pnls = [t.pnl_bp for t in is_trades]
    oos_pnls = [t.pnl_bp for t in oos_trades]
    is_sc = _enrich_score(score_pnls(is_pnls), is_pnls)
    oos_sc = _enrich_score(score_pnls(oos_pnls), oos_pnls)
    p_val = p_value_greater_zero(oos_pnls)
    passed = oos_gate(oos_sc, p_val)
    return {
        "feature": feature_name,
        "horizon_s": int(horizon_s),
        "profile": profile,
        "tp_bp": float(knobs["tp_bp"]),
        "sl_bp": float(knobs["sl_bp"]),
        "quote_hold_s": float(knobs["quote_hold_s"]),
        "IS": is_sc,
        "OOS": oos_sc,
        "p_value": p_val,
        "p_pnl": p_val,
        "OOS_pass": bool(passed),
        "exit_kinds_is": _exit_kinds(is_trades),
        "exit_kinds_oos": _exit_kinds(oos_trades),
        "exit_reason_is": _exit_kinds(is_trades),
        "exit_reason_oos": _exit_kinds(oos_trades),
        "n_horizon_force_oos": int(
            sum(1 for t in oos_trades if t.exit_kind == "HORIZON_FORCE_CROSS")
        ),
        "n_tp_maker_oos": int(
            sum(1 for t in oos_trades if t.exit_kind == "TP_MAKER_EXIT")
        ),
        "n_sl_force_oos": int(
            sum(1 for t in oos_trades if t.exit_kind == "SL_FORCE_CROSS")
        ),
    }


def append_ledger_row(row: Dict[str, Any], ledger_path: Path) -> None:
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def run_stage2(
    *,
    stage1_report: Dict[str, Any],
    hours: float = 6.0,
    tape_root: Path = DEFAULT_TAPE_ROOT,
    out_dir: Path = DEFAULT_OUT_DIR,
    backlog_path: Optional[Path] = None,
    update_queue: bool = True,
    ledger_path: Optional[Path] = None,
    write_ledger: bool = False,
    max_hyps: int = MAX_STAGE2_HYPS,
    strict: bool = True,
    run_id: Optional[str] = None,
    chunk: Optional[TapeChunk] = None,
    profiles: Sequence[str] = DEFAULT_PROFILES,
) -> Dict[str, Any]:
    from scripts.research.tape_feature_lab.stage1_ic import load_window_chunk

    tape_root = Path(tape_root)
    out_dir = Path(out_dir)
    if backlog_path is not None:
        backlog_path = Path(backlog_path)
    if ledger_path is not None:
        ledger_path = Path(ledger_path)

    t0 = datetime.now(JST)
    run_id = run_id or t0.strftime("%Y%m%d_%H%M%S")
    passers = select_stage1_passers(stage1_report, max_hyps=max_hyps)
    profs = tuple(profiles) if profiles else DEFAULT_PROFILES

    report: Dict[str, Any] = {
        "ts_jst": t0.isoformat(),
        "run_id": run_id,
        "stage": "stage2",
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "pass_rule": (
            "OOS N>=30 AND median_bp>0 AND leave_top3_net_bp>0 AND PF>1.2 "
            "AND p_pnl<0.05; Maker TP via HonestPaperBook+ToxicFillBias; "
            "SL/horizon FORCE_CROSS -1.5; single position; profiles="
            + ",".join(profs)
        ),
        "profiles": list(profs),
        "profile_knobs": {p: profile_knobs(p) for p in profs},
        "tp_bp": TP_BP,
        "sl_bp": SL_BP,
        "tp_bp_wide": TP_BP_WIDE,
        "sl_bp_wide": SL_BP_WIDE,
        "quote_hold_s": QUOTE_HOLD_S,
        "maker_exit_lead_s": MAKER_EXIT_LEAD_S,
        "max_hyps": int(max_hyps),
        "n_candidates": len(passers),
        "skipped": False,
        "results": [],
        "n_passed": 0,
        "write_ledger": bool(write_ledger),
    }

    if not passers:
        report["skipped"] = True
        report["skip_reason"] = "Stage1 pass_stage1 count=0; Stage2 not run"
        report["elapsed_sec"] = (datetime.now(JST) - t0).total_seconds()
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / f"stage2_scorecard_{run_id}.json"
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        report["scorecard_path"] = str(path)
        print(f"[tape_feature_lab] Stage2 SKIPPED: {report['skip_reason']}", flush=True)
        return report

    if chunk is None:
        chunk = load_window_chunk(hours=hours, tape_root=tape_root, strict=strict)
    feats = compute_all_features(chunk)
    results: List[Dict[str, Any]] = []
    n_pass = 0
    day = t0.strftime("%Y%m%d")

    for cand in passers:
        fname = cand["feature"]
        h = int(cand["horizon_s"])
        if fname not in feats:
            continue
        for profile in profs:
            hyp_id = f"TF_{day}_{fname}_{h}_{profile}"[:96]
            ev = evaluate_hypothesis(
                chunk, fname, feats[fname], h, profile=profile
            )
            ev["hypothesis_id"] = hyp_id
            results.append(ev)
            if ev["OOS_pass"]:
                n_pass += 1
                q_status = "pass_stage2"
                verdict = "PASS"
            else:
                q_status = "fail"
                oos_n = int((ev.get("OOS") or {}).get("N") or 0)
                verdict = "NEED_MORE_DATA" if oos_n < PASS_MIN_N else "FAIL"

            if update_queue and backlog_path is not None:
                o = ev.get("OOS") or {}
                note = (
                    f"{profile} h={h} N={o.get('N')} med={o.get('median_bp')} "
                    f"L3={o.get('leave_top3_net_bp')} PF={o.get('PF')} "
                    f"p={ev.get('p_value')} pass={ev['OOS_pass']}"
                )[:180]
                upsert_queue_item(
                    QueueItem(id=hyp_id, status=q_status, feat=fname, note=note),
                    backlog_path=backlog_path,
                )

            if write_ledger and ledger_path is not None:
                import hashlib

                o = ev.get("OOS") or {}
                row = {
                    "ts_jst": datetime.now(JST).isoformat(),
                    "hypothesis_id": hyp_id,
                    "family": "TAPE_FEATURE_LAB_STAGE2",
                    "feature": fname,
                    "horizon_s": h,
                    "profile": profile,
                    "verdict": verdict,
                    "oos_n": o.get("N"),
                    "n_oos": o.get("N"),
                    "median_bp": o.get("median_bp"),
                    "leave_top3_net_bp": o.get("leave_top3_net_bp"),
                    "PF": o.get("PF"),
                    "maxDD": o.get("maxDD"),
                    "sum_bp": o.get("sum_bp"),
                    "WR": o.get("WR"),
                    "net_delta_bp": o.get("sum_bp"),
                    "p_value": ev.get("p_value"),
                    "IS": ev.get("IS"),
                    "OOS": ev.get("OOS"),
                    "exit_kinds_oos": ev.get("exit_kinds_oos"),
                    "sim_model": "liveparity_v1",
                    "sim_model_version": "live282_v2_strict",
                    "force_cross_slip_bp": FORCE_CROSS_SLIP_BP,
                    "WIRE": WIRE,
                    "ENFORCE": ENFORCE,
                    "LIVE": LIVE,
                    "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
                    "note": (
                        "tape_feature_lab Stage2; HonestPaperBook+ToxicFillBias; "
                        "TP maker / SL+horizon cross-1.5; no LIVE promote"
                    ),
                }
                # Deterministic content hash (no stdout blob for lab Stage2)
                canon = json.dumps(
                    {
                        "hypothesis_id": hyp_id,
                        "feature": fname,
                        "horizon_s": h,
                        "profile": profile,
                        "verdict": verdict,
                        "OOS": o,
                        "p_value": ev.get("p_value"),
                    },
                    sort_keys=True,
                    ensure_ascii=False,
                    default=str,
                )
                row["stdout_sha256"] = hashlib.sha256(canon.encode("utf-8")).hexdigest()
                append_ledger_row(row, ledger_path)

    t1 = datetime.now(JST)
    report["results"] = results
    report["n_passed"] = n_pass
    report["elapsed_sec"] = (t1 - t0).total_seconds()
    report["data"] = {
        "tape_root": str(tape_root),
        "hours": float(hours),
        "n_rows": int(chunk.n),
        "cost_cross_bp": FORCE_CROSS_SLIP_BP,
    }
    try:
        from scripts.research.tape_feature_lab.auto_gen.lifecycle import (
            apply_stage2_lifecycle,
        )

        report["auto_lifecycle"] = apply_stage2_lifecycle(report)
    except Exception as exc:
        report["auto_lifecycle"] = {"error": f"{type(exc).__name__}: {exc}"}
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"stage2_scorecard_{run_id}.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    report["scorecard_path"] = str(path)
    return report
