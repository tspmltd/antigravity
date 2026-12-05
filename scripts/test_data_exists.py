import duckdb

def main():
    conn = duckdb.connect()
    
    query = """
    SELECT 
        epoch_ms(timestamp) AT TIME ZONE 'Asia/Tokyo' AS jst_time,
        action,
        trend_direction,
        fake_breakout_flag
    FROM read_parquet([
        'data/parquet/fusion_log/date=2026-10-04/*.parquet',
        'data/parquet/fusion_log/date=2026-10-05/*.parquet'
    ])
    WHERE fake_breakout_flag = true
      AND epoch_ms(timestamp) AT TIME ZONE 'Asia/Tokyo' >= '2026-10-05 06:10:00'
      AND epoch_ms(timestamp) AT TIME ZONE 'Asia/Tokyo' <= '2026-10-05 07:00:00'
    ORDER BY timestamp DESC
    LIMIT 10
    """
    print("=== Checking recent FakeBO events in fusion_log ===")
    try:
        df = conn.execute(query).df()
        print(df.to_string())
    except Exception as e:
        print("Error:", e)

if __name__ == '__main__':
    main()
