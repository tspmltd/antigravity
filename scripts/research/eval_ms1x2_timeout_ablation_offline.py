#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MS1x2_PROT(_MLB) exit-policy ablation on liveparity 200ms tape (read-only research).

Compares three exit regimes under HonestPaperBook(strict_own_size=True) +
ToxicFillBias + forced-cross slip -1.5bp:

  A_BUGGY   : current DRYRUN order — TP (ret>=1.5) before age>=90 (can run >>90s)
  B_STRICT  : age>=90 ALWAYS forces cross exit (-1.5bp) before TP wait
  C_TRAIL   : when ret>=TP, trail (arm/giveback); else age>=90 forces cross;
              trail exit prefers maker then force-cross if not filled in trail_grace_s

Does NOT touch Go / LIVE / unified-dryrun / experiment_ledger.
WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from antigravity.quant_pipeline.distilled_policy import (  # noqa: E402
    apply_entry_skew,
    get_policy_lut,
)
from antigravity.quant_pipeline.honest_paper_fill import HonestPaperBook  # noqa: E402
from antigravity.quant_pipeline.liveparity import (  # noqa: E402
    CrossExitSlip,
    LatencyBuffer,
    ToxicFillBias,
)
from scripts.research.prot_normal_paired import leave_top_k_net_bp  # noqa: E402

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

JST = timezone(timedelta(hours=9))
DEFAULT_TAPE = ROOT / "data" / "mm_research" / "liveparity_tape"
DEFAULT_OUT = (
    ROOT
    / "data"
    / "mm_research"
    / "zerobase_entry_hypotheses"
    / "ms1x2_timeout_ablation_report.json"
)

SIZE_BTC = 0.001
POST_ACK_SEC = 0.08
TP_BP = 1.5
SL_BP = -4.0
MAX_HOLD_S = 90.0
PROT_CAP_BP = -3.5
PROT_TIMEOUT_S = 2.0
PROT_TIMEOUT_BP = -2.0
SOFT_EXIT_AGE = 25.0
SOFT_EXIT_OFI = 0.10
EXIT_CROSS_SLIP_BP = -1.5


@dataclass
class Trade:
    name: str
    side: str
    entry_t: float
    exit_t: float
    entry_px: float
    exit_px: float
    pnl_bp: float
    hold_s: float
    exit_kind: str
    exit_slip_bp: float
    split: str


@dataclass
class Working:
    side: str
    price: float
    post_t: float
    tag: str = "ENTRY"


@dataclass
class Position:
    side: str
    entry_px: float
    entry_t: float
    mfe_bp: float = 0.0
    adverse_warned: bool = False
    adverse_warn_t: float = 0.0
    trail_armed: bool = False


@dataclass
class Cfg:
    name: str
    mode: str  # A_BUGGY | B_STRICT | C_TRAIL
    use_mlb: bool
    trail_arm_bp: float = 1.5
    trail_giveback_bp: float = 0.5
    trail_grace_s: float = 5.0


@dataclass
class State:
    cfg: Cfg
    paper: HonestPaperBook = field(
        default_factory=lambda: HonestPaperBook(strict_own_size=True)
    )
    pos: Optional[Position] = None
    wo: Optional[Working] = None
    cool_until: float = 0.0
    trades: List[Trade] = field(default_factory=list)


def _parse_ts(ts_jst: str) -> float:
    s = str(ts_jst).replace("Z", "+00:00")
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=JST)
    return dt.timestamp()


def _pnl_bp(side: str, entry: float, px: float) -> float:
    if side == "BUY":
        return (px - entry) / entry * 1e4
    return (entry - px) / entry * 1e4


def _cross_px(side_exit: str, mid: float, slip_bp: float = EXIT_CROSS_SLIP_BP) -> float:
    """Forced cross fill price with adverse slip for the exiting position side."""
    # side_exit is the order side (SELL to close BUY)
    adv = abs(float(slip_bp))
    if side_exit == "SELL":
        return mid * (1.0 - adv / 1e4)  # sell lower = worse for long close? 
        # Closing BUY by SELL: lower fill is worse → mid * (1 - adv/1e4) if we sell at bid-ish
        # liveparity platform: SELL fill_px *= (1 + slip_bp/1e4) with slip_bp negative
        # slip_bp = -1.5 → SELL fill *= (1 - 0.00015) → lower → worse for long. Good.
    return mid * (1.0 + adv / 1e4)  # BUY to close short: higher fill worse


