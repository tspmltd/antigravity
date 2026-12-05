# PEG_v3 Terminal Research Directive — CSR-582

**STATUS:** Promotion=REJECT · Optimization=CLOSED · PEG_v4=PROHIBITED  
**GOV:** WIRE=NO · ENFORCE=0 · AUTO_APPLY=OFF · Economic_PASS=NO  
**Extends:** CSR-575 (attribution) · CSR-578 (drop-path)

## Thesis (lock)

PEG_v3 as a **package** is terminal. At ~18:00 JST Baseline gap was reported **−303.63bp**.  
Do **not** search new thresholds. Isolate salvageable parts only:

1. Maker Entry (component)
2. AgingGuard CF (value, not count)
3. Metric audit (Capture / AE_3s / ToxicAvoidance)
4. Opportunity attribution (OPPORTUNITY_LOSS vs REALIZED_LOSS)

Terminal binary after P0+P1 complete: **KEEP_COMPONENT** or **ARCHIVE_PEG**.

## Lake

Existing 2vCPU path remains:

`orderbook_micro` ⊥ `fusion_log` ⊥ `execution_log` → Parquet → DuckDB  
Teacher: `FusionDecisionLog.realized_pnl` joined post-hoc.

**Add to every record:** `run_id` · `candidate_id` · `execution_id` · `exit_reason` · `failure_class`

## P0 — Run integrity

- Fix **15:49 restart** as run boundary (new `run_id`).
- Separate **run-local counters** from **rolling24h** metrics (never mix).

## P0 — Baseline attribution (per candidate)

Baseline: `timestamp · side · baseline_entry · baseline_exit · baseline_realized_bp`

PEG: `eligible · filter_reason · order_posted · fill · fill_latency · entry_price · exit_price · exit_reason · realized_bp`

`failure_class` ∈ {FILTERED, NO_POST, NO_FILL, BAD_ENTRY, AGING_EXIT, OTHER_EXIT}

## P0 — Failure type (must separate)

| Class | Definition |
|-------|------------|
| OPPORTUNITY_LOSS | Baseline profitable · PEG no trade |
| REALIZED_LOSS | PEG traded · PEG realized_bp < 0 |

Mixing the two in one metric is **forbidden**.

## P0 — Aging CF

For every AgingExit:

- `actual_exit_bp`
- CF horizons: +1s · +3s · +5s · +10s · +30s
- `baseline_exit_cf`
- `aging_incremental_bp = actual_exit_bp - baseline_exit_cf`

Evaluate **bp**, never fire-count.

## P0 — Metric audit

- `CAPTURE_VALID=false` (keep)
- Capture store: `formula_version · numerator · denominator · raw_value · sample_n`
- AE_3s: `reported · recomputed · difference` from raw quotes
- ToxicAvoidance: `formula_version · raw_components · sample_n`

## P1 — Maker Entry ablation

| Arm | Entry | Exit |
|-----|-------|------|
| CTRL | Baseline Entry | Baseline Exit |
| ARM | Maker Entry | Baseline Exit |

Compare: eligible_n · posted_n · fill_n · fill_rate · entry_advantage_bp · AE_1s · AE_3s · MAE · MFE · realized_bp · opportunity_cost  

Exit-system effects **excluded** — measure Maker Entry alone.

## BE3 / Fake Liq PEG

- BE3: exits=0 continues → **N/A** · parameter search forbidden
- Fake Liq PEG: skip=0 continues → **N/A** · distinct from Council FakeBO · thr change forbidden

## Forbidden

- PEG_v4
- threshold / parameter search
- promotion / PASS from AE or Capture
- returning to optimization after terminal binary
- cross-run sum / rolling24h mixed with run-local

## Commands

```bash
python3 -m antigravity.quant_pipeline.csr582_peg_v3_terminal_research_directive_lock
```
