# HONEST Adverse Layer Matrix (Phase 1)

WIRE=NO. Source of truth for Observe / Veto / Fast Cut / Hard Stop / Execution.

## Diagnosis

A single fixed threshold (`-1.5` / `-1.8`) conflated four layers and caused:

- MS2 hypersensitivity death (morning noise ADVERSE_FAST)
- MM4 delayed death (BOOK_CROSS after adverse)
- TF instant HARD_STOP (observe without entry veto)

## Profiles

| Profile | Used by | `path_toxic` | Fatal valve | Preferred exec |
|--|--|--|--|--|
| `scalp` | MS2 | **OFF** | HARD_STOP `-4bp` | HIT_BID_FORCE on HS |
| `inventory_mm` | MM5 (MM4 later) | ON (`mae<=-1.5` or `ae1s<=-1.0`) | HARD_STOP `-4bp` | HIT_TOUCH |
| `trend` | TF (Phase 3) | OFF (`ae_1s` lead cut instead) | HARD_STOP + TRAIL | HIT_BID / LEAD force |

Global constants remain in kit for inventory_mm; scalp/trend must not consult them for early cut.

## Phase 1 MS2 lifecycle

1. **Entry** — `should_veto_entry(adverse_score >= 55)` refuse toxic flat board
2. **Hold** — `-1.5bp` noise ignored (`path_toxic` always false); EV live → hold; EV gone → harvest/`EV_GONE`
3. **Fatal (Phase1b time shield)** —
   - hold ≤ **5s**: only extreme `pnl <= -8bp` → `HARD_STOP` (shield)
   - hold > **5s**: normal `pnl <= -4bp` → `HARD_STOP` + `HIT_BID_FORCE`

Exit order in `_eval_wobi3_dynamic_exit`:

`HARD_STOP` (shielded) → `path_toxic` (no-op on scalp) → `EV_HOLD` / `EV_GONE`

## A/B success (MS2 vs MS1)

- `ADVERSE_FAST` ≈ 0 under scalp
- Morning win-avg moves toward MS1 (hypersensitivity gone)
- `HARD_STOP` may fire; must not destroy win average relative to uncontrolled drawdown

## Phase 2 MM4 (deployed)

`WOBIMM4_HONEST`:

- `ADVERSE_HIT_TOUCH=True` — `adverse_cut` / `adverse_fast` / `hard_stop` / `ev_gone` exit at touch same tick
- Force fill: `HIT_TOUCH_FORCE` (adverse) or `HIT_BID_FORCE` (hard_stop) — **BOOK_CROSS wait banned** for these exits
- Kit `profile=inventory_mm`: HARD_STOP(-4) then `path_toxic` before harvest policy
- Policy `adverse_cut` at −1.8 still applies; now also HIT_TOUCH (was lag death −7〜−8bp)
- `INSTANT_HARVEST` kept (A/B vs MM5)
- MM4X2 inherits via `WOBIMM4HonestDryRun`

Observe success: adverse exits show `source=HIT_TOUCH_FORCE|HIT_BID_FORCE`, `adverse_overrun_bp` clipped near trigger (not −7〜−8).

## Phase 3 TF Lead (2026-11-08)

Do **not** reuse `adverse_score≥55` (MS2 de-repair + TF ledger: not predictive).

Wired on **TF2A only** via `tf_adverse_lead.py`. **TF1A = Lead OFF baseline** (A/B).

1. **Entry lead** — `vacuum_score ≥ 0.5` → `LEAD_ENTRY_VETO` (TF1A ledger CF Δ≈+91bp)
2. **Path lead** — `ae_1s ≤ −1.0` ∧ `peak < +5` ∧ `unreal ≤ 0` → `LEAD_ADVERSE_CUT` before HARD_STOP −4
3. streak / score55 — observe only (`lead_weak_streak_obs`, `lead_score55_obs`)

Exit order (TF2A): `HARD_STOP` → `LEAD_ADVERSE_CUT` → BREAKEVEN → TRAIL → TREND_COLLAPSE

## Next

- Phase 4: Bad Cut / Good Cut live attribution (kit quality counters + offline CF)
- Optional later: CSR-521 inventory dwell cut (10s/30s × MAE)
