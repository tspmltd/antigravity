# TF2B_SFV Dry-Run Directive

**Model name:** `TF2B_SFV`  
**Status:** LOCK · WIRE=NO · ENFORCE=0 · DRYRUN only  
**Stack:** State A (TF2B_10.15) × FBV (FakeBO+Truth bypass) × Sentinel (LiquidityAbsorption)  
**CSR:** CSR-598 · observation-first · no logic retune

## Lanes (Phase 2 ANOVA)

| Lane | ID | Entry | Exit |
|------|-----|-------|------|
| L0 | `TF2B_SFV_CTRL` | State A | Baseline · Sentinel OBSERVE (Phase 1 shadow) |
| L1 | `TF2B_SFV_L1` | State A + FBV | Baseline only |
| L2 | `TF2B_SFV_L2` | State A | Baseline **or** Sentinel (earlier wins) |
| L3 | `TF2B_SFV` | State A + FBV | Baseline **or** Sentinel (full stack) |

### ANOVA

```
fbv_bp         = L1 − L0
sentinel_bp    = L2 − L0
interaction_bp = L3 − L1 − L2 + L0
total_bp       = L3 − L0
```

## Phase 1 attribution (log only)

- Artifact: `ctrl_shadow_sentinel_exit.jsonl`
- Formula: **Sentinel単独(Phase1) ≈ Σ (shadow_pnl − actual_pnl)** on L0 path
- Metrics: `attribution_phase1.sentinel_alone_bp`

## Phase 3 (DuckDB)

Daily table `component_pnl`:

| column | meaning |
|--------|---------|
| date | JST |
| fbv_bp | L1−L0 |
| sentinel_bp | L2−L0 |
| interaction_bp | L3−L1−L2+L0 |
| total_bp | L3−L0 |

- CLI: `python -m antigravity.quant_pipeline.aggregate_sfv_component_pnl`
- Artifacts: `component_pnl_daily.{jsonl,csv,parquet}` · `sfv_attribution.duckdb`
- Also refreshed on each SFV Discord report

## Frozen

- No State A tercile retune
- No TruthLayer rewrite / FakeBO micro retune
- No Sentinel threshold retune
- No LIVE / PAPER / existing FBV / 10.15 shadow touch

## Ops

- Start: `scripts/start-dryrun-tf2b-sfv.sh`
- Stop: `scripts/stop-dryrun-tf2b-sfv.sh`
- Discord: `post_tf2b_sfv_dryrun` every 3600s (hourly)
- Artifacts: `data/mm_research/tf2b_sfv_dryrun/`
