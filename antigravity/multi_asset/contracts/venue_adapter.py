"""VenueAdapter: 取引所・ブローカー接続を Pod から隔離する抽象"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Callable, Dict, List, Optional

from .margin import MarginSnapshot
from .pod_io import ExecutionReport, OrderIntent


class VenueAdapter(ABC):
    """
    bitFlyer / OANDA / 証券・先物 API の共通口。
    Pod は本 Interface 以外の SDK を直接呼ばない。
    """

    venue: str = ""

    @abstractmethod
    def subscribe_market(
        self,
        symbols: List[str],
        on_tick: Callable[[Dict[str, Any]], None],
    ) -> None:
        raise NotImplementedError

    @abstractmethod
    def submit_order(self, intent: OrderIntent) -> ExecutionReport:
        raise NotImplementedError

    @abstractmethod
    def cancel_order(self, order_id: str, *, symbol: Optional[str] = None) -> ExecutionReport:
        raise NotImplementedError

    @abstractmethod
    def get_orders(self, *, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        raise NotImplementedError

    @abstractmethod
    def get_positions(self, *, symbol: Optional[str] = None) -> List[Dict[str, Any]]:
        raise NotImplementedError

    @abstractmethod
    def get_balance(self) -> Dict[str, Any]:
        raise NotImplementedError

    @abstractmethod
    def get_margin(self, *, symbol: Optional[str] = None) -> MarginSnapshot:
        raise NotImplementedError
