import re

# -------------------------------------------------------------
# 1. Refactor PortfolioSupervisor
# -------------------------------------------------------------
ps_file = "antigravity/quant_pipeline/supervisors/portfolio_supervisor.py"
with open(ps_file, "r", encoding="utf-8") as f:
    ps_content = f.read()

# Update the SQL in PortfolioSupervisor to evaluate both executions AND decision vetoes.
# We will use UNION ALL to treat VETO rules as "strategies" with their CF PnL.

new_ps_sql = """
        query = f\"\"\"
        WITH decision_ledger AS (
            SELECT
                timestamp AS decision_ts,
                date,
                CASE 
                    WHEN trend_direction = 'UP' AND trend_strength >= 0.65 THEN 'BUY'
                    WHEN trend_direction = 'DOWN' AND trend_strength >= 0.65 THEN 'SELL'
                    ELSE 'HOLD'
                END AS decision_action,
                CASE 
                    WHEN action IN ('BUY', 'SELL') THEN 'EXECUTED'
                    WHEN fake_breakout_flag = true THEN 'VETOED_FAKEBO'
                    WHEN latency_risk_flag = true THEN 'VETOED_LATENCY'
                    ELSE 'NOT_EXECUTED'
                END AS execution_state
            FROM read_parquet('{self.parquet_base_dir}/fusion_log/*/*.parquet')
            WHERE timestamp >= NOW() - INTERVAL '{window_hours} hours'
        ),
        micro AS (
            SELECT timestamp AS micro_ts, mid_price 
            FROM read_parquet('{self.parquet_base_dir}/orderbook_micro/*/*.parquet')
            WHERE date >= CURRENT_DATE - INTERVAL 2 DAY
        ),
        veto_entry AS (
            SELECT 
                d.*,
                m.mid_price AS entry_price,
                d.decision_ts + 30000 AS target_ts_30s
            FROM decision_ledger d
            ASOF LEFT JOIN micro m ON m.micro_ts >= d.decision_ts
            WHERE d.decision_action IN ('BUY', 'SELL') 
              AND d.execution_state LIKE 'VETOED_%'
        ),
        veto_cf AS (
            SELECT 
                e.execution_state AS strategy_id,
                -- If we vetoed a BUY, and price went down, we saved money! (Positive CF PnL)
                CASE 
                    WHEN e.decision_action = 'BUY' THEN (e.entry_price - m.mid_price) / e.entry_price * 10000
                    WHEN e.decision_action = 'SELL' THEN (m.mid_price - e.entry_price) / e.entry_price * 10000
                END AS realized_pnl_bp
            FROM veto_entry e
            ASOF LEFT JOIN micro m ON m.micro_ts >= e.target_ts_30s
        ),
        execution_stats AS (
            SELECT 
                strategy_id,
                realized_pnl_bp
            FROM read_parquet('{exec_path}')
            WHERE entry_ts >= NOW() - INTERVAL '{window_hours} hours'
              AND realized_pnl_bp IS NOT NULL
        ),
        combined AS (
            SELECT strategy_id, realized_pnl_bp FROM execution_stats
            UNION ALL
            SELECT strategy_id, realized_pnl_bp FROM veto_cf WHERE realized_pnl_bp IS NOT NULL
        )
        SELECT 
            strategy_id,
            COUNT(*) AS total_trades,
            AVG(CASE WHEN realized_pnl_bp > 0 THEN 1.0 ELSE 0.0 END) AS win_rate,
            SUM(realized_pnl_bp) AS pnl_24h_bp,
            MIN(realized_pnl_bp) AS max_loss_single_bp
        FROM combined
        GROUP BY strategy_id
        \"\"\"
"""
# Replace the original query block
ps_content = re.sub(
    r'        query = f"""\n        SELECT \n            strategy_id,[\s\S]*?GROUP BY strategy_id\n        """',
    new_ps_sql.strip(),
    ps_content
)

with open(ps_file, "w", encoding="utf-8") as f:
    f.write(ps_content)

