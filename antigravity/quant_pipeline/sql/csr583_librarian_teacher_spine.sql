-- CSR-583 Research Librarian teacher spine (DuckDB)
-- Join Inventory + Council + Micro + Execution on execution_id
-- Teacher fields from Fusion: candidate · decision · realized_pnl
-- final_action alone is forbidden as the sole label
-- WIRE=NO · research-only

CREATE TABLE IF NOT EXISTS librarian_teacher_spine (
  run_id              VARCHAR NOT NULL,
  execution_id        VARCHAR NOT NULL,
  candidate_id        VARCHAR NOT NULL,
  strategy_id         VARCHAR,
  ts_jst              TIMESTAMP,
  -- Fusion decision / outcome
  candidate           VARCHAR,
  decision            VARCHAR,          -- BUY|SELL|HOLD|...
  realized_pnl_bp     DOUBLE,
  -- Inventory state (research)
  inventory_age_sec   DOUBLE,
  inventory_side      VARCHAR,
  inventory_proxy     DOUBLE,
  hold_ladder         VARCHAR,          -- L0..L4 candidate labels only (not fixed rules)
  -- CF horizons (Inventory Decay) — not fixed-exit teachers
  cf_10s_bp           DOUBLE,
  cf_20s_bp           DOUBLE,
  cf_30s_bp           DOUBLE,
  cf_45s_bp           DOUBLE,
  cf_60s_bp           DOUBLE,
  cf_90s_bp           DOUBLE,
  best_cf_horizon_sec INTEGER,
  best_cf_bp          DOUBLE,
  early_unwind_better BOOLEAN,          -- research label
  -- Micro
  spread_bp           DOUBLE,
  imbalance           DOUBLE,
  micro_dev           DOUBLE,
  tip_bid             DOUBLE,
  tip_ask             DOUBLE,
  cancel_rate         DOUBLE,
  taker_total         DOUBLE,
  latency_ms          DOUBLE,
  regime              VARCHAR,
  -- Council / FakeBO
  veto_effective      BOOLEAN,
  veto_value_bp       DOUBLE,
  fakebo_flag         BOOLEAN,
  council_state       VARCHAR,
  -- Trend state (P1) — strength 1.00 ≠ probability
  raw_trend_move      DOUBLE,
  prev_direction      VARCHAR,
  current_direction   VARCHAR,
  time_since_flip_sec DOUBLE,
  trend_state_label   VARCHAR,          -- CONTINUE|WEAKEN|FLIP|REACCELERATE
  -- Adverse (SHADOW)
  adverse_valid       BOOLEAN DEFAULT FALSE,
  adverse_null        BOOLEAN DEFAULT TRUE,
  PRIMARY KEY (run_id, execution_id, candidate_id)
);

-- Factor IC evaluation views are research-only; no AUTO_APPLY into execution weights.
-- Adverse: NULL must not coerce to 0; economic eval only after health gate.
