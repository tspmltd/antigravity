-- CSR-582 PEG_v3 Terminal teacher schema (DuckDB)
-- Streams: orderbook_micro ⊥ fusion_log ⊥ execution_log
-- Teacher: FusionDecisionLog.realized_pnl joined post-hoc
-- 0 = research-only · WIRE=NO · no promotion from these tables

CREATE TABLE IF NOT EXISTS peg_v3_terminal_candidate (
  run_id              VARCHAR NOT NULL,
  candidate_id        VARCHAR NOT NULL,
  execution_id        VARCHAR,
  ts_jst              TIMESTAMP,
  side                VARCHAR,
  -- Baseline
  baseline_entry      DOUBLE,
  baseline_exit       DOUBLE,
  baseline_realized_bp DOUBLE,
  -- PEG path
  eligible            BOOLEAN,
  filter_reason       VARCHAR,
  order_posted        BOOLEAN,
  fill                BOOLEAN,
  fill_latency_ms     DOUBLE,
  entry_price         DOUBLE,
  exit_price          DOUBLE,
  exit_reason         VARCHAR,
  realized_bp         DOUBLE,
  failure_class       VARCHAR,  -- FILTERED|NO_POST|NO_FILL|BAD_ENTRY|AGING_EXIT|OTHER_EXIT
  failure_type        VARCHAR,  -- OPPORTUNITY_LOSS|REALIZED_LOSS|NULL
  PRIMARY KEY (run_id, candidate_id)
);

CREATE TABLE IF NOT EXISTS peg_v3_aging_cf (
  run_id                 VARCHAR NOT NULL,
  candidate_id           VARCHAR NOT NULL,
  execution_id           VARCHAR,
  actual_exit_bp         DOUBLE,
  cf_plus_1s             DOUBLE,
  cf_plus_3s             DOUBLE,
  cf_plus_5s             DOUBLE,
  cf_plus_10s            DOUBLE,
  cf_plus_30s            DOUBLE,
  baseline_exit_cf       DOUBLE,
  aging_incremental_bp   DOUBLE, -- actual_exit_bp - baseline_exit_cf
  PRIMARY KEY (run_id, candidate_id)
);

CREATE TABLE IF NOT EXISTS peg_v3_metric_audit (
  run_id            VARCHAR NOT NULL,
  metric_name       VARCHAR NOT NULL, -- Capture|AE_3s|ToxicAvoidance
  formula_version   VARCHAR,
  numerator         DOUBLE,
  denominator       DOUBLE,
  raw_value         DOUBLE,
  sample_n          BIGINT,
  reported          DOUBLE,
  recomputed        DOUBLE,
  difference        DOUBLE,
  raw_components    JSON,
  capture_valid     BOOLEAN DEFAULT FALSE,
  PRIMARY KEY (run_id, metric_name)
);

CREATE TABLE IF NOT EXISTS peg_v3_maker_entry_ablation (
  run_id               VARCHAR NOT NULL,
  arm                  VARCHAR NOT NULL, -- CTRL|ARM
  eligible_n           BIGINT,
  posted_n             BIGINT,
  fill_n               BIGINT,
  fill_rate            DOUBLE,
  entry_advantage_bp   DOUBLE,
  ae_1s                DOUBLE,
  ae_3s                DOUBLE,
  mae_bp               DOUBLE,
  mfe_bp               DOUBLE,
  realized_bp          DOUBLE,
  opportunity_cost_bp  DOUBLE,
  PRIMARY KEY (run_id, arm)
);

-- Integrity: never JOIN rolling24h aggregates into run-local rows without run_id filter.
-- Run boundary lock: 2026-10-05T15:49 JST restart starts a new run_id.
