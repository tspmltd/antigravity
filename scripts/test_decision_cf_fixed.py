import duckdb

def main():
    conn = duckdb.connect()
    
    query = """
    WITH decision_ledger AS (
        SELECT 
            timestamp AS decision_ts,
            epoch_ms(timestamp) AT TIME ZONE 'Asia/Tokyo' AS jst_time,
            CASE 
                WHEN UPPER(trend_direction) = 'UP' THEN 'BUY'
                WHEN UPPER(trend_direction) = 'DOWN' THEN 'SELL'
                ELSE 'HOLD'
            END AS intended_action,
            CASE 
                WHEN fake_breakout_flag = true THEN 'VETOED_FAKEBO'
                WHEN latency_risk_flag = true THEN 'VETOED_LATENCY'
                WHEN UPPER(action) IN ('BUY', 'SELL') THEN 'EXECUTED'
                ELSE 'NOT_EXECUTED'
            END AS execution_state
        FROM read_parquet([
            'data/parquet/fusion_log/date=2026-10-04/*.parquet',
            'data/parquet/fusion_log/date=2026-10-05/*.parquet'
        ])
        WHERE epoch_ms(timestamp) AT TIME ZONE 'Asia/Tokyo' >= '2026-10-05 06:10:00'
          AND epoch_ms(timestamp) AT TIME ZONE 'Asia/Tokyo' <= '2026-10-05 07:00:00'
    ),
    micro AS (
        SELECT 
            timestamp AS micro_ts, 
            mid_price 
        FROM read_parquet([
            'data/parquet/orderbook_micro/date=2026-10-04/*.parquet',
            'data/parquet/orderbook_micro/date=2026-10-05/*.parquet'
        ])
    ),
    event_entry AS (
        SELECT 
            d.*,
            m.micro_ts AS actual_entry_ts,
            m.mid_price AS entry_price,
            d.decision_ts + 30000 AS target_ts_30s
        FROM decision_ledger d
        ASOF LEFT JOIN micro m ON m.micro_ts >= d.decision_ts
        WHERE d.intended_action IN ('BUY', 'SELL')
    ),
    event_cf AS (
        SELECT 
            e.jst_time,
            e.execution_state,
            e.intended_action,
            e.entry_price,
            m.micro_ts AS actual_exit_ts,
            m.mid_price AS exit_price_30s,
            (m.micro_ts - e.decision_ts) AS elapsed_ms,
            CASE 
                WHEN e.intended_action = 'BUY' THEN (m.mid_price - e.entry_price) / e.entry_price * 10000
                WHEN e.intended_action = 'SELL' THEN (e.entry_price - m.mid_price) / e.entry_price * 10000
            END AS cf_pnl_30s_bp
        FROM event_entry e
        ASOF LEFT JOIN micro m ON m.micro_ts >= e.target_ts_30s
    )
    SELECT 
        jst_time,
        execution_state,
        intended_action,
        entry_price,
        exit_price_30s,
        elapsed_ms,
        round(cf_pnl_30s_bp, 2) AS cf_pnl_bp
    FROM event_cf
    WHERE execution_state = 'VETOED_FAKEBO'
    ORDER BY jst_time DESC
    LIMIT 10;
    """
    
    print("=== ASOF JOIN Look-ahead Prevention Test (FIXED) ===")
    try:
        df = conn.execute(query).df()
        print(df.to_string())
    except Exception as e:
        print("Error:", e)

if __name__ == '__main__':
    main()
