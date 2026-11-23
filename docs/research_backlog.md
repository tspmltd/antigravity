# Research Backlog — APEX Phase8

Updated: 2026-11-24T06:38:00+09:00

## CSR-698 LOCK (2026-11-24) — live282_v2_strict

- Unified DRYRUN: MaxHold-first · PROT/-1.5 · exit ToxicFillBias · `SIM_MODEL_VERSION=live282_v2_strict`
- CF/PASS: N≥30 ∧ L3>0 ∧ PF>1.2 ∧ p · FORCE_CROSS=-1.5（旧 0.02 / +4708 は stale）
- evolution hunt baseline: **UNVERIFIED_STALE**（hardcoded Net>+4708 削除）— A/B は live scorecard Δ のみ
- Offline age≥90 TP-bypass → transplant **不可 / GO待ち**（Go port=NO）
- 正本: FIX.me CSR-698 · `docs/csr/CSR-698-live282-v2-strict-maxhold-anti-stale.md`

## Phase8 MakerOffset × Trail/TP15

- `P8_H1`: FAIL N=171 PF=1.1358 Net=59.267 TP/TR/SL/TO=10/94/67/0 pulls3s=12
- `P8_H2`: FAIL N=158 PF=1.1496 Net=67.6318 TP/TR/SL/TO=15/80/63/0 pulls3s=10
- `P8_H3`: FAIL N=158 PF=1.1496 Net=67.6318 TP/TR/SL/TO=15/80/63/0 pulls3s=10

Best: `P8_H2` entry_enabled=False

## Next
1. Dual-venue / multi-day GCS holdout for Trail/TP15.
2. Adaptive offset 0.915–0.975 by opposing depth.
3. Fee-rebate aware maker credit in PF.

## Evolution nudge 2026-11-24 01:43 JST (baseline UNIFIED_MAIN_PROT)
- Hunt Unified A/B Δbp > 0 vs LaneA ['WOBIMM4x2_PROT', 'MS1x2_PROT'] (PF>1.54 Net>4708.2667bp)
- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only
- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate
- PegTrail P8_PASS = observer-only (not hunt baseline)

## Evolution nudge 2026-11-24 01:58 JST (baseline UNIFIED_MAIN_PROT)
- Hunt Unified A/B Δbp > 0 vs LaneA ['WOBIMM4x2_PROT', 'MS1x2_PROT'] (PF>1.54 Net>4708.2667bp)
- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only
- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate
- PegTrail P8_PASS = observer-only (not hunt baseline)

## Evolution nudge 2026-11-24 02:13 JST (baseline UNIFIED_MAIN_PROT)
- Hunt Unified A/B Δbp > 0 vs LaneA ['WOBIMM4x2_PROT', 'MS1x2_PROT'] (PF>1.54 Net>4708.2667bp)
- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only
- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate
- PegTrail P8_PASS = observer-only (not hunt baseline)

## Evolution nudge 2026-11-24 02:28 JST (baseline UNIFIED_MAIN_PROT)
- Hunt Unified A/B Δbp > 0 vs LaneA ['WOBIMM4x2_PROT', 'MS1x2_PROT'] (PF>1.54 Net>4708.2667bp)
- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only
- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate
- PegTrail P8_PASS = observer-only (not hunt baseline)

## Evolution nudge 2026-11-24 02:43 JST (baseline UNIFIED_MAIN_PROT)
- Hunt Unified A/B Δbp > 0 vs LaneA ['WOBIMM4x2_PROT', 'MS1x2_PROT'] (PF>1.54 Net>4708.2667bp)
- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only
- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate
- PegTrail P8_PASS = observer-only (not hunt baseline)

## Evolution nudge 2026-11-24 02:58 JST (baseline UNIFIED_MAIN_PROT)
- Hunt Unified A/B Δbp > 0 vs LaneA ['WOBIMM4x2_PROT', 'MS1x2_PROT'] (PF>1.54 Net>4708.2667bp)
- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only
- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate
- PegTrail P8_PASS = observer-only (not hunt baseline)

## Evolution nudge 2026-11-24 03:13 JST (baseline UNIFIED_MAIN_PROT)
- Hunt Unified A/B Δbp > 0 vs LaneA ['WOBIMM4x2_PROT', 'MS1x2_PROT'] (PF>1.54 Net>4708.2667bp)
- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only
- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate
- PegTrail P8_PASS = observer-only (not hunt baseline)

## Evolution nudge 2026-11-24 03:28 JST (baseline UNIFIED_MAIN_PROT)
- Hunt Unified A/B Δbp > 0 vs LaneA ['WOBIMM4x2_PROT', 'MS1x2_PROT'] (PF>1.54 Net>4708.2667bp)
- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only
- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate
- PegTrail P8_PASS = observer-only (not hunt baseline)

