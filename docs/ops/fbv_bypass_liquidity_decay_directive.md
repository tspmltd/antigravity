# FBV Bypass — Liquidity Decay Research Directive (CSR-592)

**Status:** LOCK · WIRE=NO · ENFORCE=0 · DRYRUN only  
**Date:** 2026-10-16

## Arrival

- Yesterday: **Liquidity Alive?** (Truth / survivor_core)
- Today: **Alive but weakening** (sma30 / refill decay while return still green to T+20s)
- Next question: **Alive → Decaying → Dead** (3-stage)

## Repair priority (do in order)

| # | Task | Gate |
|---|---|---|
| 修繕1 | Collect **n_bypass ≥ 30** specimens (GOOD vs BAD) | accumulate only |
| 修繕2 | Persist `delta_sma30_10s/20s`, `delta_refill_10s/20s` | logging only |
| 修繕3 | Separation power (AUC / IG / SHAP — any one) | **refuse if n < 30** |
| 修繕4 | First Momentum/Decay gate on FBV bypass | **実装禁止 until n ≥ 30** |

## Forbidden now

- ❌ Threshold tuning
- ❌ Bypass stop / disable
- ❌ TruthLayer rewrite

Reason: BAD=1 · GOOD=0 → statistically unknown.

## Classification (label only)

- `GOOD_BYPASS` if `final_pnl_bp > 0` else `BAD_BYPASS`
- Portfolio Net/PF/WR evaluation: Step1 n≥30 · Step2 n≥100 · Step3 n≥300

## Artifacts

- Live dryrun: `data/mm_research/tf2b_fbv_dryrun/`
- Specimens: `bypass_specimens.jsonl`
- Status: `python -m antigravity.quant_pipeline.audit_fbv_bypass_collect_status`
- Phase3: `FBV_BYPASS_AUDIT_PHASE3.json`

## Non-goals until n≥30

No gate wire · no ENFORCE · no LIVE/PAPER touch · no FakeBO micro retune.