def scorecard(trades: Sequence[Trade]) -> Dict[str, Any]:
    if not trades:
        return {
            "N": 0,
            "median_bp": 0.0,
            "leave_top3_net_bp": 0.0,
            "PF": 0.0,
            "maxDD": 0.0,
            "sum_bp": 0.0,
            "avg_hold_s": 0.0,
            "slip0_rate": 0.0,
            "win_rate": 0.0,
        }
    rets = [float(t.pnl_bp) for t in trades]
    arr = np.array(rets, dtype=float)
    wins = float(arr[arr > 0].sum())
    losses = float(-arr[arr < 0].sum())
    pf = wins / losses if losses > 0 else (999.0 if wins > 0 else 0.0)
    eq = np.cumsum(arr)
    peak = np.maximum.accumulate(eq)
    dd = float((eq - peak).min()) if len(eq) else 0.0
    holds = [float(t.hold_s) for t in trades]
    slip0 = sum(1 for t in trades if abs(t.exit_slip_bp) < 1e-12) / len(trades)
    return {
        "N": int(len(rets)),
        "median_bp": round(float(np.median(arr)), 4),
        "leave_top3_net_bp": round(float(leave_top_k_net_bp(rets, 3)), 4),
        "PF": round(float(pf), 4),
        "maxDD": round(dd, 4),
        "sum_bp": round(float(arr.sum()), 4),
        "avg_hold_s": round(float(np.mean(holds)), 4),
        "slip0_rate": round(float(slip0), 4),
        "win_rate": round(float((arr > 0).mean()), 4),
    }


def oos_pass(m: Dict[str, Any]) -> bool:
    return (
        int(m.get("N") or 0) >= 30
        and float(m.get("leave_top3_net_bp") or 0.0) > 0.0
        and float(m.get("PF") or 0.0) > 1.2
    )


def iter_tape(tape_dir: Path, max_rows: int = 0, since_epoch: float = 0.0):
    files = sorted(tape_dir.rglob("*.jsonl"))
    n = 0
    for fp in files:
        with fp.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    o = json.loads(line)
                except json.JSONDecodeError:
                    continue
                mid = float(o.get("mid") or 0.0)
                bb = float(o.get("bb") or 0.0)
                ba = float(o.get("ba") or 0.0)
                if mid <= 0 or bb <= 0 or ba <= 0:
                    continue
                ts = o.get("ts_jst")
                now = _parse_ts(ts) if ts else float(o.get("wall_ms") or 0) / 1000.0
                if since_epoch and now < since_epoch:
                    continue
                prints = []
                for p in o.get("prints") or []:
                    if isinstance(p, dict):
                        prints.append(
                            {
                                "side": str(p.get("side") or "").upper(),
                                "price": float(p.get("price") or 0.0),
                                "size": float(p.get("size") or 0.0),
                            }
                        )
                bids_lv = [
                    {"price": float(x["price"]), "size": float(x["size"])}
                    for x in (o.get("bids_top") or [])
                    if isinstance(x, dict) and x.get("price") and x.get("size")
                ] or [{"price": bb, "size": max(float(o.get("bb_sz") or 0), SIZE_BTC)}]
                asks_lv = [
                    {"price": float(x["price"]), "size": float(x["size"])}
                    for x in (o.get("asks_top") or [])
                    if isinstance(x, dict) and x.get("price") and x.get("size")
                ] or [{"price": ba, "size": max(float(o.get("ba_sz") or 0), SIZE_BTC)}]
                yield {
                    "now": now,
                    "ts_jst": ts,
                    "mid": mid,
                    "bb": bb,
                    "ba": ba,
                    "bb_sz": float(o.get("bb_sz") or 0.0),
                    "ba_sz": float(o.get("ba_sz") or 0.0),
                    "micro": float(o.get("micro_skew_bp") or 0.0),
                    "prints": prints,
                    "bids_lv": bids_lv,
                    "asks_lv": asks_lv,
                }
                n += 1
                if max_rows and n >= max_rows:
                    return


