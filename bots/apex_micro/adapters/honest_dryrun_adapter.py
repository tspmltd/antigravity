"""Strict honest dry-run adapter: 120ms RTT, queue, no phantom cross.

Independent reimplementation for APEX_MICRO — does NOT import Unified/WOBIMM modules.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

CANCEL_RTT_MS = 120
MAX_QUEUE_AHEAD_BTC = 0.01
HEAD_EPS = 1e-8


@dataclass
class WorkingOrder:
    side: str
    px: float
    size_btc: float
    queue_ahead_btc: float
    posted_ts_ms: int
    cancel_requested_ts_ms: Optional[int] = None
    alive: bool = True


@dataclass
class HonestDryrunAdapter:
    """Paper book with queue consumption + cancel RTT; never fabricates cross fills."""

    rtt_ms: int = CANCEL_RTT_MS
    max_queue_ahead_btc: float = MAX_QUEUE_AHEAD_BTC
    working: Optional[WorkingOrder] = None
    fills: List[Dict[str, Any]] = field(default_factory=list)
    posts: int = 0
    rejects: int = 0

    def reset(self) -> None:
        self.working = None
        self.fills.clear()
        self.posts = 0
        self.rejects = 0

    @staticmethod
    def queue_ahead(levels: List[Dict[str, float]], price: float, side: str) -> float:
        total = 0.0
        side_u = side.upper()
        for lvl in levels or []:
            try:
                px = float(lvl.get("price") or 0.0)
                sz = float(lvl.get("size") or 0.0)
            except (TypeError, ValueError):
                continue
            if px <= 0 or sz <= 0:
                continue
            if side_u == "BUY" and px + 1e-12 >= price:
                total += sz
            elif side_u == "SELL" and px - 1e-12 <= price:
                total += sz
        return total

    def post_maker(
        self,
        side: str,
        px: float,
        size_btc: float,
        ts_ms: int,
        levels: List[Dict[str, float]],
        bid: float,
        ask: float,
    ) -> Tuple[bool, str]:
        """Post only if price does not cross and queue ahead is thin."""
        side_u = side.upper()
        # No phantom cross: BUY must be < ask, SELL must be > bid
        if side_u == "BUY" and ask > 0 and px >= ask - HEAD_EPS:
            self.rejects += 1
            return False, "REJECT_WOULD_CROSS_ASK"
        if side_u == "SELL" and bid > 0 and px <= bid + HEAD_EPS:
            self.rejects += 1
            return False, "REJECT_WOULD_CROSS_BID"
        q = self.queue_ahead(levels, px, side_u)
        if q > self.max_queue_ahead_btc + HEAD_EPS:
            self.rejects += 1
            return False, f"REJECT_QUEUE_TOO_DEEP q={q:.4f}"
        self.working = WorkingOrder(
            side=side_u,
            px=float(px),
            size_btc=float(size_btc),
            queue_ahead_btc=q,
            posted_ts_ms=int(ts_ms),
        )
        self.posts += 1
        return True, f"POSTED q_ahead={q:.4f}"

    def request_cancel(self, ts_ms: int) -> str:
        if self.working is None or not self.working.alive:
            return "NO_WORKING"
        if self.working.cancel_requested_ts_ms is None:
            self.working.cancel_requested_ts_ms = int(ts_ms)
        return "CANCEL_PENDING_RTT"

    def on_market(
        self,
        ts_ms: int,
        bid: float,
        ask: float,
        last_px: float,
        last_size: float,
        last_side: str,
    ) -> Optional[Dict[str, Any]]:
        """Advance queue / fill / expire cancel RTT. Returns fill dict or None."""
        w = self.working
        if w is None or not w.alive:
            return None

        # Cancel becomes dead after RTT
        if w.cancel_requested_ts_ms is not None:
            if ts_ms - w.cancel_requested_ts_ms >= self.rtt_ms:
                w.alive = False
                self.working = None
                return None
            # still fillable during RTT window

        # Consume queue ahead with opposing taker prints
        side_u = (last_side or "").upper()
        if last_size > 0 and last_px > 0:
            if w.side == "BUY" and side_u == "SELL" and last_px <= w.px + HEAD_EPS:
                w.queue_ahead_btc = max(0.0, w.queue_ahead_btc - last_size)
            elif w.side == "SELL" and side_u == "BUY" and last_px >= w.px - HEAD_EPS:
                w.queue_ahead_btc = max(0.0, w.queue_ahead_btc - last_size)

        # Fill only at head after queue eaten, and book touches our price
        if w.queue_ahead_btc > HEAD_EPS:
            return None
        touched = False
        if w.side == "BUY" and last_px > 0 and last_px <= w.px + HEAD_EPS and side_u == "SELL":
            touched = True
        if w.side == "SELL" and last_px > 0 and last_px >= w.px - HEAD_EPS and side_u == "BUY":
            touched = True
        # Head-cross: opposing touch through our price
        if w.side == "BUY" and ask > 0 and ask <= w.px + HEAD_EPS:
            touched = True
        if w.side == "SELL" and bid > 0 and bid >= w.px - HEAD_EPS:
            touched = True
        if not touched:
            return None

        fill = {
            "ts_ms": ts_ms,
            "side": w.side,
            "px": w.px,
            "size_btc": w.size_btc,
            "src": "HONEST_QUEUE",
            "rtt_ms": self.rtt_ms,
        }
        self.fills.append(fill)
        w.alive = False
        self.working = None
        return fill

    def taker_enter(
        self,
        side: str,
        size_btc: float,
        bid: float,
        ask: float,
        signal_ts_ms: int,
        fill_ts_ms: int,
    ) -> Dict[str, Any]:
        """Active taker entry: cross opposing touch after >= rtt_ms from signal. No maker wait."""
        if fill_ts_ms - signal_ts_ms < self.rtt_ms:
            raise ValueError(
                f"taker_enter RTT violation: Δ={fill_ts_ms - signal_ts_ms}ms < {self.rtt_ms}ms"
            )
        side_u = side.upper()
        if side_u == "BUY":
            px = float(ask)  # pay the ask
        else:
            px = float(bid)  # hit the bid
        if px <= 0:
            raise ValueError("taker_enter: invalid opposing touch")
        fill = {
            "ts_ms": fill_ts_ms,
            "side": side_u,
            "px": px,
            "size_btc": float(size_btc),
            "src": "TAKER_CROSS_ENTRY",
            "rtt_ms": self.rtt_ms,
            "signal_ts_ms": int(signal_ts_ms),
            "delay_ms": int(fill_ts_ms - signal_ts_ms),
        }
        self.fills.append(fill)
        self.posts += 1
        return fill

    def taker_exit(self, side: str, size_btc: float, bid: float, ask: float, ts_ms: int) -> Dict[str, Any]:
        """Snapshot cross exit (pay the touch). No phantom mid fill."""
        side_u = side.upper()
        if side_u == "SELL":  # flatten long
            px = float(bid)
        else:
            px = float(ask)
        fill = {
            "ts_ms": ts_ms,
            "side": side_u,
            "px": px,
            "size_btc": size_btc,
            "src": "TAKER_CROSS_SNAPSHOT",
            "rtt_ms": self.rtt_ms,
        }
        self.fills.append(fill)
        return fill
