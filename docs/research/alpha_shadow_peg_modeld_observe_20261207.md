# Alpha SHADOW PEG / ModelD observe bridge (2026-12-07)

**Status:** OBSERVE / NEED_MORE — not adoption  
**Locks:** `WIRE=NO` `LIVE=OFF` `ENFORCE=0` `AUTO_APPLY_LIVE=False`  
**Alpha ops note:** `~/gapcore-platform-alpha/docs/ops/alpha_shadow_peg_modeld_observe_20261207.md` (`ALPHA-PEG-OBS-001`)

## Scripts (this repo)

| Script | Role |
|--------|------|
| `scripts/research/cf_ticks_pfill_ev_grid.py` | Offline ticks_off × cal P_fill × EV/ADVERSE CF |
| `scripts/research/imp_val_repeg_modeld_tfoh.py` | Imp-val A re-peg / B ModelD / C TF_OH (**methodology fixed 2026-12-07**) |
| `scripts/research/modeld_b1_queue_observe.py` | Real-session ModelD B1 tip0 vs B0 queue-reach observe (**methodology fixed 2026-12-07 #15**) |

## Imp-val methodology defects (invalidated prior mid-exit run)

Prior `imp_val_repeg_modeld_tfoh` outputs that used **mid instant exits**, **overlapping positions**, **OOS cherry-pick**, **WF fold peek**, **fill_rate≡1**, or **nan→0 edges** are **not evidence**.

Fixed contract now:

1. Exit ≠ raw mid — soft maker tip + queue wait / escalate taker+3bp; urgency taker+fee
2. Single-position occupancy; cooldown from exit/cancel
3. Train-only candidate select; OOS evaluates baseline + selected only
4. WF `end_exclusive=f1` (no next-fold peek up to 900s)
5. `placed` counts unfilled attempts; NaN preserved; edges = `abs(micro_dev)` **proxy** (not live Decide)

Re-run: `overall=FAIL_NO_CANDIDATE_PASS` (SHA256_8=`9401db7c`); train selected B2/C1 but OOS WF 0/5 → FAIL_RESEARCH.

## Tests

- `tests/test_imp_val_repeg_modeld_tfoh.py` (defect regressions)
- `tests/test_modeld_b1_queue_observe.py`

## Local artifacts (gitignored under `data/`)

`data/research/signal_interaction/{cf_ticks_pfill_ev_grid,imp_val_repeg_modeld_tfoh,modeld_b1_queue_observe}.{json,md}`

## ModelD B1 observe defects (invalidated prior decision basis)

Prior `modeld_b1_queue_observe` runs that gated on **reach_B1 conditioned** B1 vs B0, used **would_fill without own-SIZE consume / no repeg queue-reset / no clock skew**, or **raw mid 60s markout without occupancy** are **not evidence**.

Fixed contract:

1. Decision gates = **B1_ALL vs B0_ALL** (`reach_B1` is DIAG only)
2. Fill = drain ahead 0.010 then own SIZE 0.001; session timeline resets queue on limit change; CF = first-leg≤60s; print clock skew grid
3. Costed markout (maker wait / taker+3bp) + single-position occupancy for Net/MaxDD

Re-run SHA256_8=`650d2042`: verdict **OBSERVE_POSITIVE_KEEP_LIMITED** on ALL gates; **promote=false** / observe_only (not adoption).

## Decision snapshot

- ModelD B1 tip0: observe-positive on ALL basis after fix, still **promote=false**.
- Imp-val A/B/C after fix: still **FAIL_NO_CANDIDATE_PASS** (honest costs).
- Do not touch feeder / RT100 / Alpha PIDs or distilled LUTs / experiment_ledger from these runs.
