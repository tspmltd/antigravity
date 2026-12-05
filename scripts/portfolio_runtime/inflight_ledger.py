# -*- coding: utf-8 -*-
"""InFlightOrderLedger — optimistic net + anti-chatter for 100ms execution."""
from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict, List, Optional, Tuple

UNIT_BTC = 0.001
MIN_ORDER_INTERVAL_SEC = 5.0
MAX_ROUND_TRIPS_PER_15S = 1
ROUND_TRIP_WINDOW_S = 15.0
INFLIGHT_TIMEOUT_S = 8.0


@dataclass
class InFlightRecord:
    client_oid: str
    side: str
    delta_btc: float  # signed: +BUY / -SELL
    ts: float
    expected_net: float


@dataclass
class LedgerSnapshot:
    venue_net_btc: float
    inflight_pending_delta_btc: float
    effective_net_btc: float
    in_flight: bool
    last_side: str
    last_order_ts: float
    open_oids: List[str] = field(default_factory=list)


class InFlightOrderLedger:
    """Track pending delta so 100ms ticks never re-fire while REST lags."""

    def __init__(
        self,
        *,
        min_order_interval_sec: float = MIN_ORDER_INTERVAL_SEC,
        max_round_trips_per_15s: int = MAX_ROUND_TRIPS_PER_15S,
        inflight_timeout_s: float = INFLIGHT_TIMEOUT_S,
    ) -> None:
        self.min_order_interval_sec = float(min_order_interval_sec)
        self.max_round_trips_per_15s = int(max_round_trips_per_15s)
        self.inflight_timeout_s = float(inflight_timeout_s)
        self._lock = threading.Lock()
        self.inflight_pending_delta_btc = 0.0
        self.records: List[InFlightRecord] = []
        self.last_order_ts = 0.0
        self.last_side = ""
        self._rt_ts: Deque[float] = deque()
        self.orders_blocked_chatter = 0
        self.orders_blocked_inflight = 0

    def effective_net(self, venue_net_btc: float) -> float:
        with self._lock:
            return float(venue_net_btc) + float(self.inflight_pending_delta_btc)

    def pending_count(self) -> int:
        """Active pending / open in-flight records (0 ⇒ ledger idle)."""
        with self._lock:
            if self.records:
                return len(self.records)
            if abs(self.inflight_pending_delta_btc) > 1e-12:
                return 1
            return 0

    def snapshot(self, venue_net_btc: float) -> LedgerSnapshot:
        with self._lock:
            pend = float(self.inflight_pending_delta_btc)
            return LedgerSnapshot(
                venue_net_btc=float(venue_net_btc),
                inflight_pending_delta_btc=pend,
                effective_net_btc=float(venue_net_btc) + pend,
                in_flight=abs(pend) > 1e-12 or bool(self.records),
                last_side=self.last_side,
                last_order_ts=self.last_order_ts,
                open_oids=[r.client_oid for r in self.records],
            )

    def allow_dispatch(
        self, *, side: str, now: Optional[float] = None
    ) -> Tuple[bool, str]:
        """Anti-chatter: min 5s between orders; max 1 round-trip / 15s."""
        t = float(now if now is not None else time.time())
        side_u = str(side).upper()
        with self._lock:
            if abs(self.inflight_pending_delta_btc) > 1e-12 or self.records:
                self.orders_blocked_inflight += 1
                return False, "in_flight"
            if self.last_order_ts > 0 and (t - self.last_order_ts) < self.min_order_interval_sec:
                self.orders_blocked_chatter += 1
                return False, "min_order_interval"
            # Round-trip = opposite side after a prior order
            is_reversal = bool(self.last_side) and self.last_side != side_u
            # prune RT window
            while self._rt_ts and (t - self._rt_ts[0]) > ROUND_TRIP_WINDOW_S:
                self._rt_ts.popleft()
            if is_reversal and len(self._rt_ts) >= self.max_round_trips_per_15s:
                self.orders_blocked_chatter += 1
                return False, "max_round_trip_15s"
            return True, "ok"

    def record_dispatch(
        self,
        *,
        side: str,
        size: float,
        venue_net_btc: float,
        now: Optional[float] = None,
        client_oid: Optional[str] = None,
    ) -> InFlightRecord:
        t = float(now if now is not None else time.time())
        side_u = str(side).upper()
        signed = float(size) if side_u == "BUY" else -float(size)
        oid = client_oid or f"agy-{uuid.uuid4().hex[:16]}"
        with self._lock:
            is_reversal = bool(self.last_side) and self.last_side != side_u
            if is_reversal:
                self._rt_ts.append(t)
            expected = float(venue_net_btc) + float(self.inflight_pending_delta_btc) + signed
            self.inflight_pending_delta_btc += signed
            rec = InFlightRecord(
                client_oid=oid,
                side=side_u,
                delta_btc=signed,
                ts=t,
                expected_net=expected,
            )
            self.records.append(rec)
            self.last_order_ts = t
            self.last_side = side_u
            return rec

    def reconcile_venue(
        self, venue_net_btc: float, *, now: Optional[float] = None
    ) -> Dict[str, float]:
        """Clear pending when venue catches expected net, or on timeout."""
        t = float(now if now is not None else time.time())
        with self._lock:
            if not self.records:
                self.inflight_pending_delta_btc = 0.0
                return {
                    "cleared": 0.0,
                    "pending": 0.0,
                    "effective": float(venue_net_btc),
                }
            # If venue matches latest expected, clear all
            latest = self.records[-1]
            if abs(float(venue_net_btc) - float(latest.expected_net)) <= UNIT_BTC * 0.25:
                cleared = float(self.inflight_pending_delta_btc)
                self.records.clear()
                self.inflight_pending_delta_btc = 0.0
                return {
                    "cleared": cleared,
                    "pending": 0.0,
                    "effective": float(venue_net_btc),
                }
            # Timeout: drop ledger and trust venue
            oldest = self.records[0].ts
            if (t - oldest) >= self.inflight_timeout_s:
                cleared = float(self.inflight_pending_delta_btc)
                self.records.clear()
                self.inflight_pending_delta_btc = 0.0
                return {
                    "cleared": cleared,
                    "pending": 0.0,
                    "effective": float(venue_net_btc),
                    "timeout": 1.0,
                }
            return {
                "cleared": 0.0,
                "pending": float(self.inflight_pending_delta_btc),
                "effective": float(venue_net_btc) + float(self.inflight_pending_delta_btc),
            }

    def rollback_last(self) -> None:
        with self._lock:
            if not self.records:
                return
            rec = self.records.pop()
            self.inflight_pending_delta_btc -= rec.delta_btc
            if abs(self.inflight_pending_delta_btc) < 1e-12:
                self.inflight_pending_delta_btc = 0.0


