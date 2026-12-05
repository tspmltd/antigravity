"""
antigravity/multi_asset/adapters/mt5_market_ingestion.py
================================================================================
MT5 → MarketDataIngestion（発注なし・Tickのみ）→ Parquet

段階ロック（ユーザー方針）:
  1. Tick / Bid / Ask 取得
  2. Parquet 記録
  3. （後続）Fusion 仮想シグナル照合
  4. （十分検証後）デモ発注

注文系メソッドは呼ばない。
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

from antigravity.multi_asset.adapters.mt5_adapter import MT5Adapter, MT5Tick
from antigravity.quant_pipeline.parquet_logger import ParquetBatchLogger

logger = logging.getLogger("antigravity.multi_asset.adapters.mt5_ingestion")
JST = timezone(timedelta(hours=9))

TABLE = "mt5_tick"


@dataclass
class MT5TickRecord:
    """Parquet 行スキーマ（DuckDB 解析用）"""

    timestamp: float
    timestamp_ms: int
    venue: str
    symbol: str
    bid: float
    ask: float
    mid: float
    spread: float
    spread_pips: float
    volume: float = 0.0
    paper: bool = True
    session: str = ""
    recv_ts: float = field(default_factory=time.time)
    source: str = "mt5_adapter"


class MT5MarketDataIngestion:
    """
    MT5Adapter.subscribe_market → ParquetBatchLogger(mt5_tick)

    Fusion / Risk / 発注には接続しない（観測専用）。
    """

    def __init__(
        self,
        adapter: Optional[MT5Adapter] = None,
        parquet: Optional[ParquetBatchLogger] = None,
        symbols: Optional[List[str]] = None,
        *,
        enable_real: Optional[bool] = None,
    ):
        self.symbols = symbols or [
            s.strip()
            for s in os.getenv("MT5_RECORD_SYMBOLS", "USDJPY,EURJPY,EURUSD").split(",")
            if s.strip()
        ]
        self.adapter = adapter or MT5Adapter(enable_real=enable_real)
        base = os.getenv(
            "MT5_PARQUET_DIR",
            os.path.join(
                os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
                "data",
                "parquet",
            ),
        )
        # __file__ = .../adapters/mt5_market_ingestion.py → 4x dirname = antigravity package root's parent? 
        # adapters -> multi_asset -> antigravity -> repo root. Yes 4 levels.
        self.parquet = parquet or ParquetBatchLogger(
            base_dir=base,
            flush_interval_sec=float(os.getenv("MT5_PARQUET_FLUSH_SEC", "10.0")),
            batch_size=int(os.getenv("MT5_PARQUET_BATCH", "100")),
        )
        self._tick_count = 0
        self._last_by_symbol: Dict[str, MT5TickRecord] = {}
        self._running = False

    def _on_tick(self, payload: Dict[str, Any]) -> None:
        ts = float(payload.get("timestamp") or time.time())
        rec = MT5TickRecord(
            timestamp=ts,
            timestamp_ms=int(ts * 1000),
            venue=str(payload.get("venue") or "mt5"),
            symbol=str(payload.get("symbol") or ""),
            bid=float(payload.get("bid") or 0.0),
            ask=float(payload.get("ask") or 0.0),
            mid=float(payload.get("mid") or 0.0),
            spread=float(payload.get("spread") or 0.0),
            spread_pips=float(payload.get("spread_pips") or 0.0),
            volume=float(payload.get("volume") or 0.0),
            paper=bool(payload.get("paper", True)),
            session=str(payload.get("session") or ""),
            recv_ts=time.time(),
        )
        self.parquet.log(TABLE, asdict(rec))
        self._last_by_symbol[rec.symbol] = rec
        self._tick_count += 1
        if self._tick_count <= 3 or self._tick_count % 50 == 0:
            logger.info(
                f"[MT5Ingest] tick#{self._tick_count} {rec.symbol} "
                f"bid={rec.bid:.5f} ask={rec.ask:.5f} mid={rec.mid:.5f} "
                f"spr={rec.spread_pips:.2f}p paper={rec.paper}"
            )

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        mode = "PAPER" if self.adapter.is_paper() else "LIVE_FEED"
        logger.info(
            f"[MT5Ingest] start mode={mode} symbols={self.symbols} "
            f"(orders DISABLED · parquet table={TABLE})"
        )
        self.adapter.subscribe_market(self.symbols, self._on_tick)

    def stop(self) -> None:
        self._running = False
        self.adapter.stop_market()
        self.parquet.stop()
        logger.info(f"[MT5Ingest] stopped ticks={self._tick_count}")

    def snapshot(self) -> Dict[str, Any]:
        return {
            "mode": "paper" if self.adapter.is_paper() else "live_feed",
            "symbols": self.symbols,
            "tick_count": self._tick_count,
            "last": {k: asdict(v) for k, v in self._last_by_symbol.items()},
            "orders_enabled": False,
        }
