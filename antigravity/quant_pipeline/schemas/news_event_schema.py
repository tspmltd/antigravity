"""
antigravity/quant_pipeline/schemas/news_event_schema.py
NEWS Event Data Contract & Parquet Schema
"""

from pydantic import BaseModel, Field
from typing import List, Optional, Dict, Any
import pyarrow as pa
import uuid

class NewsEventRecord(BaseModel):
    event_id: str = Field(default_factory=lambda: str(uuid.uuid4()), description="イベントの一意な識別子 (重複除外用)")
    timestamp_ms: int = Field(..., description="イベント検知エポックミリ秒 (UTC)")
    timestamp_iso: str = Field(..., description="ISO8601表記 (UTC)")
    ingested_at: str = Field(..., description="システム取り込み時刻 (ISO8601)")
    source: str = Field(..., description="TDNET | EDINET | MACRO_FEED")
    event_type: str = Field(..., description="EARNINGS | BUYBACK | HOLDING | TOB | MACRO_STAT | OTHER")
    symbols: List[str] = Field(default_factory=list, description="関連銘柄コード・シンボル")
    headline: str = Field(..., description="見出し・表題")
    macro_score: float = Field(0.0, description="マクロ全体への波及度 (0.0〜1.0)")
    impact_score: float = Field(0.0, description="対象銘柄・セクターへの固有インパクト (0.0〜1.0)")
    sentiment_score: float = Field(0.0, description="ポジティブ/ネガティブ (-1.0〜+1.0)")
    raw_metadata_json: str = Field("{}", description="開示詳細メタデータ (JSON文字列)")
    schema_version: str = Field("v1.0", description="スキーマバージョン (後方互換性用)")

# DuckDB / PyArrow 書き込み用厳格スキーマ
NEWS_EVENT_ARROW_SCHEMA = pa.schema([
    pa.field("event_id", pa.string()),
    pa.field("timestamp_ms", pa.int64()),
    pa.field("timestamp_iso", pa.string()),
    pa.field("ingested_at", pa.string()),
    pa.field("source", pa.string()),
    pa.field("event_type", pa.string()),
    pa.field("symbols", pa.list_(pa.string())),
    pa.field("headline", pa.string()),
    pa.field("macro_score", pa.float64()),
    pa.field("impact_score", pa.float64()),
    pa.field("sentiment_score", pa.float64()),
    pa.field("raw_metadata_json", pa.string()),
    pa.field("schema_version", pa.string()),
])
