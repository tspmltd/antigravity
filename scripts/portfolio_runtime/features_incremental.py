# -*- coding: utf-8 -*-
"""O(1) incremental tip features for TF M2 + MM tip proxies.

Target: on_tick < 5ms. Approximates batch compute_m2_features tip signs for parity.
WIRE=NO LIVE=OFF.
"""
from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, Optional, Tuple

from antigravity.quant_pipeline.feeder_ipc import TickFrame

# Windows (seconds)
W_10S = 10.0
W_30S = 30.0
W_15M = 900.0
W_5M = 300.0
W_10M = 600.0
W_900S = 900.0
COOLDOWN_S = 60.0
TREND_VR = 2.0
TREND_IMB = 0.85
# Match tape_feature_lab/features/proverb_setups.py (dryrun truth)
OVERHEAT_BP = 20.0
STALL_FRAC = 0.25
OPP_FLOW = 0.65
OH_DRY_FRAC = 0.5


@dataclass
class _MonoExtrema:
    """Amortized O(1) sliding-window max/min on (t, value)."""

    window_s: float
    want_max: bool = True
    q: Deque[Tuple[float, float]] = field(default_factory=deque)

    def push(self, t: float, v: float) -> None:
        if self.want_max:
            while self.q and self.q[-1][1] <= v:
                self.q.pop()
        else:
            while self.q and self.q[-1][1] >= v:
                self.q.pop()
        self.q.append((t, v))
        self._expire(t)

    def _expire(self, t: float) -> None:
        cutoff = t - self.window_s
        while self.q and self.q[0][0] < cutoff:
            self.q.popleft()

    def value(self, t: float) -> Optional[float]:
        self._expire(t)
        return self.q[0][1] if self.q else None


