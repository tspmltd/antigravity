-- ============================================================
-- UMM HOLD LADDER REAL-DATA AUDIT (DuckDB)
-- ============================================================
-- Official ladder (umm_ctrl_observe.py):
--   L0=[0,15)  L1=[15,30)  L2=[30,60)  L3=[60,120)  L4=[120,+inf)
--
-- DATA SOURCES (verified on disk 2026-09-29):
--   A) PRIMARY research fills (exists):
--        data/parquet/mm_fill_log/date=*/**/*.parquet
--      Writer: QuoteEngine → parquet_logger "mm_fill_log" (WIRE=NO research lane)
--      NOT the same path as Champion UMM dryrun state.
--
--   B) Champion UMM dryrun (no execution_log parquet):
--        data/parquet/execution_log/**  → DOES NOT EXIST
--        Use: data/dryrun_umm_tf2bp_state.json  (hold_sec, pnl_bp; NO exit_reason)
--        Or:  logs/dryrun_umm_tf2bp_24h.log via parse_log_trades()
--
--   C) DO NOT use AE holding_time_sec for this ladder
--        (umm_pnl_x_hold.py: AE auto-complete @35s → INVALID hold)
--
-- GOVERNANCE: OBSERVE only · WIRE=NO · ENFORCE=0 · LIVE=OFF · no Actual rewrite
-- ============================================================

-- ------------------------------------------------------------
-- Q1. Official Hold Ladder — mm_fill_log (research lane)
-- Window example: overnight 2026-09-28 22:00 → 2026-09-29 07:00 JST
-- ------------------------------------------------------------
WITH trades AS (
  SELECT
    COALESCE(entry_ts, ts - COALESCE(hold_sec, 0)) AS entry_ts,
    ts AS exit_ts,
    hold_sec,
    realized_pnl_bp,
    reason AS exit_reason,
    side,
    entry_price,
    price AS exit_price
  FROM read_parquet(
    'data/parquet/mm_fill_log/date=2026-09-2*/**/*.parquet',
    hive_partitioning = true,
    union_by_name = true
  )
  WHERE event = 'close'
    AND realized_pnl_bp IS NOT NULL
    AND hold_sec IS NOT NULL
    AND hold_sec >= 0
    AND ts >= epoch(TIMESTAMPTZ '2026-09-28 22:00:00+09:00')
    AND ts <  epoch(TIMESTAMPTZ '2026-09-29 07:00:00+09:00')
),
bucketed AS (
  SELECT
    *,
    CASE
      WHEN hold_sec < 15 THEN 'L0'
      WHEN hold_sec < 30 THEN 'L1'
      WHEN hold_sec < 60 THEN 'L2'
      WHEN hold_sec < 120 THEN 'L3'
      ELSE 'L4'
    END AS ladder,
    CASE
      WHEN hold_sec < 15 THEN 0
      WHEN hold_sec < 30 THEN 1
      WHEN hold_sec < 60 THEN 2
      WHEN hold_sec < 120 THEN 3
      ELSE 4
    END AS ladder_order,
    CASE WHEN realized_pnl_bp > 0 THEN 1 ELSE 0 END AS win,
    -- Teacher: exit_reason prefix HARD_STOP (never invent from pnl alone when reason exists)
    CASE WHEN upper(exit_reason) LIKE 'HARD_STOP%' THEN 1 ELSE 0 END AS hard_stop
  FROM trades
)
SELECT
  ladder,
  COUNT(*) AS n,
  ROUND(COUNT(*) * 100.0 / SUM(COUNT(*)) OVER (), 2) AS trade_pct,
  ROUND(SUM(realized_pnl_bp), 2) AS pnl_bp,
  ROUND(AVG(realized_pnl_bp), 4) AS ev_per_trade_bp,
  ROUND(AVG(win) * 100.0, 2) AS win_rate_pct,
  ROUND(AVG(hard_stop) * 100.0, 2) AS hs_rate_pct,
  ROUND(AVG(hold_sec), 2) AS avg_hold_sec,
  ROUND(median(hold_sec), 2) AS median_hold_sec,
  ROUND(quantile_cont(realized_pnl_bp, 0.05), 2) AS p5_pnl_bp,
  ROUND(quantile_cont(realized_pnl_bp, 0.01), 2) AS p1_pnl_bp
FROM bucketed
GROUP BY ladder, ladder_order
ORDER BY ladder_order;

-- ------------------------------------------------------------
-- Q2. Identity check: SUM(L0:L4) must equal Actual NET
-- ------------------------------------------------------------
WITH trades AS (
  SELECT realized_pnl_bp
  FROM read_parquet(
    'data/parquet/mm_fill_log/date=2026-09-2*/**/*.parquet',
    hive_partitioning = true,
    union_by_name = true
  )
  WHERE event = 'close'
    AND realized_pnl_bp IS NOT NULL
    AND hold_sec IS NOT NULL
    AND hold_sec >= 0
    AND ts >= epoch(TIMESTAMPTZ '2026-09-28 22:00:00+09:00')
    AND ts <  epoch(TIMESTAMPTZ '2026-09-29 07:00:00+09:00')
)
SELECT
  COUNT(*) AS total_n,
  ROUND(SUM(realized_pnl_bp), 4) AS net_pnl_bp
FROM trades;
-- Pass rule: abs(SUM(Q1.pnl_bp) - Q2.net_pnl_bp) < 0.02 → identity_ok=true

-- ------------------------------------------------------------
-- Q3. 5-second bins — detect regime break near 15s / 20-30s
-- ------------------------------------------------------------
WITH trades AS (
  SELECT
    hold_sec,
    realized_pnl_bp,
    reason AS exit_reason
  FROM read_parquet(
    'data/parquet/mm_fill_log/date=2026-09-2*/**/*.parquet',
    hive_partitioning = true,
    union_by_name = true
  )
  WHERE event = 'close'
    AND realized_pnl_bp IS NOT NULL
    AND hold_sec IS NOT NULL
    AND hold_sec >= 0
    AND hold_sec < 120
    AND ts >= epoch(TIMESTAMPTZ '2026-09-28 22:00:00+09:00')
    AND ts <  epoch(TIMESTAMPTZ '2026-09-29 07:00:00+09:00')
),
x AS (
  SELECT
    *,
    CAST(FLOOR(hold_sec / 5) * 5 AS INTEGER) AS hold_bin_start,
    CASE WHEN upper(exit_reason) LIKE 'HARD_STOP%' THEN 1 ELSE 0 END AS hard_stop
  FROM trades
)
SELECT
  hold_bin_start,
  hold_bin_start + 5 AS hold_bin_end,
  COUNT(*) AS n,
  ROUND(SUM(realized_pnl_bp), 2) AS pnl_bp,
  ROUND(AVG(realized_pnl_bp), 4) AS ev_per_trade_bp,
  ROUND(AVG(CASE WHEN realized_pnl_bp > 0 THEN 1.0 ELSE 0.0 END) * 100, 2) AS win_rate_pct,
  ROUND(AVG(hard_stop) * 100, 2) AS hs_rate_pct
FROM x
GROUP BY hold_bin_start
ORDER BY hold_bin_start;

-- ------------------------------------------------------------
-- Q4. Optional next stage — join orderbook_micro at entry (15s quality)
-- Requires aligning epoch seconds; mid/imbalance/taker at entry_ts.
-- ------------------------------------------------------------
-- WITH closes AS (... mm_fill_log close rows ...),
-- entry_ob AS (
--   SELECT c.*,
--          ob.mid_price, ob.imbalance, ob.taker_aggressiveness, ob.latency_ms
--   FROM closes c
--   ASOF JOIN (
--     SELECT timestamp/1000.0 AS ts_sec, mid_price, imbalance,
--            taker_aggressiveness, latency_ms
--     FROM read_parquet('data/parquet/orderbook_micro/date=2026-09-29/**/*.parquet',
--                       hive_partitioning=true, union_by_name=true)
--   ) ob ON ob.ts_sec <= c.entry_ts
-- )
-- SELECT ... GROUP BY ladder / adverse_at_entry ...

-- ------------------------------------------------------------
-- Q5. Champion UMM — materialize state JSON first, then run same ladder.
-- Example Python (venv):
--   import json, duckdb, pandas as pd
--   rows = [...]  # from data/dryrun_umm_tf2bp_state.json umm.trades
--   con = duckdb.connect(); con.register('umm_champion_trades', pd.DataFrame(rows))
-- Then replace read_parquet(...) with: SELECT * FROM umm_champion_trades
-- NOTE: state has no exit_reason → HS proxy pnl_bp <= -5.0 is HEURISTIC only.
-- Prefer log parse (parse_log_trades) when exit_reason required.
-- ============================================================
