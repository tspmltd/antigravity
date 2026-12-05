"""MarginModel: 証拠金・レバ（InstrumentSpec から分離）"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Optional

from .instrument import InstrumentSpec


@dataclass
class MarginSnapshot:
    initial_margin: float
    maintenance_margin: float
    leverage: float
    available_margin: float
    used_margin: float = 0.0
    currency: str = "JPY"
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class MarginModel(ABC):
    """
    証拠金計算の抽象。
    Pod はこれを直接いじらず、VenueAdapter.get_margin() 経由で Snapshot を読む。
    """

    @abstractmethod
    def compute(
        self,
        spec: InstrumentSpec,
        position_qty: float,
        mark_price: float,
        balance: float,
        *,
        extras: Optional[Dict[str, Any]] = None,
    ) -> MarginSnapshot:
        raise NotImplementedError
