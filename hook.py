        # 4. Research Lake への構造化書き込み (新規配線: Data Producer化)
        try:
            event_record = NewsEventRecord(
                timestamp_ms=int(datetime.now(timezone.utc).timestamp() * 1000),
                timestamp_iso=datetime.now(timezone.utc).isoformat(),
                ingested_at=datetime.now(timezone.utc).isoformat(),
                source="EDINET",
                event_type="LARGE_DISCLOSURE" if ("TOB" in condensed or "買収" in condensed or "公開買付" in raw) else "OTHER",
                symbols=[],
                headline=raw,
                macro_score=0.0,
                impact_score=float(oas / 100.0) if oas else 0.0,
                sentiment_score=0.0,
                raw_metadata_json=json.dumps(item, ensure_ascii=False)
            )
            lake_writer.append_event(event_record)
        except Exception as ex:
            logger.error(f"[EdinetSentinel] Research Lake 保存エラー: {ex}")

