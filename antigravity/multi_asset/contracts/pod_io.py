"""Pod I/O 契約: TargetPosition / OrderIntent / ExecutionReport / RiskState"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Optional


@dataclass
class TargetPosition:
    asset_class: str
    symbol: str
    target_qty: float
    side: str = "FLAT"  # LONG | SHORT | FLAT
    urgency: str = "NORMAL"  # NORMAL | HIGH | REDUCE
    reason: str = ""
    signal_id: str = ""
    strategy_id: str = ""
    timestamp: float = 0.0


@dataclass
class OrderIntent:
    asset_class: str
    symbol: str
    venue: str
    side: str  # BUY | SELL
    qty: float
    order_type: str = "LIMIT"  # LIMIT | MARKET | PEG
    limit_price: Optional[float] = None
    time_in_force: str = "GTC"
    signal_id: str = ""
    strategy_id: str = ""
    client_order_id: str = ""
    reduce_only: bool = False
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ExecutionReport:
    asset_class: str
    symbol: str
    venue: str
    order_id: str
    fill_id: str = ""
    status: str = "NEW"  # NEW | PARTIAL | FILLED | CANCELED | REJECTED
    side: str = ""
    target_qty: float = 0.0
    actual_qty: float = 0.0
    price: float = 0.0
    fee: float = 0.0
    slippage: float = 0.0
    signal_id: str = ""
    strategy_id: str = ""
    timestamp: float = 0.0
    raw: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class RiskState:
    asset_class: str
    symbol: str = ""
    position_qty: float = 0.0
    unrealized_pnl: float = 0.0
    realized_pnl: float = 0.0
    used_margin: float = 0.0
    available_margin: float = 0.0
    daily_pnl: float = 0.0
    is_halted: bool = False
    breach_codes: list = field(default_factory=list)
    timestamp: float = 0.0
    extra: Dict[str, Any] = field(default_factory=dict)
