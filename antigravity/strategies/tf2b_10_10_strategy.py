"""
TF 2B_10.10 Strategy
====================
High / Low imbalance state entries on research-scale multi-level depth.

2026-10-12 volume fix v2:
  Absolute imb floors (0.08 / even 0.0) failed in live sell-heavy regimes
  (p50 ≈ -0.07, p99 ≈ 0.06). Switch to rolling percentile-rank gates so the
  top/bottom tails always exist, and allow both buy and sell.
"""
from __future__ import annotations

import math
import os
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional, Tuple

from .tf2bp_strategy import BAR_MS, COST_BP, TF2BPStrategy

ASK_DEPTH_L1_LOW_FALLBACK = 0.02
BID_DEPTH_L1_LOW_FALLBACK = 0.02

# Relative tails: ~top/bottom 30% of recent imbalance.
IMB_BUY_RANK = 0.70
IMB_SELL_RANK = 0.30
# Soft depth: reject only the thickest third on the passive side.
DEPTH_SOFT_Q = 0.66

CALIB_WINDOW = 180
CALIB_MIN = 20
WARMUP_BARS = 12
COOLDOWN_BARS_10_10 = 2  # 20s

# Faster rotation than base TF2BP (otherwise 1 open pos blocks all entries).
MAX_HOLD_BARS_10_10 = 6  # 60s — rotate faster for sample volume
FADE_TP_BP_10_10 = 2.5
BE_ARM_BP_10_10 = 2.5
HOLD_PRE_10_10 = 2
HOLD_ALIVE_10_10 = 0.05
HOLD_DEAD_10_10 = 0.05
SL_BP_10_10 = 3.5


