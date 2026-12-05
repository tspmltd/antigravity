import duckdb

def main():
    conn = duckdb.connect()
    
    # 1. 06:20 ~ 06:55 の間の FakeBO のVetoイベントを取得するか、
    # 直近のデータを調べる
    query = """
    SELECT 
        timestamp,
        decision_action,
        candidate_action,
        veto_effective
    FROM read_parquet('data/parquet/fusion_log/*/*.parquet')
    WHERE timestamp >= '2026-10-05 06:15:00'
      AND timestamp <= '2026-10-05 07:00:00'
      AND veto_effective = true
    """
    
    try:
        df = conn.execute(query).fetchdf()
        print(df)
    except Exception as e:
        print("Error reading fusion_log:", e)

if __name__ == '__main__':
    main()