## Evolution nudge 2026-11-24 03:43 JST (baseline UNIFIED_MAIN_PROT)
- Hunt Unified A/B Δbp > 0 vs LaneA ['WOBIMM4x2_PROT', 'MS1x2_PROT'] (PF>1.54 Net>4708.2667bp)
- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only
- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate
- PegTrail P8_PASS = observer-only (not hunt baseline)

## Evolution nudge 2026-11-24 03:58 JST (baseline UNIFIED_MAIN_PROT)
- Hunt Unified A/B Δbp > 0 vs LaneA ['WOBIMM4x2_PROT', 'MS1x2_PROT'] (PF>1.54 Net>4708.2667bp)
- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only
- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate
- PegTrail P8_PASS = observer-only (not hunt baseline)

## Evolution nudge 2026-11-24 04:13 JST (baseline UNIFIED_MAIN_PROT)
- Hunt Unified A/B Δbp > 0 vs LaneA ['WOBIMM4x2_PROT', 'MS1x2_PROT'] (PF>1.54 Net>4708.2667bp)
- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only
- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate
- PegTrail P8_PASS = observer-only (not hunt baseline)

## Evolution nudge 2026-11-24 04:28 JST (baseline UNIFIED_MAIN_PROT)
- Hunt Unified A/B Δbp > 0 vs LaneA ['WOBIMM4x2_PROT', 'MS1x2_PROT'] (PF>1.54 Net>4708.2667bp)
- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only
- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate
- PegTrail P8_PASS = observer-only (not hunt baseline)

## Evolution nudge 2026-11-24 04:43 JST (baseline UNIFIED_MAIN_PROT)
- Hunt Unified A/B Δbp > 0 vs LaneA ['WOBIMM4x2_PROT', 'MS1x2_PROT'] (PF>1.54 Net>4708.2667bp)
- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only
- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate
- PegTrail P8_PASS = observer-only (not hunt baseline)

## Evolution nudge 2026-11-24 04:58 JST (baseline UNIFIED_MAIN_PROT)
- Hunt Unified A/B Δbp > 0 vs LaneA ['WOBIMM4x2_PROT', 'MS1x2_PROT'] (PF>1.54 Net>4708.2667bp)
- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only
- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate
- PegTrail P8_PASS = observer-only (not hunt baseline)

## Evolution nudge 2026-11-24 05:13 JST (baseline UNIFIED_MAIN_PROT)
- Hunt Unified A/B Δbp > 0 vs LaneA ['WOBIMM4x2_PROT', 'MS1x2_PROT'] (PF>1.54 Net>4708.2667bp)
- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only
- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate
- PegTrail P8_PASS = observer-only (not hunt baseline)

## Evolution nudge 2026-11-24 05:28 JST (baseline UNIFIED_MAIN_PROT)
- Hunt Unified A/B Δbp > 0 vs LaneA ['WOBIMM4x2_PROT', 'MS1x2_PROT'] (PF>1.54 Net>4708.2667bp)
- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only
- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate
- PegTrail P8_PASS = observer-only (not hunt baseline)

## Evolution nudge 2026-11-24 05:43 JST (baseline UNIFIED_MAIN_PROT)
- Hunt Unified A/B Δbp > 0 vs LaneA ['WOBIMM4x2_PROT', 'MS1x2_PROT'] (PF>1.54 Net>4708.2667bp)
- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only
- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate
- PegTrail P8_PASS = observer-only (not hunt baseline)

## Evolution nudge 2026-11-24 05:58 JST (baseline UNIFIED_MAIN_PROT)
- Hunt Unified A/B Δbp > 0 vs LaneA ['WOBIMM4x2_PROT', 'MS1x2_PROT'] (PF>1.54 Net>4708.2667bp)
- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only
- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate
- PegTrail P8_PASS = observer-only (not hunt baseline)

## Evolution nudge 2026-11-24 06:13 JST (baseline UNIFIED_MAIN_PROT)
- Hunt Unified A/B Δbp > 0 vs LaneA ['WOBIMM4x2_PROT', 'MS1x2_PROT'] (PF>1.54 Net>4708.2667bp)
- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only
- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate
- PegTrail P8_PASS = observer-only (not hunt baseline)

## Evolution nudge 2026-11-24 06:28 JST (baseline UNIFIED_MAIN_PROT)
- Hunt Unified A/B Δbp > 0 vs LaneA ['WOBIMM4x2_PROT', 'MS1x2_PROT'] (PF>1.54 Net>4708.2667bp)
- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only
- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate
- PegTrail P8_PASS = observer-only (not hunt baseline)
