"""InstrumentSpec: 市場固有の銘柄メタ（Margin とは分離）"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Optional


@dataclass
class InstrumentSpec:
    """
    取引対象の静的仕様。
    FX / 株 / 先物で共通。市場固有値は Pod が Adapter 経由で解決する。
    """

    asset_class: str  # BTC | FX | JP_STOCK | FUTURES | US_STOCK | INDEX
    symbol: str
    venue: str
    tick_size: float
    lot_size: float = 1.0
    contract_multiplier: float = 1.0
    currency: str = "JPY"
    session: str = ""  # e.g. TOKYO_SESSION / 24x7
    expiry: Optional[str] = None  # YYYY-MM-DD or contract code; spot=None
    quote_currency: Optional[str] = None
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "InstrumentSpec":
        return cls(**data)
