"""
antigravity/multi_asset/adapters/: VenueAdapter 具象実装パッケージ
================================================================
方針: docs/agy_multi_asset_os_policy.md
Connectivity ∈ Adapter · Strategy ∈ Pod · Risk ∈ Platform
"""

from .mt5_adapter import MT5Adapter, MT5Tick, MT5Risk
from .mt5_market_ingestion import MT5MarketDataIngestion, MT5TickRecord

__all__ = [
    "MT5Adapter",
    "MT5Tick",
    "MT5Risk",
    "MT5MarketDataIngestion",
    "MT5TickRecord",
]

