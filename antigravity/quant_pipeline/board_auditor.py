"""Board Auditor Module for TF2B Strategy (Signal Auditor / Context Verification).

Maintains a rolling ring buffer (Context Memory) of the past 180 seconds of order book,
flow, and micro-price metrics. Audits raw State A candidates to reject false breakouts,
falling knives, and spoofing before execution, eliminating 'mom_dead' exits.
"""
from __future__ import annotations

import collections
import time
from typing import Any, Deque, Dict, List, Optional, Tuple


class ContextMemoryBuffer:
    """Rolling ring buffer holding past snapshots (default 180 seconds)."""

    def __init__(self, max_seconds: float = 180.0):
        self.max_seconds = max_seconds
        self.buffer: Deque[Dict[str, Any]] = collections.deque()

    def append(self, snap_dict: Dict[str, Any]) -> None:
        now = snap_dict.get("ts", time.time())
        self.buffer.append(snap_dict)
        # Expire older snapshots
        cutoff = now - self.max_seconds
        while self.buffer and self.buffer[0].get("ts", 0.0) < cutoff:
            self.buffer.popleft()

    def get_history(self) -> List[Dict[str, Any]]:
        return list(self.buffer)

    def __len__(self) -> int:
        return len(self.buffer)


class BoardAuditor:
    """Signal Auditor verifying market microstructure context.
    
    Can operate in:
    1. Heuristic / Feature Context Mode (Ultra-fast, zero latency)
    2. Multi-LLM / HydraFusion Interface Mode (Asynchronous evaluation)
    """

    def __init__(self, window_seconds: float = 180.0):
        self.memory = ContextMemoryBuffer(max_seconds=window_seconds)

    def on_snapshot(
        self,
        ts: float,
        mid_price: float,
        best_bid: float,
        best_ask: float,
        imbalance: float,
        taker_vol_bid: float = 0.0,
        taker_vol_ask: float = 0.0,
        ask_depth: float = 0.0,
        bid_depth: float = 0.0,
        bid_refill: float = 0.0,
        ask_cancel: float = 0.0,
        bid_cancel: float = 0.0,
        micro_dev: float = 0.0,
        flow_delta: float = 0.0,
    ) -> None:
        self.memory.append({
            "ts": ts,
            "mid": mid_price,
            "spread": best_ask - best_bid,
            "imbalance": imbalance,
            "taker_vol_bid": taker_vol_bid,
            "taker_vol_ask": taker_vol_ask,
            "ask_depth": ask_depth,
            "bid_depth": bid_depth,
            "bid_refill": bid_refill,
            "ask_cancel": ask_cancel,
            "bid_cancel": bid_cancel,
            "micro_dev": micro_dev,
            "flow_delta": flow_delta,
        })

    def audit_entry(
        self,
        signal_side: str,
        current_mid: float,
        current_imbalance: float,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Audits a candidate signal against Context Memory.
        
        Returns:
            Dict containing:
                approved: bool
                confidence: int (0-100)
                spoofing_risk: int (0-100)
                absorption_score: int (0-100)
                reasons: List[str]
        """
        history = self.memory.get_history()
        if len(history) < 3:
            # Insufficient memory buffer (warmup) -> Approve cautiously with lower confidence
            return {
                "approved": True,
                "confidence": 60,
                "spoofing_risk": 20,
                "absorption_score": 60,
                "reasons": ["WARMUP_BUFFER"],
            }

        now = history[-1]["ts"]
        
        # 1. Past 60s & 180s Price Momentum
        obs_60 = [h for h in history if now - 60.0 <= h["ts"] <= now]
        obs_180 = history

        mid_now = history[-1]["mid"]
        p60_bp = ((mid_now - obs_60[0]["mid"]) / obs_60[0]["mid"] * 1e4) if obs_60 else 0.0
        p180_bp = ((mid_now - obs_180[0]["mid"]) / obs_180[0]["mid"] * 1e4) if obs_180 else 0.0

        # 2. Taker Flow context
        taker_buys = sum(h["taker_vol_bid"] for h in obs_180)
        taker_sells = sum(h["taker_vol_ask"] for h in obs_180)
        tot_flow = taker_buys + taker_sells
        flow_ratio = (taker_buys - taker_sells) / (tot_flow + 1e-6)

        # 3. Refill vs Cancel context (Absorption Proxy)
        avg_bid_refill = sum(h.get("bid_refill", 0.0) for h in obs_60) / len(obs_60)
        avg_bid_cancel = sum(h.get("bid_cancel", 0.0) for h in obs_60) / len(obs_60)
        avg_micro_dev = sum(h.get("micro_dev", 0.0) for h in obs_60) / len(obs_60)

        # Rejection Conditions:
        reasons = []
        spoofing_risk = 10
        absorption_score = 80

        if signal_side.lower() == "buy":
            # Condition A: Falling Knife (Price actively dumping over past 60-180s)
            if p60_bp < -1.0 and p180_bp < -2.0:
                reasons.append(f"FALLING_KNIFE(p60={p60_bp:.1f}bp, p180={p180_bp:.1f}bp)")
                absorption_score -= 40

            # Condition B: Severe Taker Sell Dump ongoing
            if flow_ratio < -0.40 and p60_bp < 0.0:
                reasons.append(f"SELL_DUMP(flow_ratio={flow_ratio:.2f})")
                absorption_score -= 30

            # Condition C: Micro Price Heavy Discount (Indicates fake bid or bid-side decay)
            if avg_micro_dev < -800.0:
                reasons.append(f"MICRO_DISCOUNT(dev={avg_micro_dev:.0f})")
                spoofing_risk += 50

            # Condition D: High Bid Cancel with Low Refill (Flipping / Spoofing)
            if avg_bid_cancel > 5.0 and (avg_bid_cancel > avg_bid_refill * 1.5):
                reasons.append("HIGH_BID_CANCELLATION")
                spoofing_risk += 40

        approved = len(reasons) == 0
        confidence = 92 if approved else max(10, 80 - len(reasons) * 30)

        return {
            "approved": approved,
            "confidence": confidence,
            "spoofing_risk": spoofing_risk,
            "absorption_score": max(0, absorption_score),
            "reasons": reasons,
            "context": {
                "p60_bp": round(p60_bp, 2),
                "p180_bp": round(p180_bp, 2),
                "flow_ratio": round(flow_ratio, 2),
                "micro_dev": round(avg_micro_dev, 1),
            },
        }
