"""RiskBudget: Control Plane が Pod に渡す資本・リスク枠（Pod は自己決定しない）"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Optional


@dataclass
class RiskBudgetAllocation:
    asset_class: str
    weight: float  # 0.0〜1.0（合計は司令塔側で <= 1.0 を保証）
    allocated_risk_jpy: float
    max_position_notional_jpy: float = 0.0
    is_halted: bool = False


@dataclass
class RiskBudget:
    """
    RegimeOrchestrator → 各 Pod への配分。
    数値例: BTC 35% / FX 25% / JP 20% / FUTURES 0% / RESERVE 20%
    """

    regime: str  # RISK_ON | NEUTRAL | RISK_OFF | SHOCK | ...
    total_capital_jpy: float
    allocations: Dict[str, RiskBudgetAllocation] = field(default_factory=dict)
    reserve_weight: float = 0.0
    reason: str = ""
    timestamp: float = 0.0
    extra: Dict[str, Any] = field(default_factory=dict)

    def for_asset(self, asset_class: str) -> Optional[RiskBudgetAllocation]:
        return self.allocations.get(asset_class)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "regime": self.regime,
            "total_capital_jpy": self.total_capital_jpy,
            "reserve_weight": self.reserve_weight,
            "reason": self.reason,
            "timestamp": self.timestamp,
            "extra": self.extra,
            "allocations": {k: asdict(v) for k, v in self.allocations.items()},
        }
