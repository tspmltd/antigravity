import duckdb
import glob
conn = duckdb.connect()
query = """
    SELECT timestamp, epoch_ms(timestamp) AT TIME ZONE 'Asia/Tokyo' as ts
    FROM read_parquet('data/parquet/fusion_log/*/*.parquet')
    ORDER BY timestamp DESC LIMIT 5
"""
try:
    print(conn.execute(query).df())
except Exception as e:
    print("Error:", e)