# -------------------------------------------------------------
# 2. Refactor StrategyImprovementAgent
# -------------------------------------------------------------
sia_file = "antigravity/quant_pipeline/agents/strategy_improvement_agent.py"
with open(sia_file, "r", encoding="utf-8") as f:
    sia_content = f.read()

# Update the CF query in StrategyImprovementAgent
new_sia_sql_decomp = """
            # If the strategy is a VETO rule, we use CF PnL directly.
            is_veto = strat_id.startswith("VETOED_")
            
            if is_veto:
                # Query fusion_log and micro to analyze the veto rule
                decomp_query = f\"\"\"
                WITH decision_ledger AS (
                    SELECT
                        timestamp AS decision_ts,
                        CASE 
                            WHEN trend_direction = 'UP' AND trend_strength >= 0.65 THEN 'BUY'
                            WHEN trend_direction = 'DOWN' AND trend_strength >= 0.65 THEN 'SELL'
                            ELSE 'HOLD'
                        END AS decision_action,
                        CASE 
                            WHEN fake_breakout_flag = true THEN 'VETOED_FAKEBO'
                            WHEN latency_risk_flag = true THEN 'VETOED_LATENCY'
                            ELSE 'NOT_EXECUTED'
                        END AS execution_state
                    FROM read_parquet('{self.parquet_base_dir}/fusion_log/*/*.parquet')
                    WHERE timestamp >= NOW() - INTERVAL '{window_hours} hours'
                ),
                micro AS (
                    SELECT timestamp AS micro_ts, mid_price 
                    FROM read_parquet('{self.parquet_base_dir}/orderbook_micro/*/*.parquet')
                    WHERE date >= CURRENT_DATE - INTERVAL 2 DAY
                ),
                veto_entry AS (
                    SELECT 
                        d.*,
                        m.mid_price AS entry_price,
                        d.decision_ts + 30000 AS target_ts_30s
                    FROM decision_ledger d
                    ASOF LEFT JOIN micro m ON m.micro_ts >= d.decision_ts
                    WHERE d.decision_action IN ('BUY', 'SELL') 
                      AND d.execution_state = '{strat_id}'
                ),
                veto_cf AS (
                    SELECT 
                        e.*,
                        CASE 
                            WHEN e.decision_action = 'BUY' THEN (e.entry_price - m.mid_price) / e.entry_price * 10000
                            WHEN e.decision_action = 'SELL' THEN (m.mid_price - e.entry_price) / e.entry_price * 10000
                        END AS saved_pnl_bp
                    FROM veto_entry e
                    ASOF LEFT JOIN micro m ON m.micro_ts >= e.target_ts_30s
                )
                SELECT 
                    COUNT(*) AS n,
                    AVG(saved_pnl_bp) AS actual_avg_pnl,
                    SUM(saved_pnl_bp) AS actual_total_pnl,
                    0.0 AS avg_gross,
                    0.0 AS avg_adverse,
                    AVG(saved_pnl_bp) AS avg_inv_loss,
                    0.0 AS avg_exit_friction
                FROM veto_cf
                WHERE saved_pnl_bp IS NOT NULL
                \"\"\"
                
                cf_query = f\"\"\"
                WITH decision_ledger AS (
                    SELECT
                        timestamp AS decision_ts,
                        CASE 
                            WHEN trend_direction = 'UP' AND trend_strength >= 0.65 THEN 'BUY'
                            WHEN trend_direction = 'DOWN' AND trend_strength >= 0.65 THEN 'SELL'
                            ELSE 'HOLD'
                        END AS decision_action,
                        CASE 
                            WHEN fake_breakout_flag = true THEN 'VETOED_FAKEBO'
                            WHEN latency_risk_flag = true THEN 'VETOED_LATENCY'
                            ELSE 'NOT_EXECUTED'
                        END AS execution_state
                    FROM read_parquet('{self.parquet_base_dir}/fusion_log/*/*.parquet')
                    WHERE timestamp >= NOW() - INTERVAL '{window_hours} hours'
                ),
                micro AS (
                    SELECT timestamp AS micro_ts, mid_price 
                    FROM read_parquet('{self.parquet_base_dir}/orderbook_micro/*/*.parquet')
                    WHERE date >= CURRENT_DATE - INTERVAL 2 DAY
                ),
                veto_entry AS (
                    SELECT 
                        d.*,
                        m.mid_price AS entry_price,
                        d.decision_ts + 10000 AS target_ts_10s,
                        d.decision_ts + 20000 AS target_ts_20s,
                        d.decision_ts + 30000 AS target_ts_30s
                    FROM decision_ledger d
                    ASOF LEFT JOIN micro m ON m.micro_ts >= d.decision_ts
                    WHERE d.decision_action IN ('BUY', 'SELL') 
                      AND d.execution_state = '{strat_id}'
                ),
                veto_cf AS (
                    SELECT 
                        e.*,
                        CASE WHEN e.decision_action = 'BUY' THEN (e.entry_price - m10.mid_price) / e.entry_price * 10000 ELSE (m10.mid_price - e.entry_price) / e.entry_price * 10000 END AS cf_10s,
                        CASE WHEN e.decision_action = 'BUY' THEN (e.entry_price - m20.mid_price) / e.entry_price * 10000 ELSE (m20.mid_price - e.entry_price) / e.entry_price * 10000 END AS cf_20s,
                        CASE WHEN e.decision_action = 'BUY' THEN (e.entry_price - m30.mid_price) / e.entry_price * 10000 ELSE (m30.mid_price - e.entry_price) / e.entry_price * 10000 END AS cf_30s
                    FROM veto_entry e
                    ASOF LEFT JOIN micro m10 ON m10.micro_ts >= e.target_ts_10s
                    ASOF LEFT JOIN micro m20 ON m20.micro_ts >= e.target_ts_20s
                    ASOF LEFT JOIN micro m30 ON m30.micro_ts >= e.target_ts_30s
                )
                SELECT 
                    COUNT(*) AS n,
                    AVG(cf_30s) AS actual_avg,
                    AVG(cf_10s) AS cf_10s_avg,
                    AVG(cf_20s) AS cf_20s_avg,
                    AVG(cf_30s) AS cf_30s_avg
                FROM veto_cf
                WHERE cf_30s IS NOT NULL
                \"\"\"
            else:
                decomp_query = f\"\"\"
                SELECT 
                    COUNT(*) AS n,
                    AVG(realized_pnl_bp) AS actual_avg_pnl,
                    SUM(realized_pnl_bp) AS actual_total_pnl,
                    AVG(COALESCE(gross_spread_bp, 1.5)) AS avg_gross,
                    AVG(COALESCE(ae_1s_bp, -1.0)) AS avg_adverse,
                    AVG(CASE WHEN hold_time_s >= 30 THEN realized_pnl_bp ELSE 0 END) AS avg_inv_loss,
                    AVG(CASE WHEN actual_exit_reason = 'HARD_STOP' THEN -5.0 ELSE 0 END) AS avg_exit_friction
                FROM '{exec_path}'
                WHERE strategy_id = '{strat_id}'
                  AND entry_ts >= NOW() - INTERVAL '{window_hours} hours'
                  AND realized_pnl_bp IS NOT NULL
                \"\"\"

                cf_query = f\"\"\"
                SELECT 
                    COUNT(*) AS n,
                    AVG(realized_pnl_bp) AS actual_avg,
                    AVG(COALESCE(cf_pnl_10s_bp, realized_pnl_bp)) AS cf_10s_avg,
                    AVG(COALESCE(cf_pnl_20s_bp, realized_pnl_bp)) AS cf_20s_avg,
                    AVG(COALESCE(cf_pnl_30s_bp, realized_pnl_bp)) AS cf_30s_avg
                FROM '{exec_path}'
                WHERE strategy_id = '{strat_id}'
                  AND entry_ts >= NOW() - INTERVAL '{window_hours} hours'
                  AND realized_pnl_bp IS NOT NULL
                \"\"\"
"""

# Replace in StrategyImprovementAgent
sia_content = re.sub(
    r'            decomp_query = f"""\n            SELECT [\s\S]*?            """',
    new_sia_sql_decomp.strip(),
    sia_content,
    count=1
)

with open(sia_file, "w", encoding="utf-8") as f:
    f.write(sia_content)

print("Files patched successfully.")