class Feat:
    def __init__(self) -> None:
        self.ev: List[Tuple[float, float, float]] = []  # t, buy, sell
        self.sb = self.ss = 0.0
        self.mid_hist: List[Tuple[float, float]] = []

    def update(self, row: Dict[str, Any]) -> Dict[str, float]:
        now = row["now"]
        buy = sell = 0.0
        for p in row["prints"]:
            if p["side"] == "BUY":
                buy += p["size"]
            elif p["side"] == "SELL":
                sell += p["size"]
        self.ev.append((now, buy, sell))
        self.sb += buy
        self.ss += sell
        while self.ev and now - self.ev[0][0] > 1.0:
            _, b, s = self.ev.pop(0)
            self.sb -= b
            self.ss -= s
        self.mid_hist.append((now, row["mid"]))
        while self.mid_hist and now - self.mid_hist[0][0] > 30.0:
            self.mid_hist.pop(0)
        mid1 = row["mid"]
        for tt, mm in self.mid_hist:
            if now - tt >= 1.0:
                mid1 = mm
                break
        den = max(row["bb_sz"] + row["ba_sz"], 1e-12)
        wobi = (row["bb_sz"] - row["ba_sz"]) / den
        ofi = self.sb - self.ss
        mom1 = (row["mid"] - mid1) / mid1 * 1e4 if mid1 > 0 else 0.0
        # l1_ratio proxy: bid share
        l1 = row["bb_sz"] / den
        return {
            "wobi": wobi,
            "ofi": ofi,
            "mom_1s": mom1,
            "l1_ratio": l1,
            "buy_vol_1s": self.sb,
            "sell_vol_1s": self.ss,
            "ta_200ms": sell,  # sell aggression hits bid → adverse for longs (approx tick)
            "tb_200ms": buy,
        }


def close_trade(
    st: State,
    *,
    now: float,
    exit_px: float,
    exit_kind: str,
    exit_slip_bp: float,
    split: str,
) -> None:
    assert st.pos is not None
    pos = st.pos
    st.trades.append(
        Trade(
            name=st.cfg.name,
            side=pos.side,
            entry_t=pos.entry_t,
            exit_t=now,
            entry_px=pos.entry_px,
            exit_px=exit_px,
            pnl_bp=_pnl_bp(pos.side, pos.entry_px, exit_px),
            hold_s=now - pos.entry_t,
            exit_kind=exit_kind,
            exit_slip_bp=exit_slip_bp,
            split=split,
        )
    )
    st.paper.request_cancel("BUY", now)
    st.paper.request_cancel("SELL", now)
    st.pos = None
    st.wo = None
    st.cool_until = now + 5.0


