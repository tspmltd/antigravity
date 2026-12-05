import duckdb

def main():
    conn = duckdb.connect()
    
    # query to get Decision Ledger from fusion_log
    # We infer intended_action from trend_direction.
    # execution_state is EXECUTED if action in ('BUY','SELL'), VETOED if fake_breakout_flag is true, etc.
    query = """
    WITH decision_ledger AS (
        SELECT 
            timestamp as decision_ts,
            date,
            trend_direction,
            CASE WHEN trend_direction = 'UP' THEN 'BUY'
                 WHEN trend_direction = 'DOWN' THEN 'SELL'
                 ELSE 'NONE' END as intended_action,
            action as final_action,
            fake_breakout_flag,
            latency_risk_flag,
            regime_tag,
            pressure_score,
            CASE WHEN action IN ('BUY', 'SELL') THEN 'EXECUTED'
                 WHEN fake_breakout_flag = true THEN 'VETOED_FAKEBO'
                 WHEN latency_risk_flag = true THEN 'VETOED_LATENCY'
                 ELSE 'NOT_EXECUTED' END as execution_state
        FROM parquet_scan('data/parquet/fusion_log/*/*.parquet')
        -- LIMIT for testing speed
        WHERE date = current_date
    ),
    micro AS (
        SELECT 
            timestamp as micro_ts,
            mid_price
        FROM parquet_scan('data/parquet/orderbook_micro/*/*.parquet')
        WHERE date = current_date
    ),
    event_entry AS (
        SELECT 
            d.*,
            m.mid_price as entry_price,
            d.decision_ts + 30000 as target_ts_30s
        FROM decision_ledger d
        ASOF LEFT JOIN micro m
        ON m.micro_ts >= d.decision_ts
        WHERE d.intended_action IN ('BUY', 'SELL')
    ),
    event_cf AS (
        SELECT 
            e.*,
            m.mid_price as exit_price_30s,
            CASE 
                WHEN e.intended_action = 'BUY' THEN (m.mid_price - e.entry_price) / e.entry_price * 10000
                WHEN e.intended_action = 'SELL' THEN (e.entry_price - m.mid_price) / e.entry_price * 10000
                ELSE 0
            END as cf_pnl_30s_bp
        FROM event_entry e
        ASOF LEFT JOIN micro m
        ON m.micro_ts >= e.target_ts_30s
    )
    SELECT 
        execution_state,
        COUNT(*) as total_decisions,
        AVG(cf_pnl_30s_bp) as avg_cf_30s_bp
    FROM event_cf
    GROUP BY execution_state
    ORDER BY total_decisions DESC;
    """
    
    try:
        df = conn.execute(query).fetchdf()
        print(df)
    except Exception as e:
        print("Error:", e)

if __name__ == '__main__':
    main()
