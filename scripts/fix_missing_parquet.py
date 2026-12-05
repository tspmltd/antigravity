import os
import re

ps_file = "antigravity/quant_pipeline/supervisors/portfolio_supervisor.py"
with open(ps_file, "r", encoding="utf-8") as f:
    ps_content = f.read()

fix_ps = """
        import glob
        exec_files = glob.glob(exec_path)
        
        if exec_files:
            exec_sql = f\"\"\"
            execution_stats AS (
                SELECT 
                    strategy_id,
                    realized_pnl_bp
                FROM read_parquet('{exec_path}')
                WHERE entry_ts >= NOW() - INTERVAL '{window_hours} hours'
                  AND realized_pnl_bp IS NOT NULL
            ),\"\"\"
            union_sql = "SELECT strategy_id, realized_pnl_bp FROM execution_stats UNION ALL SELECT strategy_id, realized_pnl_bp FROM veto_cf WHERE realized_pnl_bp IS NOT NULL"
        else:
            exec_sql = ""
            union_sql = "SELECT strategy_id, realized_pnl_bp FROM veto_cf WHERE realized_pnl_bp IS NOT NULL"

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
                CASE 
                    WHEN e.decision_action = 'BUY' THEN (e.entry_price - m.mid_price) / e.entry_price * 10000
                    WHEN e.decision_action = 'SELL' THEN (m.mid_price - e.entry_price) / e.entry_price * 10000
                END AS realized_pnl_bp
            FROM veto_entry e
            ASOF LEFT JOIN micro m ON m.micro_ts >= e.target_ts_30s
        ),
        {exec_sql}
        combined AS (
            {union_sql}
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
ps_content = re.sub(
    r'        query = f"""\n        WITH decision_ledger[\s\S]*?GROUP BY strategy_id\n        """',
    fix_ps.strip(),
    ps_content
)
with open(ps_file, "w", encoding="utf-8") as f:
    f.write(ps_content)


sia_file = "antigravity/quant_pipeline/agents/strategy_improvement_agent.py"
with open(sia_file, "r", encoding="utf-8") as f:
    sia_content = f.read()
    
# In StrategyImprovementAgent, if not is_veto, we check glob before querying
fix_sia = """
            else:
                import glob
                if not glob.glob(exec_path):
                    logger.warning(f"No execution_log files found for {strat_id}")
                    continue
                decomp_query = f\"\"\"
"""
sia_content = sia_content.replace('            else:\n                decomp_query = f"""', fix_sia.strip('\n'))

with open(sia_file, "w", encoding="utf-8") as f:
    f.write(sia_content)
