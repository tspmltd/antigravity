"""O(1) rolling microstructure features for APEX_MICRO (Round-3 aware)."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, Optional, Tuple


@dataclass
class BookTick:
    ts_ms: int
    mid: float
    bid: float
    ask: float
    spread_bp: float
    wobi_l1: float
    total_bid_depth: float
    total_ask_depth: float
    cancel_rate: float
    refill_rate: float
    taker_aggressiveness: float
    taker_volume_ask: float
    taker_volume_bid: float
    micro_dev: float = 0.0
    bid_depth_1: float = 0.0
    ask_depth_1: float = 0.0


@dataclass
class FeatureEngine:
    windows_ms: Tuple[int, ...] = (25, 100, 250, 500, 1000)
    _hist: Deque[BookTick] = field(default_factory=deque)
    _mids: Deque[Tuple[int, float]] = field(default_factory=deque)
    _sell_streak: int = 0
    _last: Optional[BookTick] = None
    _prev_cancel_1s: Optional[Tuple[int, float]] = None

    def reset(self) -> None:
        self._hist.clear()
        self._mids.clear()
        self._sell_streak = 0
        self._last = None
        self._prev_cancel_1s = None

    def _trim(self, now_ms: int) -> None:
        horizon = 60_000
        while self._hist and now_ms - self._hist[0].ts_ms > horizon:
            self._hist.popleft()
        while self._mids and now_ms - self._mids[0][0] > horizon:
            self._mids.popleft()

    def _lookback(self, now_ms: int, lag_ms: int) -> Optional[BookTick]:
        target = now_ms - lag_ms
        found: Optional[BookTick] = None
        for t in self._hist:
            if t.ts_ms <= target:
                found = t
            else:
                break
        return found

    def update(self, tick: BookTick) -> Dict[str, float]:
        self._trim(tick.ts_ms)
        self._mids.append((tick.ts_ms, tick.mid))

        if tick.taker_volume_ask > 0.01:
            self._sell_streak += 1
        else:
            self._sell_streak = 0

        micro_bp = abs(tick.micro_dev) / tick.mid * 10000.0 if tick.mid > 0 else 0.0
        feats: Dict[str, float] = {
            "spread_bp": float(tick.spread_bp),
            "wobi_l1": float(tick.wobi_l1),
            "micro_dev": float(tick.micro_dev),
            "micro_bp": float(micro_bp),
            "taker_aggressiveness": float(tick.taker_aggressiveness),
            "cancel_rate": float(tick.cancel_rate),
            "refill_rate": float(tick.refill_rate),
            "taker_sell_streak": float(self._sell_streak),
            "cancel_minus_refill": float(tick.cancel_rate - tick.refill_rate),
            "log_depth_ratio_l5": float(
                __import__("math").log((tick.total_bid_depth + 1e-6) / (tick.total_ask_depth + 1e-6))
            ),
        }

        # Momentum onset (5s / 15s) + stretch filter (60s)
        def _ret_at(lag_ms: int) -> float:
            mid_lb = None
            for ts, m in self._mids:
                if tick.ts_ms - ts >= lag_ms:
                    mid_lb = m
                else:
                    break
            if mid_lb and mid_lb > 0 and tick.mid > 0:
                return (tick.mid / mid_lb - 1.0) * 10000.0
            return 0.0

        feats["ret_5s_bp"] = _ret_at(5_000)
        feats["ret_10s_bp"] = _ret_at(10_000)
        feats["ret_15s_bp"] = _ret_at(15_000)
        feats["ret_60s_bp"] = _ret_at(60_000)
        feats["ret_60s_bp_abs"] = abs(feats["ret_60s_bp"])
        feats["mom_5_10_bp"] = max(feats["ret_5s_bp"], feats["ret_10s_bp"])
        feats["mom_5_15_bp"] = max(feats["mom_5_10_bp"], feats["ret_15s_bp"])

        # 10s range vol (H9 moderate regime)
        mids10 = [m for ts, m in self._mids if tick.ts_ms - ts <= 10_000]
        if len(mids10) >= 2 and tick.mid > 0:
            feats["vol_10s_bp"] = (max(mids10) / tick.mid - min(mids10) / tick.mid) * 10000.0
        else:
            feats["vol_10s_bp"] = 0.0
        feats["h9_moderate"] = 1.0 if 1.5 <= feats["vol_10s_bp"] <= 6.0 else 0.0

        # cancel change ~1s
        prev1 = self._lookback(tick.ts_ms, 1000)
        cancel_chg = (tick.cancel_rate - prev1.cancel_rate) if prev1 else 0.0
        feats["cancel_chg_1s"] = float(cancel_chg)
        fake = 1.0 if (cancel_chg > 0.05 and tick.taker_aggressiveness <= 1e-12) else 0.0
        feats["fake_cancel_only"] = fake
        feats["not_fake_cancel_only"] = 1.0 - fake

        aligned = 1.0 if (tick.wobi_l1 > 0 and tick.micro_dev > 0) or (tick.wobi_l1 < 0 and tick.micro_dev < 0) else 0.0
        feats["wobi_micro_aligned"] = aligned

        for w in self.windows_ms:
            prev = self._lookback(tick.ts_ms, w)
            tag = f"{w}ms"
            if prev is None or prev.total_bid_depth <= 0:
                feats[f"wobi_velocity_{tag}"] = 0.0
                feats[f"bid_depth_decay_{tag}"] = 0.0
                feats[f"ask_depth_decay_{tag}"] = 0.0
                feats[f"taker_agg_chg_{tag}"] = 0.0
            else:
                feats[f"wobi_velocity_{tag}"] = float(tick.wobi_l1 - prev.wobi_l1)
                feats[f"bid_depth_decay_{tag}"] = float(
                    (tick.total_bid_depth - prev.total_bid_depth) / max(prev.total_bid_depth, 1e-12)
                )
                feats[f"ask_depth_decay_{tag}"] = float(
                    (tick.total_ask_depth - prev.total_ask_depth) / max(prev.total_ask_depth, 1e-12)
                )
                feats[f"taker_agg_chg_{tag}"] = float(
                    tick.taker_aggressiveness - prev.taker_aggressiveness
                )
        # aliases used by Phase3 toxicity veto / research H3-H5 names
        feats["wobi_velocity_1s"] = feats.get("wobi_velocity_1000ms", 0.0)
        feats["bid_depth_decay_1s"] = feats.get("bid_depth_decay_1000ms", 0.0)
        feats["ask_depth_decay_1s"] = feats.get("ask_depth_decay_1000ms", 0.0)

        prev500 = self._lookback(tick.ts_ms, 500)
        if prev500 is None:
            feats["cancel_refill_asymmetry"] = 0.0
        else:
            cancel_up = tick.cancel_rate - prev500.cancel_rate
            refill_dn = prev500.refill_rate - tick.refill_rate
            feats["cancel_refill_asymmetry"] = (
                float(cancel_up + refill_dn) if cancel_up > 0 and refill_dn >= 0 else 0.0
            )
        feats["streak_x_asym"] = feats["taker_sell_streak"] * feats["cancel_refill_asymmetry"]

        self._hist.append(tick)
        self._last = tick
        return feats
