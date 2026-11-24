# CSR-699 — tape_feature_lab Stage1→2 · legacy preferred-loop pivot

- ts_jst: 2026-11-24T07:30:00+0900
- event: RESEARCH_LOOP_PIVOT_STAGE2
- product: FX_BTC_JPY
- wire: NO
- live: OFF / untouched
- AUTO_APPLY_LIVE: false
- Economic_PASS: NO
- operator_go: YES (Phase C + Phase D)

## Summary

Preferred discovery moves from `agy-ml-trainer` / CH_* factory to **`tape_feature_lab` Stage1→Stage2**. Stage2 evaluates independent `TF_*` entry hypotheses with `HonestPaperBook(strict_own_size=True)` + `ToxicFillBias` + force-cross **-1.5bp** at horizon. PASS does **not** promote LIVE or inject elite lanes. Old preferred loop is marked legacy; timers `apex-evolution` / `agy-ml-trainer` / `agy-live-ev-research` remain stopped.

## Phase C

| Item | Lock |
| :--- | :--- |
| Stage2 module | `scripts/research/tape_feature_lab/stage2_strategy.py` |
| Hypothesis id | `TF_<yyyymmdd>_<feat>_<h>` (no CH_* clones) |
| Position | single open; no overlap |
| Exit at horizon h | adverse touch + `-1.5bp` force cross (no slip-through) |
| OOS PASS | N≥30 ∧ median_bp>0 ∧ L3>0 ∧ PF>1.2 ∧ p_pnl<0.05 |
| Cap | ≤2 hypotheses / run |
| Ledger | production only (not `--dry-run`); meta WIRE=NO / ENFORCE=0 / LIVE=OFF |
| Runner | `--stage all` / `--dry-run`; service uses flock + `--stage all` |
| Digest / 3h | TF_ ledger 24h + Queue statuses; factory OFF |
| Sentinel / audit | `audit_tape_feature_lab`; Gate a/b include `tape_feature_lab/**` |

## Phase D

| Item | Change |
| :--- | :--- |
| `ml_auto_trainer.py` | header: legacy; timer stopped; discovery → tape_feature_lab |
| FIX.me / MEM.md / CSR | fact-only refresh (this document) |

## Governance

GOV: LIVE=OFF · WIRE=NO · ENFORCE=0 · AUTO_APPLY_LIVE=False · Economic_PASS=NO · DISABLE_STRATEGY_FACTORY=1 · MAX_ARENA_SLOTS=0 · dryrun/feeder/200ms tape **not** stopped

## Canonical paths

- `scripts/research/tape_feature_lab/`
- `deploy/agy-tape-feature-lab.{service,timer}`
- `docs/research_backlog.md` (`## Queue`)
- `data/mm_research/tape_feature_lab/stage2_scorecard_*.json`
