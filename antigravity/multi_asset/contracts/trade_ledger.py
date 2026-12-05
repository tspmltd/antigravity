"""TradeLedger: 全 Pod 共通の約定・PnL 教師データ契約（P0 最優先実装対象）"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Iterable, List, Optional


@dataclass
class TradeLedgerRecord:
    signal_id: str
    strategy_id: str
    asset_class: str
    symbol: str
    venue: str
    order_id: str
    fill_id: str
    target_qty: float
    actual_qty: float
    price: float
    fee: float = 0.0
    slippage: float = 0.0
    pnl: float = 0.0
    exit_reason: str = ""
    side: str = ""
    currency: str = "JPY"
    timestamp: float = 0.0
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "TradeLedgerRecord":
        fields = set(cls.__dataclass_fields__.keys())
        return cls(**{k: v for k, v in data.items() if k in fields})


class TradeLedger(ABC):
    """
    永続化バックエンド（Parquet / DuckDB / JSONL）は実装側で差し替え。
    Pod・Adapter は本 Interface のみに依存する。
    """

    @abstractmethod
    def append(self, record: TradeLedgerRecord) -> None:
        raise NotImplementedError

    @abstractmethod
    def query(
        self,
        *,
        asset_class: Optional[str] = None,
        symbol: Optional[str] = None,
        strategy_id: Optional[str] = None,
        since_ts: Optional[float] = None,
        limit: int = 1000,
    ) -> List[TradeLedgerRecord]:
        raise NotImplementedError

    def extend(self, records: Iterable[TradeLedgerRecord]) -> None:
        for r in records:
            self.append(r)
