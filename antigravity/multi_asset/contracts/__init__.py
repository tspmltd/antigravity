"""
antigravity/multi_asset/contracts/: Agy Multi-Asset OS 共通契約（Control / Adapter / Ledger）
========================================================================================
方針: docs/agy_multi_asset_os_policy.md (POLICY-AGY-MA-20260925-001)

Strategy ∈ Pod / Risk ∈ Platform / Connectivity ∈ Adapter / Knowledge ∈ Agy

本パッケージは「契約のソース・オブ・トゥルース」。
実装の本体（bitFlyer/OANDA接続・永続化）は後続 P0/P1 で差し込む。
BTC 本番ラインを壊さず、外側に Interface を先に固定する。
"""

from .instrument import InstrumentSpec
from .margin import MarginModel, MarginSnapshot
from .risk_budget import RiskBudget, RiskBudgetAllocation
from .pod_io import TargetPosition, OrderIntent, ExecutionReport, RiskState
from .trade_ledger import TradeLedgerRecord, TradeLedger
from .venue_adapter import VenueAdapter

__all__ = [
    "InstrumentSpec",
    "MarginModel",
    "MarginSnapshot",
    "RiskBudget",
    "RiskBudgetAllocation",
    "TargetPosition",
    "OrderIntent",
    "ExecutionReport",
    "RiskState",
    "TradeLedgerRecord",
    "TradeLedger",
    "VenueAdapter",
]