class IncrementalM2Features:
    def __init__(self) -> None:
        self.t: float = 0.0
        self.mid: float = 0.0
        # 10s print sums
        self._prints_10s: Deque[Tuple[float, float, float]] = deque()  # t, buy, sell
        self._buy10 = 0.0
        self._sell10 = 0.0
        # 15m volume for VR baseline (coarse 1s buckets)
        self._vol_15m: Deque[Tuple[float, float]] = deque()
        self._vol15_sum = 0.0
        # mid returns for vol proxy
        self._rets_5m: Deque[Tuple[float, float]] = deque()
        self._ret5_sum = 0.0
        self._ret5_sumsq = 0.0
        self._rets_15m: Deque[Tuple[float, float]] = deque()
        self._ret15_sum = 0.0
        self._ret15_sumsq = 0.0
        self._prev_mid = 0.0
        # breakout: 900s high/low + flow EMA
        self._hi900 = _MonoExtrema(W_900S, want_max=True)
        self._lo900 = _MonoExtrema(W_900S, want_max=False)
        self._flow_ema = 0.0
        # overheat: dryrun-parity multi-horizon mid returns + stall/dry/opp-flow
        # (replaces broken tick-EMA which zero-fired at 100–200ms cadence)
        self._mids_30s: Deque[Tuple[float, float]] = deque()
        self._mids_5m: Deque[Tuple[float, float]] = deque()
        self._mids_10m: Deque[Tuple[float, float]] = deque()
        self._vol_5m: Deque[Tuple[float, float]] = deque()  # 1s buckets
        self._vol5_sum = 0.0
        # cooldowns
        self._cd_taker = -1e18
        self._cd_oh = -1e18
        self._cd_bo = -1e18
        # tip outputs
        self.tip: Dict[str, float] = {
            "taker_trend_10s_vr20_imb85_long": 0.0,
            "overheat_stall_rev": 0.0,
            "breakout_flow_900s": 0.0,
            "wobi": 0.0,
            "recent_ofi": 0.0,
            "micro_skew_bp": 0.0,
            "spread_bp": 0.0,
            # Microstructure (board-delta proxies; no REST)
            "cancel_spike_no_taker": 0.0,
            "book_replenish_ratio": 0.0,
            "queue_depletion_rate_bid": 0.0,
            "queue_depletion_rate_ask": 0.0,
            "wall_collapse_bid": 0.0,
            "wall_collapse_ask": 0.0,
        }
        # Depth history for microstructure (t, bid5, ask5, buy_print, sell_print)
        self._depth_1s: Deque[Tuple[float, float, float, float, float]] = deque()
        self._prev_bid5 = 0.0
        self._prev_ask5 = 0.0
        self.n_ticks = 0
        self.last_on_tick_ms = 0.0

    def on_tick(self, frame: TickFrame) -> Dict[str, float]:
        t0 = time.perf_counter()
        t = float(frame.wall_ms) / 1000.0
        mid = float(frame.mid) if frame.mid > 0 else self.mid
        buy = float(frame.print_buy_qty)
        sell = float(frame.print_sell_qty)
        tot = buy + sell
        self.t = t
        if mid > 0:
            if self._prev_mid > 0:
                ret_bp = (mid - self._prev_mid) / self._prev_mid * 1e4
            else:
                ret_bp = 0.0
            self._prev_mid = mid
            self.mid = mid
        else:
            ret_bp = 0.0

        # --- print 10s window ---
        self._prints_10s.append((t, buy, sell))
        self._buy10 += buy
        self._sell10 += sell
        cutoff10 = t - W_10S
        while self._prints_10s and self._prints_10s[0][0] < cutoff10:
            _, b, s = self._prints_10s.popleft()
            self._buy10 -= b
            self._sell10 -= s

        # --- 15m volume buckets (1s) ---
        bucket = math.floor(t)
        if self._vol_15m and self._vol_15m[-1][0] == bucket:
            old_t, old_v = self._vol_15m.pop()
            self._vol15_sum -= old_v
            self._vol_15m.append((bucket, old_v + tot))
            self._vol15_sum += old_v + tot
        else:
            self._vol_15m.append((bucket, tot))
            self._vol15_sum += tot
        cut15 = t - W_15M
        while self._vol_15m and self._vol_15m[0][0] < cut15:
            _, v = self._vol_15m.popleft()
            self._vol15_sum -= v

        # --- return windows for vol ---
        self._push_ret(self._rets_5m, "_ret5_sum", "_ret5_sumsq", t, ret_bp, W_5M)
        self._push_ret(self._rets_15m, "_ret15_sum", "_ret15_sumsq", t, ret_bp, W_15M)

        v10 = self._buy10 + self._sell10
        n15 = max(1, len(self._vol_15m))
        # expected 10s volume from 15m mean per-second * 10
        mean_ps = self._vol15_sum / max(W_15M, 1.0)
        expected10 = mean_ps * W_10S
        vr10 = (v10 / expected10) if expected10 > 1e-12 else 0.0
        imb10 = (abs(self._buy10 - self._sell10) / v10) if v10 > 1e-12 else 0.0
        signed = 1.0 if self._buy10 > self._sell10 else (-1.0 if self._sell10 > self._buy10 else 0.0)

        # taker trend long tip
        taker = 0.0
        if (
            vr10 >= TREND_VR
            and imb10 >= TREND_IMB
            and signed > 0
            and v10 > 0
            and (t - self._cd_taker) >= COOLDOWN_S
            and len(self._vol_15m) > 60
        ):
            taker = 1.0
            self._cd_taker = t
        elif (
            vr10 >= TREND_VR
            and imb10 >= TREND_IMB
            and signed < 0
            and v10 > 0
            and (t - self._cd_taker) >= COOLDOWN_S
            and len(self._vol_15m) > 60
        ):
            # long-only feature stores 0 for short in batch "long" series; keep 0
            taker = 0.0

        # overheat stall rev — dryrun/proverb parity (NOT tick-EMA):
        # hot = |ret_5m| or |ret_10m| >= 20bp; stall = |ret_30s| <= 0.25*|move|;
        # dry = v10 <= 0.5 * expected_from_5m; opp-flow fade + cooldown 60s.
        if mid > 0:
            self._mids_30s.append((t, mid))
            self._mids_5m.append((t, mid))
            self._mids_10m.append((t, mid))
            while self._mids_30s and self._mids_30s[0][0] < t - W_30S:
                self._mids_30s.popleft()
            while self._mids_5m and self._mids_5m[0][0] < t - W_5M:
                self._mids_5m.popleft()
            while self._mids_10m and self._mids_10m[0][0] < t - W_10M:
                self._mids_10m.popleft()
        # 5m volume buckets (1s) for dry check
        if self._vol_5m and self._vol_5m[-1][0] == bucket:
            old_t, old_v = self._vol_5m.pop()
            self._vol5_sum -= old_v
            self._vol_5m.append((bucket, old_v + tot))
            self._vol5_sum += old_v + tot
        else:
            self._vol_5m.append((bucket, tot))
            self._vol5_sum += tot
        cut5 = t - W_5M
        while self._vol_5m and self._vol_5m[0][0] < cut5:
            _, v = self._vol_5m.popleft()
            self._vol5_sum -= v

        def _ret_from(q: Deque[Tuple[float, float]]) -> float:
            if not q or mid <= 0:
                return 0.0
            m0 = q[0][1]
            if m0 <= 0:
                return 0.0
            return (mid - m0) / m0 * 1e4

        ret5 = _ret_from(self._mids_5m)
        ret10 = _ret_from(self._mids_10m)
        ret30 = _ret_from(self._mids_30s)
        hot_up = ret5 >= OVERHEAT_BP or ret10 >= OVERHEAT_BP
        hot_dn = ret5 <= -OVERHEAT_BP or ret10 <= -OVERHEAT_BP
        move_mag = max(abs(ret5), abs(ret10))
        stalled = move_mag >= OVERHEAT_BP and abs(ret30) <= STALL_FRAC * move_mag
        mean_ps_5 = self._vol5_sum / max(W_5M, 1.0)
        expected10_from_5m = mean_ps_5 * W_10S
        dry = expected10_from_5m > 1e-12 and v10 <= OH_DRY_FRAC * expected10_from_5m
        buy_ratio10 = (self._buy10 / v10) if v10 > 1e-12 else 0.5
        sell_ratio10 = (self._sell10 / v10) if v10 > 1e-12 else 0.5
        oh = 0.0
        # Require 10m mid coverage before trusting hot_up10 / hot_dn10 path
        warm_oh = bool(self._mids_10m) and (t - self._mids_10m[0][0]) >= (W_10M - 5.0)
        if warm_oh and stalled and dry and (t - self._cd_oh) >= COOLDOWN_S:
            if hot_up and sell_ratio10 >= OPP_FLOW and signed < 0:
                oh = -1.0  # fade short after up-overheat
                self._cd_oh = t
            elif hot_dn and buy_ratio10 >= OPP_FLOW and signed > 0:
                oh = 1.0  # fade long after down-overheat
                self._cd_oh = t

        # breakout flow 900s
        if mid > 0:
            self._hi900.push(t, mid)
            self._lo900.push(t, mid)
        flow = buy - sell
        self._flow_ema = 0.9 * self._flow_ema + 0.1 * flow
        hi = self._hi900.value(t)
        lo = self._lo900.value(t)
        bo = 0.0
        if hi is not None and lo is not None and mid > 0 and (t - self._cd_bo) >= COOLDOWN_S:
            rng = hi - lo
            if rng > 0:
                near_hi = (hi - mid) / rng <= 0.05
                near_lo = (mid - lo) / rng <= 0.05
                if near_hi and self._flow_ema > 0:
                    bo = 1.0
                    self._cd_bo = t
                elif near_lo and self._flow_ema < 0:
                    bo = -1.0
                    self._cd_bo = t

        # MM tip proxies
        ofi = (buy - sell) / (buy + sell + 1e-9) if (buy + sell) > 0 else 0.0
        # blend short ofi with 10s
        ofi10 = (self._buy10 - self._sell10) / (v10 + 1e-9) if v10 > 0 else ofi
        skew = float(frame.micro_skew_bp)
        wobi = max(-1.0, min(1.0, skew / 5.0 + 0.25 * ofi10))
        spread_bp = 0.0
        if frame.bb > 0 and frame.ba > frame.bb:
            spread_bp = (frame.ba - frame.bb) / frame.bb * 1e4

        # --- Microstructure from depth Δ vs prints (cancel proxy; no REST) ---
        bid5 = float(getattr(frame, "bid_depth5", 0.0) or 0.0)
        ask5 = float(getattr(frame, "ask_depth5", 0.0) or 0.0)
        if bid5 <= 0:
            bid5 = float(getattr(frame, "bb_sz", 0.0) or 0.0)
        if ask5 <= 0:
            ask5 = float(getattr(frame, "ba_sz", 0.0) or 0.0)
        self._depth_1s.append((t, bid5, ask5, buy, sell))
        cut1 = t - 1.0
        while self._depth_1s and self._depth_1s[0][0] < cut1:
            self._depth_1s.popleft()

        dep_bid = 0.0
        dep_ask = 0.0
        add_bid = 0.0
        add_ask = 0.0
        cancel_bid = 0.0
        cancel_ask = 0.0
        prev_b, prev_a = self._prev_bid5, self._prev_ask5
        for i, (tt, b5, a5, pb, ps) in enumerate(self._depth_1s):
            if i == 0:
                continue
            # Compare to previous sample in window
            pb5, pa5 = self._depth_1s[i - 1][1], self._depth_1s[i - 1][2]
            db = b5 - pb5
            da = a5 - pa5
            if db < 0:
                lost = -db
                # Depth lost beyond taker sell prints ≈ cancel on bid
                cancel_bid += max(0.0, lost - ps)
                dep_bid += lost
            elif db > 0:
                add_bid += db
            if da < 0:
                lost = -da
                cancel_ask += max(0.0, lost - pb)
                dep_ask += lost
            elif da > 0:
                add_ask += da
        self._prev_bid5 = bid5
        self._prev_ask5 = ask5

        # Rates normalized by recent depth level
        base_b = max(prev_b, bid5, 1e-9)
        base_a = max(prev_a, ask5, 1e-9)
        q_dep_bid = min(2.0, dep_bid / base_b)
        q_dep_ask = min(2.0, dep_ask / base_a)
        replenish = (add_bid + add_ask) / (dep_bid + dep_ask + 1e-9)
        replenish = max(0.0, min(5.0, replenish))
        cancel_tot = cancel_bid + cancel_ask
        taker_tot = self._buy10 + self._sell10
        # cancel_spike_no_taker ∈ [0,1]: cancel mass with thin aggressive flow
        cancel_spike = 0.0
        if cancel_tot > 1e-9:
            cancel_spike = cancel_tot / (cancel_tot + taker_tot + 1e-9)
            if taker_tot < 1e-6:
                cancel_spike = max(cancel_spike, 0.85)
        cancel_spike = max(0.0, min(1.0, cancel_spike))
        # Violent wall collapse: >40% of side depth gone in 1s with weak refill
        wall_bid = 1.0 if q_dep_bid >= 0.40 and replenish < 0.35 else 0.0
        wall_ask = 1.0 if q_dep_ask >= 0.40 and replenish < 0.35 else 0.0

        self.tip = {
            "taker_trend_10s_vr20_imb85_long": float(taker),
            "overheat_stall_rev": float(oh),
            "breakout_flow_900s": float(bo),
            "wobi": float(wobi),
            "recent_ofi": float(ofi10),
            "micro_skew_bp": float(skew),
            "spread_bp": float(spread_bp),
            "cancel_spike_no_taker": float(cancel_spike),
            "book_replenish_ratio": float(replenish),
            "queue_depletion_rate_bid": float(q_dep_bid),
            "queue_depletion_rate_ask": float(q_dep_ask),
            "wall_collapse_bid": float(wall_bid),
            "wall_collapse_ask": float(wall_ask),
        }
        self.n_ticks += 1
        self.last_on_tick_ms = (time.perf_counter() - t0) * 1000.0
        return self.tip

    def _push_ret(
        self,
        q: Deque[Tuple[float, float]],
        sum_attr: str,
        sumsq_attr: str,
        t: float,
        ret: float,
        window: float,
    ) -> None:
        s = getattr(self, sum_attr)
        ss = getattr(self, sumsq_attr)
        q.append((t, ret))
        s += ret
        ss += ret * ret
        cut = t - window
        while q and q[0][0] < cut:
            _, r = q.popleft()
            s -= r
            ss -= r * r
        setattr(self, sum_attr, s)
        setattr(self, sumsq_attr, ss)

    def tip_signal(self, feature: str) -> Optional[str]:
        v = float(self.tip.get(feature) or 0.0)
        if v > 0:
            return "BUY"
        if v < 0:
            return "SELL"
        return None

    def feature_span_s(self) -> float:
        """Approximate warm span from 15m volume bucket coverage."""
        if not self._vol_15m:
            return 0.0
        return float(self._vol_15m[-1][0] - self._vol_15m[0][0])

    def warm_from_tape(self, *, ring_minutes: float = 30.0) -> int:
        """Seed 900s/15m windows from liveparity tape so tip features are ready at arm."""
        try:
            from scripts.research.tf_dryrun.engine import load_recent_chunk
        except Exception:
            return 0
        chunk = load_recent_chunk(ring_minutes=float(ring_minutes))
        if chunk is None or chunk.n <= 0:
            return 0
        n = int(chunk.n)
        # Cap warm cost: enough rows for W_900S (~15m) tip windows
        i0 = max(0, n - 20000)
        for i in range(i0, n):
            buy = float(chunk.print_buy_qty[i])
            sell = float(chunk.print_sell_qty[i])
            prints = []
            if buy > 0:
                prints.append(("BUY", float(chunk.ba[i]), buy))
            if sell > 0:
                prints.append(("SELL", float(chunk.bb[i]), sell))
            fr = TickFrame(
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
            self.on_tick(fr)
        return n - i0