class TargetDwellGuard:
    """Hold execution target to prevent 1s tip ping-pong (shadow + live)."""

    def __init__(
        self,
        *,
        min_interval_sec: float = MIN_ORDER_INTERVAL_SEC,
        max_round_trips_per_15s: int = MAX_ROUND_TRIPS_PER_15S,
    ) -> None:
        self.min_interval_sec = float(min_interval_sec)
        self.max_round_trips_per_15s = int(max_round_trips_per_15s)
        self.held_target = 0.0
        self.last_change_ts = 0.0
        self.last_sign = 0  # -1/0/+1 of held
        self._rt_ts: Deque[float] = deque()
        self.blocks = 0
        self._last_block_desired: Optional[float] = None

    def apply(self, desired: float, *, now: Optional[float] = None) -> Tuple[float, str]:
        t = float(now if now is not None else time.time())
        d = float(desired)
        if abs(d - self.held_target) < UNIT_BTC * 0.5:
            self._last_block_desired = None
            return self.held_target, "hold"
        # Always allow flatten to flat (risk-off / genuine exit) — never block exits
        if abs(d) < UNIT_BTC * 0.5:
            self.held_target = 0.0
            self.last_change_ts = t
            self._last_block_desired = None
            return 0.0, "flatten"
        new_sign = 0 if abs(d) < 1e-12 else (1 if d > 0 else -1)
        is_reversal = self.last_sign != 0 and new_sign != 0 and new_sign != self.last_sign

        def _block(reason: str) -> Tuple[float, str]:
            # Count once per distinct blocked desired (avoid 100ms spam)
            if (
                self._last_block_desired is None
                or abs(d - self._last_block_desired) > UNIT_BTC * 0.5
            ):
                self.blocks += 1
                self._last_block_desired = d
            return self.held_target, reason

        if self.last_change_ts > 0 and (t - self.last_change_ts) < self.min_interval_sec:
            return _block("min_order_interval")
        while self._rt_ts and (t - self._rt_ts[0]) > ROUND_TRIP_WINDOW_S:
            self._rt_ts.popleft()
        if is_reversal and len(self._rt_ts) >= self.max_round_trips_per_15s:
            return _block("max_round_trip_15s")
        if is_reversal:
            self._rt_ts.append(t)
        self.held_target = d
        self.last_change_ts = t
        self._last_block_desired = None
        if abs(d) >= 1e-12:
            self.last_sign = new_sign
        return self.held_target, "ok"
