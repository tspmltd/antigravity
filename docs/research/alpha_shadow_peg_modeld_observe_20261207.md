# Alpha SHADOW PEG / ModelD observe bridge (2026-12-07)

**Status:** OBSERVE / NEED_MORE — not adoption  
**Locks:** `WIRE=NO` `LIVE=OFF` `ENFORCE=0` `AUTO_APPLY_LIVE=False`  
**Alpha ops note:** `~/gapcore-platform-alpha/docs/ops/alpha_shadow_peg_modeld_observe_20261207.md` (`ALPHA-PEG-OBS-001`)

## Scripts (this repo)

| Script | Role |
|--------|------|
| `scripts/research/cf_ticks_pfill_ev_grid.py` | Offline ticks_off × cal P_fill × EV/ADVERSE CF |
| `scripts/research/imp_val_repeg_modeld_tfoh.py` | Imp-val A re-peg / B ModelD / C TF_OH (gate FAIL) |
| `scripts/research/modeld_b1_queue_observe.py` | Real-session ModelD B1 tip0 vs B0 queue-reach observe |

## Tests

- `tests/test_imp_val_repeg_modeld_tfoh.py`
- `tests/test_modeld_b1_queue_observe.py`

## Local artifacts (gitignored under `data/`)

`data/research/signal_interaction/{cf_ticks_pfill_ev_grid,imp_val_repeg_modeld_tfoh,modeld_b1_queue_observe}.{json,md}`

## Decision snapshot

- ModelD B1 tip0: **NEED_MORE_DATA**, promote=false (B1≈B0; reach subset N&lt;30; real fills=0).
- Do not touch feeder / RT100 / Alpha PIDs or distilled LUTs / experiment_ledger from these runs.