def step(
    st: State,
    row: Dict[str, Any],
    feat: Dict[str, float],
    *,
    split: str,
    toxic: ToxicFillBias,
    lut,
) -> None:
    cfg = st.cfg
    now = row["now"]
    mid, bb, ba = row["mid"], row["bb"], row["ba"]
    prints = row["prints"]
    bids_lv, asks_lv = row["bids_lv"], row["asks_lv"]
    micro = row["micro"]

    # ----- manage open -----
    if st.pos is not None:
        pos = st.pos
        age = now - pos.entry_t
        ret = _pnl_bp(pos.side, pos.entry_px, mid)
        if ret > pos.mfe_bp:
            pos.mfe_bp = ret

        # MLB hazard (10–30s) — always taker cross
        if cfg.use_mlb:
            dd = max(0.0, -ret)
            mfe_rec = max(0.0, float(pos.mfe_bp) + min(0.0, ret))
            hit, p_h = lut.should_hazard_exit(age, dd, mfe_rec)
            if hit:
                exit_side = "SELL" if pos.side == "BUY" else "BUY"
                px = _cross_px(exit_side, mid)
                close_trade(
                    st,
                    now=now,
                    exit_px=px,
                    exit_kind=f"ML_INVENTORY_HAZARD_EXIT(p={p_h:.3f})",
                    exit_slip_bp=EXIT_CROSS_SLIP_BP,
                    split=split,
                )
                return

        # PROT warn
        if not pos.adverse_warned:
            if pos.side == "BUY" and micro <= -0.40 and feat["l1_ratio"] <= 0.15 and feat["ta_200ms"] >= 0.008:
                pos.adverse_warned = True
                pos.adverse_warn_t = now
            elif pos.side == "SELL" and micro >= 0.40 and feat["l1_ratio"] >= 0.85 and feat["tb_200ms"] >= 0.008:
                pos.adverse_warned = True
                pos.adverse_warn_t = now
        if pos.adverse_warned:
            warn_age = now - pos.adverse_warn_t
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            if ret <= PROT_CAP_BP:
                px = _cross_px(exit_side, mid)
                close_trade(st, now=now, exit_px=px, exit_kind="PROT_CAP_EXIT", exit_slip_bp=EXIT_CROSS_SLIP_BP, split=split)
                return
            if warn_age >= PROT_TIMEOUT_S and ret <= PROT_TIMEOUT_BP:
                px = _cross_px(exit_side, mid)
                close_trade(st, now=now, exit_px=px, exit_kind="PROT_TIMEOUT_EXIT", exit_slip_bp=EXIT_CROSS_SLIP_BP, split=split)
                return

        exit_side = "SELL" if pos.side == "BUY" else "BUY"

        # ----- mode-specific exit priority -----
        if cfg.mode == "B_STRICT":
            if age >= MAX_HOLD_S:
                px = _cross_px(exit_side, mid)
                close_trade(st, now=now, exit_px=px, exit_kind="MAX_HOLD_CROSS", exit_slip_bp=EXIT_CROSS_SLIP_BP, split=split)
                return
            if ret <= SL_BP:
                px = _cross_px(exit_side, mid)
                close_trade(st, now=now, exit_px=px, exit_kind="SL_CROSS", exit_slip_bp=EXIT_CROSS_SLIP_BP, split=split)
                return
            # TP maker wait
            if ret >= TP_BP:
                tp_px = ba if exit_side == "SELL" else bb
                if st.wo is None or st.wo.tag != "TP":
                    st.wo = Working(exit_side, tp_px, now, "TP")
                st.paper.sync_quote(
                    has_bid=exit_side == "BUY",
                    bid_price=tp_px if exit_side == "BUY" else 0.0,
                    bid_size=SIZE_BTC,
                    has_ask=exit_side == "SELL",
                    ask_price=tp_px if exit_side == "SELL" else 0.0,
                    ask_size=SIZE_BTC,
                    bids=bids_lv,
                    asks=asks_lv,
                    now=now,
                )
                if (now - st.wo.post_t) >= POST_ACK_SEC and prints:
                    for order, _ in st.paper.consume(prints, bb, ba, now):
                        close_trade(st, now=now, exit_px=float(order.price), exit_kind="TP_MAKER", exit_slip_bp=0.0, split=split)
                        return
                return
            # soft / resting
            if age >= SOFT_EXIT_AGE and (
                (pos.side == "BUY" and feat["ofi"] < -SOFT_EXIT_OFI)
                or (pos.side == "SELL" and feat["ofi"] > SOFT_EXIT_OFI)
            ):
                # maker soft
                px = ba if exit_side == "SELL" else bb
                if st.wo is None or st.wo.tag != "SOFT":
                    st.wo = Working(exit_side, px, now, "SOFT")
                st.paper.sync_quote(
                    has_bid=exit_side == "BUY",
                    bid_price=px if exit_side == "BUY" else 0.0,
                    bid_size=SIZE_BTC,
                    has_ask=exit_side == "SELL",
                    ask_price=px if exit_side == "SELL" else 0.0,
                    ask_size=SIZE_BTC,
                    bids=bids_lv,
                    asks=asks_lv,
                    now=now,
                )
                if (now - st.wo.post_t) >= POST_ACK_SEC and prints:
                    for order, _ in st.paper.consume(prints, bb, ba, now):
                        close_trade(st, now=now, exit_px=float(order.price), exit_kind="SOFT_MAKER", exit_slip_bp=0.0, split=split)
                        return
                return
            return

        if cfg.mode == "C_TRAIL":
            if ret <= SL_BP:
                px = _cross_px(exit_side, mid)
                close_trade(st, now=now, exit_px=px, exit_kind="SL_CROSS", exit_slip_bp=EXIT_CROSS_SLIP_BP, split=split)
                return
            if ret >= cfg.trail_arm_bp:
                pos.trail_armed = True
            if pos.trail_armed:
                line = pos.mfe_bp - cfg.trail_giveback_bp
                if line < TP_BP * 0.5:
                    line = TP_BP * 0.5
                if ret <= line:
                    # try maker briefly then force cross
                    tp_px = ba if exit_side == "SELL" else bb
                    if st.wo is None or st.wo.tag != "TRAIL":
                        st.wo = Working(exit_side, tp_px, now, "TRAIL")
                    st.paper.sync_quote(
                        has_bid=exit_side == "BUY",
                        bid_price=tp_px if exit_side == "BUY" else 0.0,
                        bid_size=SIZE_BTC,
                        has_ask=exit_side == "SELL",
                        ask_price=tp_px if exit_side == "SELL" else 0.0,
                        ask_size=SIZE_BTC,
                        bids=bids_lv,
                        asks=asks_lv,
                        now=now,
                    )
                    if (now - st.wo.post_t) >= POST_ACK_SEC and prints:
                        for order, _ in st.paper.consume(prints, bb, ba, now):
                            close_trade(st, now=now, exit_px=float(order.price), exit_kind="TRAIL_MAKER", exit_slip_bp=0.0, split=split)
                            return
                    if (now - st.wo.post_t) >= cfg.trail_grace_s:
                        px = _cross_px(exit_side, mid)
                        close_trade(st, now=now, exit_px=px, exit_kind="TRAIL_FORCE_CROSS", exit_slip_bp=EXIT_CROSS_SLIP_BP, split=split)
                        return
                    return
                # still trailing — hold, no max-hold while armed
                return
            # not armed: enforce max hold
            if age >= MAX_HOLD_S:
                px = _cross_px(exit_side, mid)
                close_trade(st, now=now, exit_px=px, exit_kind="MAX_HOLD_CROSS", exit_slip_bp=EXIT_CROSS_SLIP_BP, split=split)
                return
            if ret >= TP_BP:
                # arm path via trail_arm; until arm, allow maker TP
                tp_px = ba if exit_side == "SELL" else bb
                if st.wo is None or st.wo.tag != "TP":
                    st.wo = Working(exit_side, tp_px, now, "TP")
                st.paper.sync_quote(
                    has_bid=exit_side == "BUY",
                    bid_price=tp_px if exit_side == "BUY" else 0.0,
                    bid_size=SIZE_BTC,
                    has_ask=exit_side == "SELL",
                    ask_price=tp_px if exit_side == "SELL" else 0.0,
                    ask_size=SIZE_BTC,
                    bids=bids_lv,
                    asks=asks_lv,
                    now=now,
                )
                if (now - st.wo.post_t) >= POST_ACK_SEC and prints:
                    for order, _ in st.paper.consume(prints, bb, ba, now):
                        close_trade(st, now=now, exit_px=float(order.price), exit_kind="TP_MAKER", exit_slip_bp=0.0, split=split)
                        return
                return
            return

        # ----- A_BUGGY (current DRYRUN order) -----
        if ret >= TP_BP:
            tp_px = ba if exit_side == "SELL" else bb
            if st.wo is None or st.wo.tag != "TP":
                st.wo = Working(exit_side, tp_px, now, "TP")
            st.paper.sync_quote(
                has_bid=exit_side == "BUY",
                bid_price=tp_px if exit_side == "BUY" else 0.0,
                bid_size=SIZE_BTC,
                has_ask=exit_side == "SELL",
                ask_price=tp_px if exit_side == "SELL" else 0.0,
                ask_size=SIZE_BTC,
                bids=bids_lv,
                asks=asks_lv,
                now=now,
            )
            if (now - st.wo.post_t) >= POST_ACK_SEC and prints:
                for order, _ in st.paper.consume(prints, bb, ba, now):
                    close_trade(st, now=now, exit_px=float(order.price), exit_kind="TP_MAKER", exit_slip_bp=0.0, split=split)
                    return
            return  # <-- age>=90 ignored while TP waiting
        if ret <= SL_BP or age >= MAX_HOLD_S:
            px = _cross_px(exit_side, mid)
            close_trade(st, now=now, exit_px=px, exit_kind="SL_OR_MAXHOLD_CROSS", exit_slip_bp=EXIT_CROSS_SLIP_BP, split=split)
            return
        if age >= SOFT_EXIT_AGE and (
            (pos.side == "BUY" and feat["ofi"] < -SOFT_EXIT_OFI)
            or (pos.side == "SELL" and feat["ofi"] > SOFT_EXIT_OFI)
        ):
            px = ba if exit_side == "SELL" else bb
            if st.wo is None or st.wo.tag != "SOFT":
                st.wo = Working(exit_side, px, now, "SOFT")
            st.paper.sync_quote(
                has_bid=exit_side == "BUY",
                bid_price=px if exit_side == "BUY" else 0.0,
                bid_size=SIZE_BTC,
                has_ask=exit_side == "SELL",
                ask_price=px if exit_side == "SELL" else 0.0,
                ask_size=SIZE_BTC,
                bids=bids_lv,
                asks=asks_lv,
                now=now,
            )
            if (now - st.wo.post_t) >= POST_ACK_SEC and prints:
                for order, _ in st.paper.consume(prints, bb, ba, now):
                    close_trade(st, now=now, exit_px=float(order.price), exit_kind="SOFT_MAKER", exit_slip_bp=0.0, split=split)
                    return
        return

    # ----- flat: MS1x2 entry -----
    if now < st.cool_until:
        return
    side = None
    px = None
    if feat["ofi"] > 0 and feat["wobi"] >= 0.20:
        side, px = "BUY", bb
    elif feat["ofi"] < 0 and feat["wobi"] <= -0.20:
        side, px = "SELL", ba
    if side is None:
        if st.wo is not None:
            st.paper.request_cancel(st.wo.side, now)
            st.wo = None
        return
    if cfg.use_mlb:
        try:
            mu = float(micro)
            m_adv = abs(mu) if mu < 0 else 0.0
            adj = lut.offset_adjust_bp(mu, m_adv)
            px = apply_entry_skew(side, float(px), bb, ba, mid, adj)
        except Exception:
            pass
    price_changed = st.wo is None or st.wo.side != side or abs(st.wo.price - float(px)) > 1e-6
    if price_changed:
        st.wo = Working(side, float(px), now, "ENTRY")
        st.paper.sync_quote(
            has_bid=side == "BUY",
            bid_price=float(px) if side == "BUY" else 0.0,
            bid_size=SIZE_BTC,
            has_ask=side == "SELL",
            ask_price=float(px) if side == "SELL" else 0.0,
            ask_size=SIZE_BTC,
            bids=bids_lv,
            asks=asks_lv,
            now=now,
        )
    elif prints:
        assert st.wo is not None
        st.paper.sync_quote(
            has_bid=st.wo.side == "BUY",
            bid_price=st.wo.price if st.wo.side == "BUY" else 0.0,
            bid_size=SIZE_BTC,
            has_ask=st.wo.side == "SELL",
            ask_price=st.wo.price if st.wo.side == "SELL" else 0.0,
            ask_size=SIZE_BTC,
            bids=bids_lv,
            asks=asks_lv,
            now=now,
        )
    else:
        return
    wo = st.wo
    assert wo is not None
    if (now - wo.post_t) < POST_ACK_SEC or not prints:
        return
    tot = feat["buy_vol_1s"] + feat["sell_vol_1s"] + 1e-12
    for order, _src in st.paper.consume(prints, bb, ba, now):
        fill_side = order.side
        fill_px = float(order.price)
        adverse = feat["sell_vol_1s"] / tot if fill_side == "BUY" else feat["buy_vol_1s"] / tot
        dec = toxic.decide(fill_side, feat["mom_1s"], adverse_tape=adverse, queue_depleted=True)
        if not dec.allow:
            st.paper.request_cancel(fill_side, now)
            st.wo = None
            break
        if dec.fill_px_shift_bp != 0.0:
            fill_px, _ = toxic.apply_px_shift(fill_side, fill_px, dec.fill_px_shift_bp)
        st.pos = Position(fill_side, fill_px, now)
        st.wo = None
        break