def _pct(xs: List[float], q: float) -> float:
    if not xs:
        return float("nan")
    ys = sorted(xs)
    if len(ys) == 1:
        return ys[0]
    pos = max(0.0, min(1.0, float(q))) * (len(ys) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return ys[lo]
    w = pos - lo
    return ys[lo] * (1.0 - w) + ys[hi] * w


def _rank(xs: List[float], value: float) -> float:
    """Empirical CDF rank in [0, 1]."""
    if not xs:
        return 0.5
    return sum(1 for x in xs if x <= value) / float(len(xs))


class TF2B_10_10_Strategy(TF2BPStrategy):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._imb_hist: Deque[float] = deque(maxlen=CALIB_WINDOW)
        self._ask_hist: Deque[float] = deque(maxlen=CALIB_WINDOW)
        self._bid_hist: Deque[float] = deque(maxlen=CALIB_WINDOW)
        self._ask_cut = 1e9
        self._bid_cut = 1e9
        self._using_l1_depth = False
        self._debug = os.environ.get("TF2B_DEBUG", "1") not in ("0", "false", "False")

    def _resolve_depth(
        self,
        side: str,
        l1: float,
        kwargs: Dict[str, Any],
    ) -> float:
        keys = ("total_ask_depth", "ask_depth") if side == "ask" else ("total_bid_depth", "bid_depth")
        for key in keys:
            val = kwargs.get(key)
            if val is None:
                continue
            try:
                depth = float(val)
            except (TypeError, ValueError):
                continue
            if math.isfinite(depth) and depth > 0.0:
                self._using_l1_depth = False
                return depth
        self._using_l1_depth = True
        return float(l1 or 0.0)

    def _update_hist(self, imbalance: float, ask_depth: float, bid_depth: float) -> None:
        if math.isfinite(imbalance):
            self._imb_hist.append(float(imbalance))
        if math.isfinite(ask_depth) and ask_depth > 0.0:
            self._ask_hist.append(float(ask_depth))
        if math.isfinite(bid_depth) and bid_depth > 0.0:
            self._bid_hist.append(float(bid_depth))

        if len(self._ask_hist) >= CALIB_MIN:
            self._ask_cut = _pct(list(self._ask_hist), DEPTH_SOFT_Q)
        elif self._using_l1_depth:
            self._ask_cut = ASK_DEPTH_L1_LOW_FALLBACK
        else:
            self._ask_cut = 1e9

        if len(self._bid_hist) >= CALIB_MIN:
            self._bid_cut = _pct(list(self._bid_hist), DEPTH_SOFT_Q)
        elif self._using_l1_depth:
            self._bid_cut = BID_DEPTH_L1_LOW_FALLBACK
        else:
            self._bid_cut = 1e9

    def _debug_log(self, msg: str) -> None:
        if not self._debug:
            return
        try:
            with open("/home/azureuser/antigravity/logs/tf2b_debug.log", "a") as f:
                f.write(msg + "\n")
        except OSError:
            pass

    def _exit_on_bar(self, i: int, mid: float) -> Dict[str, Any]:
        """Tighter exits so TF2B10.10 can rotate instead of parking one ticket."""
        side_ask = self.position_side == "buy"
        entry = self.entry_price
        bar = self.bars[i]
        hi, lo = bar["high"], bar["low"]
        g = self._gross(side_ask, entry, bar["close"])
        if side_ask:
            fav = (hi - entry) / entry * 1e4 if entry > 0 else 0.0
        else:
            fav = (entry - lo) / entry * 1e4 if entry > 0 else 0.0
        if math.isfinite(fav):
            self.mfe_bp = max(self.mfe_bp, fav)
            self.peak_bp = max(self.peak_bp, fav)
        if self.entry_bar_ms > 0 and int(bar["start_ms"]) >= self.entry_bar_ms:
            age = max(0, int((int(bar["start_ms"]) - self.entry_bar_ms) / BAR_MS))
        else:
            age = max(0, i - self.entry_bar_i)
        mom = self._tn6(i, side_ask)
        if mom >= HOLD_ALIVE_10_10:
            self.mom_dead = 0
        elif mom <= -HOLD_DEAD_10_10:
            self.mom_dead += 1
        cl = g
        if self.mfe_bp >= BE_ARM_BP_10_10:
            self.armed_be = True
        reason = ""
        close_bp = cl
        if cl <= -SL_BP_10_10:
            reason, close_bp = "hard_sl", cl
        elif self.armed_be and cl <= 0:
            reason, close_bp = "be_stop", max(0.0, cl)
        elif self.mom_dead >= HOLD_PRE_10_10:
            reason, close_bp = "mom_dead", cl
        elif cl >= FADE_TP_BP_10_10 and mom < HOLD_ALIVE_10_10:
            reason, close_bp = "fade_tp", cl
        elif age >= MAX_HOLD_BARS_10_10:
            reason, close_bp = "timeout", cl
        if not reason:
            return {
                "action": "hold",
                "reason": "POSITION_RUNNING",
                "current_pnl": self._yen(cl),
                "mfe_bp": self.mfe_bp,
            }
        self.cooldown_until_ms = int(bar["start_ms"]) + COOLDOWN_BARS_10_10 * BAR_MS
        return {
            "action": "exit",
            "reason": reason,
            "pnl": self._yen(close_bp),
            "gross_bp": close_bp,
            "net_bp": close_bp - COST_BP,
            "entry_price": bar["close"],
            "order_type": "MARKET",
        }

    def _entry_decision(
        self, imb: float, ask_depth: float, bid_depth: float
    ) -> Tuple[Optional[str], float, str]:
        hist = list(self._imb_hist)
        if len(hist) < CALIB_MIN:
            # Bootstrap: sign-following until rank window fills.
            if imb > 0.0 and ask_depth <= self._ask_cut:
                return "buy", imb, "bootstrap_bid"
            if imb < 0.0 and bid_depth <= self._bid_cut:
                return "sell", -imb, "bootstrap_ask"
            return None, 0.0, "bootstrap_wait"

        rank = _rank(hist, imb)
        if rank >= IMB_BUY_RANK and ask_depth <= self._ask_cut:
            return "buy", imb, f"rank={rank:.2f}>={IMB_BUY_RANK:.2f}"
        if rank <= IMB_SELL_RANK and bid_depth <= self._bid_cut:
            return "sell", -imb, f"rank={rank:.2f}<={IMB_SELL_RANK:.2f}"
        return None, 0.0, f"rank={rank:.2f}"

    def on_tick(
        self,
        mid_price: float,
        best_bid: float,
        best_ask: float,
        taker_vol_bid: float = 0.0,
        taker_vol_ask: float = 0.0,
        adverse_score: float = 0.0,
        cancel_recommendation: bool = False,
        avoidance_on: bool = False,
        bid_depth_1: float = 0.0,
        ask_depth_1: float = 0.0,
        now: Optional[float] = None,
        imbalance: float = 0.0,
        total_ask_depth: float = 0.0,
        total_bid_depth: float = 0.0,
        ask_depth: float = 0.0,
        bid_depth: float = 0.0,
        **kwargs
    ) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        mid = float(mid_price)

        kwargs.setdefault("total_ask_depth", float(total_ask_depth or 0.0))
        kwargs.setdefault("total_bid_depth", float(total_bid_depth or 0.0))
        kwargs.setdefault("ask_depth", float(ask_depth or 0.0))
        kwargs.setdefault("bid_depth", float(bid_depth or 0.0))

        closed = self._roll(
            ts, mid, float(bid_depth_1), float(ask_depth_1),
            float(taker_vol_bid), float(taker_vol_ask),
        )
        if closed is None:
            return {"action": "hold", "reason": "BAR_OPEN"}

        n = len(self.bars)
        i = n - 1

        imb = float(imbalance or 0.0)
        ask_d = self._resolve_depth("ask", float(ask_depth_1 or 0.0), kwargs)
        ask_l1 = self._using_l1_depth
        bid_d = self._resolve_depth("bid", float(bid_depth_1 or 0.0), kwargs)
        self._using_l1_depth = ask_l1 or self._using_l1_depth
        # Always learn distributions (warmup / in-position / cooldown).
        self._update_hist(imb, ask_d, bid_d)

        if self.position_side:
            res = self._exit_on_bar(i, mid)
            if res.get("action") == "exit" and self.cooldown_until_ms > 0:
                bar_ms = int(self.bars[i]["start_ms"])
                self.cooldown_until_ms = bar_ms + COOLDOWN_BARS_10_10 * BAR_MS
            return res

        if n < WARMUP_BARS:
            self._debug_log(f"WARMUP: len(bars)={n}")
            return {"action": "hold", "reason": "WARMUP"}

        if self.cooldown_until_ms > 0 and int(self.bars[i]["start_ms"]) <= self.cooldown_until_ms:
            return {"action": "hold", "reason": "COOLDOWN"}

        side, score, detail = self._entry_decision(imb, ask_d, bid_d)
        self._debug_log(
            f"imb={imb:.4f} ask_depth={ask_d:.4f} bid_depth={bid_d:.4f} "
            f"side={side} detail={detail} ask_cut={self._ask_cut:.4f} "
            f"bid_cut={self._bid_cut:.4f} l1={self._using_l1_depth}"
        )

        if side in ("buy", "sell"):
            self.score = score
            self.p2 = ask_d if side == "buy" else bid_d
            return {
                "action": side,
                "reason": f"TF2B_10.10 {side} imb={imb:.3f} {detail}",
                "entry_price": mid,
                "order_type": "MARKET",
                "score": score,
                "p2": self.p2,
            }

        return {"action": "hold", "reason": "NO_STATE_MATCH"}
