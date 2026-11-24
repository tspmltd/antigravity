# CSR-700 — tape_feature_lab features + Stage2 qh60/TP8/SL-20 · first OOS PASS

- ts_jst: 2026-11-25T08:06:00+0900
- event: TAPE_FEATURE_LAB_FEATURE_WAVE_STAGE2_PASS
- product: FX_BTC_JPY
- wire: NO
- live: OFF / untouched
- AUTO_APPLY_LIVE: false
- Economic_PASS: NO
- operator_go: YES (feature GOs + Stage2 calibration + proverb GO + docs/GIT)

## Summary

After CSR-699 scaffolding, expand causal event/setup feature plugins and lock Stage2 execution defaults to the 72h sensitivity winner (`QUOTE_HOLD_S=60`, `TP_BP=+8`, `SL_BP=-20`). First Stage2 OOS PASS recorded for `regime_flow_1s@600` under `maker_patient`. No LIVE promote / elite injection / ledger dry-run append.

## Feature waves

| Plugin | Keys (lock) |
| :--- | :--- |
| event families | `flow_burst_*`, `breakout_flow_*`, `regime_flow_*`, `book_sweep_*` (+ horizons 600/900) |
| `experience_setups` | `taker_trend_10s`, `taker_trend_10s_sp2`, `first_pullback_1m`, `bar_breakdown_1m`, `volume_dryup_bounce` |
| `trend_pullback_v2` | relaxed taker_trend / surge_pullback / flow_accel / spread_heal |
| `kansan_asymmetric` | `kansan_no_short_trend`, `taker_trend_10s_vr20_imb85_{long,short}` · **`quiet_drift_long` retired** (0/48 user_gate) |
| `proverb_setups` | `squeeze_breakout_{5m,15m}`, `er_filtered_flow_{long,sym}`, `high_base_reaccel_long`, `overheat_stall_rev` |

All plugins: causal past windows only · idle=0.0 · cooldown≥60s · no `fwd_` leak names.

## Stage2 execution lock

| Item | Value |
| :--- | :--- |
| Profiles | `maker_patient`, `taker_entry_maker_exit` |
| Defaults | `QUOTE_HOLD_S=60.0`, `TP_BP=+8.0`, `SL_BP=-20.0` |
| Simulator | HonestPaperBook(strict_own_size=True) + ToxicFillBias |
| Force cross | SL / hard horizon / EOD only · **FORCE_CROSS=-1.5bp** · TP never force-cross |
| Scorecard | IS+OOS: N, WR, median_bp, L3, PF, maxDD, sum_bp · `p_pnl` · `exit_reason_*` · `OOS_pass` |
| Cap | `MAX_STAGE2_HYPS=6` |
| `--dry-run` | never append `experiment_ledger.jsonl` |

## 72h dry-run evidence (`run_id=20261124_230743`)

| Metric | Value |
| :--- | :--- |
| n_rows | 1,294,885 |
| n_features | 57 |
| Stage1 n_passed | 3 (`overheat_stall_rev@900`, `regime_flow_1s@600`, `taker_trend_10s_sp2@900`) |
| Stage2 n_passed | **1** |
| PASS hyp | `TF_20261124_regime_flow_1s_600_maker_patient` |
| PASS OOS | N=39 · WR=0.615 · med=+11.21 · L3=+145.15 · PF=2.182 · maxDD=-46.37 · sum=+348.21 · p_pnl=0.028 |
| wall / RSS | 9:18 · peak RSS ≈ 1,335,428 KB |
| ledger | SHA unchanged · `write_ledger=False` |
| ops | `agy-unified-dryrun` / `agy-market-feeder` remained active |

Note: `overheat_stall_rev` Stage1 OOS was strong (med=+11.74 · L3=+1400 · PF=1.94) but Stage2 maker/taker failed L3 or p-gate under strict fills.

## Governance

GOV: LIVE=OFF · WIRE=NO · ENFORCE=0 · AUTO_APPLY_LIVE=False · Economic_PASS=NO · DISABLE_STRATEGY_FACTORY=1 · MAX_ARENA_SLOTS=0 · dryrun/feeder/200ms tape **not** stopped · no elite-lane injection

## Canonical paths

- `scripts/research/tape_feature_lab/`
- `deploy/agy-tape-feature-lab.{service,timer}`
- `docs/research_backlog.md` (`## Queue`)
- `data/mm_research/tape_feature_lab/stage{1,2}_scorecard_20261124_230743.json`
- FIX.me CSR-700 · MEM §198