def first_pass_meta(tape_dir: Path, since_epoch: float, max_rows: int) -> Tuple[float, int, str, str]:
    times: List[float] = []
    first = last = None
    for row in iter_tape(tape_dir, max_rows=max_rows, since_epoch=since_epoch):
        times.append(row["now"])
        if first is None:
            first = row["ts_jst"]
        last = row["ts_jst"]
    if len(times) < 1000:
        raise RuntimeError(f"too few rows {len(times)}")
    return times[len(times) // 2], len(times), str(first), str(last)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tape-dir", default=str(DEFAULT_TAPE))
    ap.add_argument("--out-path", default=str(DEFAULT_OUT))
    ap.add_argument("--max-rows", type=int, default=0)
    ap.add_argument("--since-hours", type=float, default=0.0, help="0=full tape")
    ap.add_argument("--trail-arm", type=float, default=1.5)
    ap.add_argument("--trail-giveback", type=float, default=0.5)
    args = ap.parse_args()
    os.environ.setdefault("DISABLE_DISCORD_NOTIFY", "1")

    toxic = ToxicFillBias()
    _ = LatencyBuffer(post_ack_sec=POST_ACK_SEC)
    _ = CrossExitSlip()
    lut = get_policy_lut()

    since = 0.0
    if args.since_hours > 0:
        since = datetime.now(JST).timestamp() - float(args.since_hours) * 3600.0

    tape_dir = Path(args.tape_dir)
    print("[PASS1] meta…", flush=True)
    t_mid, n_expect, ts0, ts1 = first_pass_meta(tape_dir, since, int(args.max_rows or 0))
    print(f"[PASS1] n≈{n_expect} {ts0} .. {ts1} t_mid={t_mid}", flush=True)

    cfgs = [
        Cfg("A_BUGGY_PROT", "A_BUGGY", False),
        Cfg("A_BUGGY_PROT_MLB", "A_BUGGY", True),
        Cfg("B_STRICT_PROT", "B_STRICT", False),
        Cfg("B_STRICT_PROT_MLB", "B_STRICT", True),
        Cfg(
            "C_TRAIL15_05_PROT",
            "C_TRAIL",
            False,
            trail_arm_bp=float(args.trail_arm),
            trail_giveback_bp=float(args.trail_giveback),
        ),
        Cfg(
            "C_TRAIL15_05_PROT_MLB",
            "C_TRAIL",
            True,
            trail_arm_bp=float(args.trail_arm),
            trail_giveback_bp=float(args.trail_giveback),
        ),
        Cfg("C_TRAIL25_10_PROT_MLB", "C_TRAIL", True, trail_arm_bp=2.5, trail_giveback_bp=1.0),
    ]
    states = [State(cfg=c) for c in cfgs]
    ring = Feat()
    n = 0
    print(f"[PASS2] stream {len(states)} variants…", flush=True)
    for row in iter_tape(tape_dir, max_rows=int(args.max_rows or 0), since_epoch=since):
        feat = ring.update(row)
        split = "IS" if row["now"] < t_mid else "OOS"
        for st in states:
            step(st, row, feat, split=split, toxic=toxic, lut=lut)
        n += 1
        if n % 200000 == 0:
            print(f"[PASS2] rows={n}", flush=True)

    results = []
    for st in states:
        is_m = scorecard([t for t in st.trades if t.split == "IS"])
        oos_m = scorecard([t for t in st.trades if t.split == "OOS"])
        results.append(
            {
                "name": st.cfg.name,
                "mode": st.cfg.mode,
                "use_mlb": st.cfg.use_mlb,
                "params": {
                    "trail_arm_bp": st.cfg.trail_arm_bp,
                    "trail_giveback_bp": st.cfg.trail_giveback_bp,
                },
                "IS": is_m,
                "OOS": oos_m,
                "OOS_pass": oos_pass(oos_m),
            }
        )

    report = {
        "ts_jst": datetime.now(JST).isoformat(),
        "agent": "MS1x2TimeoutAblationOffline",
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            "go_untouched": True,
            "ledger_untouched": True,
            "dryrun_untouched": True,
        },
        "data": {
            "tape_dir": str(tape_dir),
            "n_rows": n,
            "ts_start": ts0,
            "ts_end": ts1,
            "since_hours": args.since_hours,
            "split": "time_50_50",
            "engine": "HonestPaperBook+ToxicFillBias+cross_-1.5bp",
        },
        "pass_rule": "OOS N>=30 AND L3>0 AND PF>1.2",
        "results": results,
    }
    out = Path(args.out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print("\n=== ABLATION ===", flush=True)
    print(
        f"{'name':28s} {'sp':3s} {'N':>4s} {'med':>8s} {'L3':>8s} {'PF':>6s} {'DD':>8s} {'sum':>9s} {'hold':>7s} {'slip0':>6s} pass",
        flush=True,
    )
    for r in results:
        for sp in ("IS", "OOS"):
            m = r[sp]
            flag = "PASS" if sp == "OOS" and r["OOS_pass"] else ""
            print(
                f"{r['name'][:28]:28s} {sp:3s} {m['N']:4d} {m['median_bp']:+8.3f} "
                f"{m['leave_top3_net_bp']:+8.3f} {m['PF']:6.3f} {m['maxDD']:+8.3f} "
                f"{m['sum_bp']:+9.3f} {m['avg_hold_s']:7.2f} {m['slip0_rate']:6.3f} {flag}",
                flush=True,
            )
    print(f"OUT={out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
