# Research Librarian Teacher v3 — WIRE-candidate stability — CSR-584

**Phase:** correlation → **stable conditional edge**  
**GLOBAL:** WIRE=NO · ENFORCE=0 · AUTO_APPLY=OFF · LIVE=OFF  
**Extends:** CSR-583 / 583b / 583c teacher spine

## Thesis

Do **not** complicate the model. Take the OOS signal `spread × inventory_age` IC ≈ **+0.047** and answer:

1. **Which State** does it live in? (`hold_ladder × spread_bucket × regime`)
2. **Which CF horizon** carries early-unwind edge? (10/20/30/45/60/90)
3. **Does it survive other periods?** (day/time-split stability)

Only conditions that remain stable become **WIRE candidates** (still not wired).

## Lake (unchanged)

| Stream | Role |
|--------|------|
| `fusion_log` / labeled | decision log · candidate · realized_pnl |
| `orderbook_micro` | board features |
| `execution_log` | fills / PnL results (keys required going forward) |

DuckDB post-hoc diffs only. No new agents.

## Stability gates (research)

A cell is a **WIRE_CANDIDATE** only if all hold:

| Gate | Rule |
|------|------|
| G1 n | cell n ≥ 200 per evaluation period |
| G2 sign | Factor IC (or loss_sep) **same sign** in ≥ 2 of 3 calendar days |
| G3 OOS | within-day time-split half: IC or loss_sep > 0 on OOS half |
| G4 horizon | if using CF: mean(actual − cf_h) consistent sign on ≥ 2 days OR on ≥ 2 disjoint within-day windows |
| G5 no thr | no threshold search / no new version — report cell definition only |

**Fail → DROP_CELL** (not WIRE).

## Outputs

- State × day IC table for `spread_only` vs `spread×inventory_age`
- Horizon scorecard: which h improves early-unwind bp
- Shortlist: `WIRE_CANDIDATE` cells with definition + metrics
- Explicit `NOT_STABLE` list

## Forbidden

- Model complexity / new factors before shortlist
- AUTO_APPLY / ENFORCE / LIVE flip from this CSR
- Promoting on single-day correlation alone
- Mixing rolling24h with run-local without `run_id`

## Commands

```bash
python3 -m antigravity.quant_pipeline.csr584_teacher_v3_wire_candidate_stability
```
