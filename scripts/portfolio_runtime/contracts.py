# -*- coding: utf-8 -*-
"""Immutable decision / residual / gate contracts for portfolio_runtime."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Tuple

# Promotion gate thresholds (locked)
DECISION_PARITY_MIN = 0.95
EVENT_COUNT_RATIO_LO = 0.90
EVENT_COUNT_RATIO_HI = 1.10
RESIDUAL_RESOLVED_60S_MIN = 0.90
MAX_LINGERING_RESIDUAL_BTC = 0.001
CYCLE_MS_P95_MAX = 500.0
CYCLE_MS_HARD_MAX = 2000.0
MIN_UPTIME_H = 12.0
MIN_VIRTUAL_ROUNDS = 30
MIN_TF_ROUNDS = 10
MIN_MM_ROUNDS = 20


@dataclass(frozen=True)
class OrderIntentMeta:
    strategy_id: str
    sleeve: str  # TF_M2 | MM_D
    side: str  # BUY | SELL | FLAT
    size_btc: float
    limit_price: Optional[int]
    order_style: str  # MAKER_POST | MAKER_REPEG | TAKER_CROSS | CANCEL | HOLD
    repeg_flag: bool
    urgency: float
    reason: str
    signal_ts: float
    feature_tag: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class TargetPositionIntent:
    ts_jst: str
    tip_wall_ms: int
    target_net_btc: float
    target_gross_btc: float
    per_strategy: Dict[str, float]
    intents: Tuple[OrderIntentMeta, ...]
    router_actions: Tuple[str, ...]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ts_jst": self.ts_jst,
            "tip_wall_ms": self.tip_wall_ms,
            "target_net_btc": self.target_net_btc,
            "target_gross_btc": self.target_gross_btc,
            "per_strategy": dict(self.per_strategy),
            "intents": [i.to_dict() for i in self.intents],
            "router_actions": list(self.router_actions),
        }


@dataclass
class ExecutionResidualState:
    ts_jst: str = ""
    target_net_btc: float = 0.0
    actual_net_btc: float = 0.0
    residual_btc: float = 0.0
    open_orders_n: int = 0
    last_reconcile_ts: float = 0.0
    lingering_since_ts: Optional[float] = None
    resolve_events: List[Dict[str, Any]] = field(default_factory=list)
    resolved_within_60s_n: int = 0
    residual_episodes_n: int = 0

    def recompute(self) -> None:
        self.residual_btc = float(self.target_net_btc) - float(self.actual_net_btc)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ts_jst": self.ts_jst,
            "target_net_btc": self.target_net_btc,
            "actual_net_btc": self.actual_net_btc,
            "residual_btc": self.residual_btc,
            "open_orders_n": self.open_orders_n,
            "last_reconcile_ts": self.last_reconcile_ts,
            "lingering_since_ts": self.lingering_since_ts,
            "resolve_events": list(self.resolve_events[-50:]),
            "resolved_within_60s_n": self.resolved_within_60s_n,
            "residual_episodes_n": self.residual_episodes_n,
        }


@dataclass
class ShadowGateReport:
    window_start_jst: str = ""
    window_end_jst: str = ""
    uptime_h: float = 0.0
    WIRE: str = "NO"
    LIVE: str = "OFF"
    AUTO_APPLY_LIVE: bool = False
    decision_parity_rate: float = 0.0
    event_count_ratio: float = 1.0
    residual_resolved_60s_rate: float = 0.0
    max_lingering_residual_btc: float = 0.0
    cycle_ms_p50: float = 0.0
    cycle_ms_p95: float = 0.0
    cycle_ms_max: float = 0.0
    feed_stale_triggers: int = 0
    exceptions: int = 0
    virtual_rounds_tf: int = 0
    virtual_rounds_mm: int = 0
    gates: Dict[str, bool] = field(default_factory=dict)
    promote_ready: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def evaluate_shadow_gates(report: ShadowGateReport) -> ShadowGateReport:
    """Fill gates dict and promote_ready from locked thresholds."""
    parity_ok = (
        float(report.decision_parity_rate) >= DECISION_PARITY_MIN
        and EVENT_COUNT_RATIO_LO <= float(report.event_count_ratio) <= EVENT_COUNT_RATIO_HI
    )
    residual_ok = (
        float(report.residual_resolved_60s_rate) >= RESIDUAL_RESOLVED_60S_MIN
        and float(report.max_lingering_residual_btc) <= MAX_LINGERING_RESIDUAL_BTC + 1e-12
    )
    loop_ok = (
        float(report.cycle_ms_p95) <= CYCLE_MS_P95_MAX
        and float(report.cycle_ms_max) <= CYCLE_MS_HARD_MAX
        and int(report.feed_stale_triggers) == 0
        and int(report.exceptions) == 0
    )
    sample_ok = (
        float(report.uptime_h) >= MIN_UPTIME_H
        and (int(report.virtual_rounds_tf) + int(report.virtual_rounds_mm)) >= MIN_VIRTUAL_ROUNDS
        and int(report.virtual_rounds_tf) >= MIN_TF_ROUNDS
        and int(report.virtual_rounds_mm) >= MIN_MM_ROUNDS
    )
    gates = {
        "decision_parity": parity_ok,
        "residual_resolution": residual_ok,
        "loop_health": loop_ok,
        "sample_window": sample_ok,
    }
    report.gates = gates
    report.promote_ready = all(gates.values())
    return report
