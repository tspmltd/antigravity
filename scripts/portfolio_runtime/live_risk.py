# -*- coding: utf-8 -*-
"""LIVE risk shell — hardcoded account guards for runtime100 --mode live."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

JST = timezone(timedelta(hours=9))

# Hardcoded LIVE limits (do not override via env)
UNIT_BTC = 0.001
MAX_GROSS_BTC = 0.002
DAILY_LOSS_CAP_JPY = -500.0
MAX_CONSEC_API_ERRORS = 3
FEED_STALE_MS = 10_000
RATE_LIMIT_COOLDOWN_S = 30.0
MIN_ORDER_INTERVAL_S = 5.0  # hard anti-chatter (aligned with InFlightOrderLedger)
IN_FLIGHT_MAX_AGE_S = 10.0  # hard cap — never leave risk.in_flight stuck


@dataclass
class LiveRiskState:
    day_key: str = ""
    day_pnl_jpy: float = 0.0
    api_errors: int = 0
    armed: bool = False
    stopped: bool = False
    stop_reason: str = ""
    feed_stale: bool = False
    rate_blocked_until: float = 0.0
    in_flight: bool = False  # always False on fresh shell / process start
    in_flight_since: float = 0.0  # monotonic wall ts; 0 ⇒ not in flight
    last_order_ts: float = 0.0
    last_frame_wall_ms: int = 0


class LiveRiskShell:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        # Never restore in_flight=True across restarts — always boot clean.
        self.state = LiveRiskState(
            day_key=datetime.now(JST).strftime("%Y-%m-%d"),
            in_flight=False,
            in_flight_since=0.0,
        )

    def roll_day(self) -> None:
        key = datetime.now(JST).strftime("%Y-%m-%d")
        with self.lock:
            if key != self.state.day_key:
                self.state.day_key = key
                self.state.day_pnl_jpy = 0.0
                if self.state.stop_reason.startswith("daily_loss"):
                    self.state.stopped = False
                    self.state.stop_reason = ""

    def note_pnl(self, pnl_jpy: float) -> None:
        self.roll_day()
        with self.lock:
            self.state.day_pnl_jpy += float(pnl_jpy)
            if self.state.day_pnl_jpy <= DAILY_LOSS_CAP_JPY:
                self.state.stopped = True
                self.state.armed = False
                self.state.stop_reason = f"daily_loss:{self.state.day_pnl_jpy:.2f}"

    def note_api_error(self, *, is_429: bool = False) -> Optional[str]:
        with self.lock:
            self.state.api_errors += 1
            if is_429:
                self.state.rate_blocked_until = time.time() + RATE_LIMIT_COOLDOWN_S
            if self.state.api_errors >= MAX_CONSEC_API_ERRORS:
                self.state.stopped = True
                self.state.armed = False
                self.state.stop_reason = f"api_errors:{self.state.api_errors}"
                return self.state.stop_reason
        return None

    def clear_api_errors_on_success(self) -> None:
        with self.lock:
            self.state.api_errors = 0

    def set_in_flight(self, v: bool, *, now: Optional[float] = None) -> None:
        t = float(now if now is not None else time.time())
        with self.lock:
            self.state.in_flight = bool(v)
            if v:
                self.state.in_flight_since = t
                self.state.last_order_ts = t
            else:
                self.state.in_flight_since = 0.0

    def refresh_in_flight(
        self, *, ledger_pending_count: int, now: Optional[float] = None
    ) -> None:
        """Clear sticky ``in_flight`` when ledger is idle, or after max age.

        - ``ledger_pending_count == 0`` ⇒ unconditionally clear (primary fix).
        - age >= ``IN_FLIGHT_MAX_AGE_S`` ⇒ clear even if still marked in-flight
          (safety cap so flatten can never deadlock permanently; ledger
          ``allow_dispatch`` still blocks true pending duplicates).
        """
        t = float(now if now is not None else time.time())
        with self.lock:
            if not self.state.in_flight:
                return
            empty = int(ledger_pending_count) <= 0
            since = float(self.state.in_flight_since or 0.0)
            age = (t - since) if since > 0.0 else float(IN_FLIGHT_MAX_AGE_S)
            if empty or age >= float(IN_FLIGHT_MAX_AGE_S):
                self.state.in_flight = False
                self.state.in_flight_since = 0.0

    def note_frame(self, wall_ms: int) -> None:
        with self.lock:
            self.state.last_frame_wall_ms = int(wall_ms)
            self.state.feed_stale = False

    def eval_feed_stale(self, *, now_ts: Optional[float] = None) -> bool:
        now = float(now_ts if now_ts is not None else time.time())
        with self.lock:
            tip = self.state.last_frame_wall_ms
            if tip <= 0:
                stale = True
            else:
                lag_ms = (now * 1000.0) - float(tip)
                stale = lag_ms >= float(FEED_STALE_MS)
            self.state.feed_stale = stale
            return stale

    def arm(self, ok: bool) -> None:
        with self.lock:
            if self.state.stopped:
                self.state.armed = False
            else:
                self.state.armed = bool(ok)

    def allow_new_order(
        self,
        *,
        projected_gross: float,
        ledger_empty: bool = False,
        now: Optional[float] = None,
    ) -> Tuple[bool, str]:
        self.roll_day()
        t = float(now if now is not None else time.time())
        with self.lock:
            if self.state.stopped:
                return False, self.state.stop_reason or "stopped"
            if not self.state.armed:
                return False, "disarmed"
            if self.state.feed_stale:
                return False, "FEED_STALE"
            if self.state.in_flight:
                # Safety expire when ledger idle + max age (belt-and-suspenders;
                # primary clear is refresh_in_flight after reconcile_venue).
                since = float(self.state.in_flight_since or 0.0)
                age = (t - since) if since > 0.0 else 0.0
                if ledger_empty and age >= float(IN_FLIGHT_MAX_AGE_S):
                    self.state.in_flight = False
                    self.state.in_flight_since = 0.0
                else:
                    return False, "in_flight"
            if t < self.state.rate_blocked_until:
                return False, "rate_limited"
            if (t - self.state.last_order_ts) < MIN_ORDER_INTERVAL_S:
                return False, "order_interval"
            if projected_gross > MAX_GROSS_BTC + 1e-12:
                return False, f"max_gross:{projected_gross}"
            return True, "ok"

    def clamp_target_net(self, target_net: float, actual_net: float) -> float:
        """Clamp desired net so |target| and |delta| respect unit/gross caps."""
        t = float(target_net)
        # unit size steps
        if abs(t) > 1e-12:
            sign = 1.0 if t > 0 else -1.0
            steps = max(1, int(round(abs(t) / UNIT_BTC)))
            t = sign * min(steps, int(MAX_GROSS_BTC / UNIT_BTC + 1e-12)) * UNIT_BTC
        if abs(t) > MAX_GROSS_BTC:
            t = MAX_GROSS_BTC if t > 0 else -MAX_GROSS_BTC
        # delta per order <= unit
        delta = t - float(actual_net)
        if abs(delta) > UNIT_BTC + 1e-12:
            t = float(actual_net) + (UNIT_BTC if delta > 0 else -UNIT_BTC)
        return t

    def snapshot(self) -> dict:
        with self.lock:
            return {
                "day_key": self.state.day_key,
                "day_pnl_jpy": self.state.day_pnl_jpy,
                "api_errors": self.state.api_errors,
                "armed": self.state.armed,
                "stopped": self.state.stopped,
                "stop_reason": self.state.stop_reason,
                "feed_stale": self.state.feed_stale,
                "in_flight": self.state.in_flight,
                "in_flight_since": self.state.in_flight_since,
                "rate_blocked_until": self.state.rate_blocked_until,
                "unit_btc": UNIT_BTC,
                "max_gross_btc": MAX_GROSS_BTC,
                "daily_loss_cap_jpy": DAILY_LOSS_CAP_JPY,
                "max_api_errors": MAX_CONSEC_API_ERRORS,
                "feed_stale_ms": FEED_STALE_MS,
            }
