"""
antigravity/quant_pipeline/ingestion/news_lake_writer.py
NEWS Event Parquet Lake Writer
"""

import os
import json
import logging
from datetime import datetime, timezone
import pyarrow as pa
import pyarrow.parquet as pq
from antigravity.quant_pipeline.schemas.news_event_schema import NewsEventRecord, NEWS_EVENT_ARROW_SCHEMA

logger = logging.getLogger(__name__)

class NewsLakeWriter:
    def __init__(self, base_dir: str = "data/parquet/news_events"):
        self.base_dir = base_dir

    def append_event(self, record: NewsEventRecord) -> str:
        """
        イベントを受信し、日付パーティション配下のParquetファイルへ非同期追記する。
        """
        now_utc = datetime.fromtimestamp(record.timestamp_ms / 1000.0, tz=timezone.utc)
        date_str = now_utc.strftime("%Y-%m-%d")
        partition_dir = os.path.join(self.base_dir, f"date={date_str}")
        os.makedirs(partition_dir, exist_ok=True)

        file_path = os.path.join(partition_dir, f"events_{now_utc.strftime('%H')}.parquet")

        table_data = {
            "event_id": [record.event_id],
            "timestamp_ms": [record.timestamp_ms],
            "timestamp_iso": [record.timestamp_iso],
            "ingested_at": [record.ingested_at],
            "source": [record.source],
            "event_type": [record.event_type],
            "symbols": [record.symbols],
            "headline": [record.headline],
            "macro_score": [record.macro_score],
            "impact_score": [record.impact_score],
            "sentiment_score": [record.sentiment_score],
            "raw_metadata_json": [record.raw_metadata_json],
            "schema_version": [record.schema_version],
        }

        new_table = pa.Table.from_pydict(table_data, schema=NEWS_EVENT_ARROW_SCHEMA)

        try:
            if os.path.exists(file_path):
                existing_table = pq.read_table(file_path, schema=NEWS_EVENT_ARROW_SCHEMA)
                combined_table = pa.concat_tables([existing_table, new_table])
                pq.write_table(combined_table, file_path, compression="SNAPPY")
            else:
                pq.write_table(new_table, file_path, compression="SNAPPY")
            return file_path
        except Exception as e:
            logger.error(f"Failed to append news event to Parquet: {e}")
            # フェイルセーフとしてJSONLへ退避
            fallback_path = os.path.join(partition_dir, "events_fallback.jsonl")
            with open(fallback_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(record.model_dump(), ensure_ascii=False) + "\n")
            return fallback_path
