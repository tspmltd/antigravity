# -*- coding: utf-8 -*-
"""Execution residual tracker — never feeds friction back into brains."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from scripts.portfolio_runtime import ORDER_SIZE_BTC
from scripts.portfolio_runtime.contracts import (
    ExecutionResidualState,
    TargetPositionIntent,
)

JST = timezone(timedelta(hours=9))
EPS = 1e-9


class ResidualTracker:
    """Maintain target vs actual and simulated BBO/tape fill progression."""

    def __init__(self, fill_frac_per_cycle: float = 0.5) -> None:
        self.state = ExecutionResidualState()
        self.fillim_frac = float(fill_frac_per_cycle)
        self.max_abs_residual_seen = 0.0
        self._episode_open = False

    def set_target(self, intent: TargetPositionIntent, *, now_ts: Optional[float] = None) -> None:
        now = float(now_ts if now_ts is not None else datetime.now(JST).timestamp())
        self.state.ts_jst = intent.ts_jst
        self.state.target_net_btc = float(intent.target_net_btc)
        self.state.recompute()
        self.state.last_reconcile_ts = now
        self._touch_linger(now)

    def set_actual(self, actual_net_btc: float, *, now_ts: Optional[float] = None) -> None:
        now = float(now_ts if now_ts is not None else datetime.now(JST).timestamp())
        self.state.actual_net_btc = float(actual_net_btc)
        self.state.recompute()
        self.state.last_reconcile_ts = now
        self._touch_linger(now)

    def _touch_linger(self, now: float) -> None:
        abs_r = abs(self.state.residual_btc)
        self.max_abs_residual_seen = max(self.max_abs_residual_seen, abs_r)
        if abs_r <= EPS:
            if self._episode_open and self.state.lingering_since_ts is not None:
                dt = now - float(self.state.lingering_since_ts)
                self.state.residual_episodes_n += 1
                if dt <= 60.0:
                    self.state.resolved_within_60s_n += 1
                self.state.resolve_events.append(
                    {
                        "ts": now,
                        "resolved_s": dt,
                        "within_60s": dt <= 60.0,
                    }
                )
            self.state.lingering_since_ts = None
            self._episode_open = False
            return
        if not self._episode_open:
            self.state.lingering_since_ts = now
            self._episode_open = True
            self.state.residual_episodes_n += 0  # episode counted on resolve
        elif self.state.lingering_since_ts is None:
            self.state.lingering_since_ts = now

    def simulate_progress(
        self,
        *,
        bb: float,
        ba: float,
        mid: float,
        print_buy_qty: float = 0.0,
        print_sell_qty: float = 0.0,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Move actual toward target using tip BBO/tape (Shadow fill model)."""
        now = float(now_ts if now_ts is not None else datetime.now(JST).timestamp())
        self.state.recompute()
        before = self.state.residual_btc
        if abs(before) <= EPS:
            return {"moved": 0.0, "residual": 0.0}

        # Direction to close residual: if target > actual, need to buy actual up.
        need = before  # target - actual
        step = abs(need) * self.fillim_frac
        step = min(step, ORDER_SIZE_BTC)

        # Tape/BBO gating: require some opposing print or valid book
        if need > 0 and print_sell_qty <= 0 and not (bb > 0 and ba > bb):
            step *= 0.25
        if need < 0 and print_buy_qty <= 0 and not (bb > 0 and ba > bb):
            step *= 0.25

        delta = step if need > 0 else -step
        # Clamp so we don't overshoot target
        if abs(delta) > abs(need):
            delta = need
        self.state.actual_net_btc = float(self.state.actual_net_btc) + float(delta)
        self.state.open_orders_n = 1 if abs(self.state.target_net_btc - self.state.actual_net_btc) > EPS else 0
        self.state.recompute()
        self.state.last_reconcile_ts = now
        self._touch_linger(now)
        return {
            "moved": float(delta),
            "residual": float(self.state.residual_btc),
            "mid": float(mid),
            "bb": float(bb),
            "ba": float(ba),
        }

    @property
    def resolved_60s_rate(self) -> float:
        n = int(self.state.residual_episodes_n)
        # episodes counted on resolve; use resolve_events length as denominator
        den = len(self.state.resolve_events)
        if den <= 0:
            return 1.0 if abs(self.state.residual_btc) <= EPS else 0.0
        ok = sum(1 for e in self.state.resolve_events if e.get("within_60s"))
        return float(ok) / float(den)
