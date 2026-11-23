# CSR-698 — live282_v2_strict MaxHold-first · anti-stale CF/scorecard

- ts_jst: 2026-11-24T06:38:00+0900
- event: DRYRUN_SIM_HARDENING + RESEARCH_INSTRUMENT_ALIGN
- product: FX_BTC_JPY
- wire: NO
- live: OFF / untouched
- AUTO_APPLY_LIVE: false
- Economic_PASS: NO
- operator_go: YES (Strict MaxHold Plan + remaining-hole fixes 1–6)

## Summary

Unified DRYRUN / ML / Sentinel / digest / shadow / 247 / evolution を **liveparity_v1 + `live282_v2_strict`** に揃える。MaxHold を TP/PROT_LOCK より前に固定し、強制クロスコストを **-1.5bp**、exit にも ToxicFillBias、CF/PASS ゲートを **N≥30 ∧ L3>0 ∧ PF>1.2 ∧ p** に統一。第5条 Anti-Stale（ハードコード +4708 削除 · version filter）。

## Offline precondition (transplant)

- MS1x2_PROT_MLB age≥90 TP-bypass ablation（A/B/C）: ledger CF では edge 見え、full-tape OOS は N≪30。
- verdict: **移植不可 / GO待ち**（Go port しない）。
- artifacts: `data/mm_research/zerobase_entry_hypotheses/` · `scripts/research/eval_zerobase_entry_*.py`

## Dryrun / sim

| Item | Lock |
| :--- | :--- |
| `SIM_MODEL` | `liveparity_v1` |
| `SIM_MODEL_VERSION` | `live282_v2_strict`（strict90 → v2 へ回転） |
| Exit order | `MAX_HOLD_CROSS` **before** TP / PROT_LOCK（age≥90 · is_cross_exit · CH guard） |
| Cross slip | PROT / DEFAULT_CROSS = **-1.5bp** (`liveparity/cross_exit_slip.py`) |
| Exit fill | ToxicFillBias（entry と同一 · refuse はポジション維持） |
| Ledger | `*_pre_strict90_*` / `*_pre_v2_strict_*.bak` へローテ |

## Research instruments

| Module | Change |
| :--- | :--- |
| `ml_auto_trainer` | kill fwd→drawdown leak · `FORCE_CROSS_SLIP_BP=-1.5` · `score_pnl_deltas` |
| `unified_critic_sentinel` | Audit7 sim_model+version · CF 0.02→-1.5 · `execute_and_log(now=)` |
| `head_of_agent` | sim_model_version=`live282_v2_strict` filter |
| `hourly_rd_digest` | med/L3/PF/DD · version filter · +4708 redact |
| `shadow_counterfactual_1h` | -1.5 · Remaining Net · version filter |
| `autonomous_3h_reviewer` | Remaining Net / version align |
| `autonomous_247_loop` | promote = N≥30∧p∧net>0∧L3>0∧PF>1.2（欠落は reject） |
| `unified_ab_metrics` | full scorecard Δ · version filter |
| `evolution_controller` | hardcoded oos_net=+4708 **removed** · `kpi_status=UNVERIFIED_STALE` |

## Verify (post GO 1–6)

- targeted unittest: **47 OK**
- `audit_agent_work`: AUDIT_PASSED
- sentinel `--once`: SENTINEL_ALL_CLEAR
- FIM unauthorized=0 · dryrun/feeder active · tape growing
- experiment_ledger SHA unchanged in verify window（trainer timer による後続 drift は別件・意図的追記なし）

## Governance

GOV: LIVE=OFF · WIRE=NO · ENFORCE=0 · AUTO_APPLY_LIVE=False · Economic_PASS=NO · Go port=NO · feeder/LIVE 非触

## Canonical paths

- `antigravity/quant_pipeline/run_unified_dryrun_platform.py`
- `antigravity/quant_pipeline/liveparity/`
- `antigravity/quant_pipeline/head_of_agent.py`
- `scripts/research/{ml_auto_trainer,unified_critic_sentinel,hourly_rd_digest,shadow_counterfactual_1h,autonomous_3h_reviewer,autonomous_247_loop,unified_ab_metrics}.py`
- `bots/apex_micro/evolution_controller.py`
- tests: `test_decide_strategy_max_hold` · `test_shadow_counterfactual_1h` · `test_autonomous_247_loop` · sentinel/digest/ml trainer
