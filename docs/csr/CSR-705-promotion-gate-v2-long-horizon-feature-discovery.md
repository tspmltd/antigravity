# CSR-705 — Promotion Gate v2 · Long-Horizon TF · Feature Discovery v2（全NO-GO）

- ts_jst: 2026-12-03T16:36:00+0900
- event: PROMOTION_GATE_V2_LONG_HORIZON_FEATURE_DISCOVERY_LOCK
- product: FX_BTC_JPY / BTC_JPY_GMO_OHLCV
- AUTO_APPLY_LIVE: false
- Economic_PASS: NO
- operator_go: READ-ONLY research + governance lock（LIVE×3 非起動）

## Summary

Promotion Gate v2 を監査・Critic・247 loop に配線し、その後の Track A 長期検証と Feature Discovery 初回実行を事実ロックする。**いずれも `VERIFIED_PASS_V2` 未達（gate_pass=0）**。24/7 discovery timer は作成・有効化しない。

1. **Promotion Gate v2**: Honest exec × Train/OOS PF × WF≥4/5 × 3×3 plateau × oos_net_bp>0 × multiple-testing。共通実装 `governance_v2_gates.py`。台帳 `PASS` は v2 未達なら `REJECTED_BY_CRITIC` / 旧 `LEGACY_PRE_HONEST` 隔離。`active_shadow_rules` 昇格は Critic 追試済 `VERIFIED_PASS_V2` のみ。
2. **Long-Horizon TF（1–2y GMO BTC/JPY 15m/30m）**: F1/F2/F3 集中グリッド trials=75 · `HONEST_TAKER` · **NO-GO（0/75）**。
3. **Feature Discovery Agent v2**: 153.5h tape · Stage0=26 · Top5 orthogonal · Stage2 `HYBRID_TAKER_MAKER` trials=125 · **NO-GO（0/125）**。timer=NO。

## Artifacts（code / docs）

| Item | Path |
| :--- | :--- |
| Gate v2 core | `scripts/research/governance_v2_gates.py` |
| Auditor Gate e | `scripts/research/audit_agent_work.py` |
| Critic / 247 | `scripts/research/unified_critic_sentinel.py` · `autonomous_247_loop.py` |
| Spec / rules | `docs/AGY_STRICT_GOVERNANCE_SPEC.md` · `.cursor/rules/00_agy_strict_governance.mdc` · `01_agy_anti_structural_inflation.mdc` · `docs/AGY_ANTI_STRUCTURAL_INFLATION_DIRECTIVE.md` |
| Deep vol MM BT | `scripts/research/deep_vol_mm_v2_bt.py` |
| Mid-horizon TF BT | `scripts/research/mid_horizon_tf_v2_bt.py` |
| Long OHLCV fetch | `scripts/research/fetch_long_ohlcv_btc.py` |
| Long-horizon TF BT | `scripts/research/long_horizon_tf_v2_bt.py` |
| Feature discovery | `scripts/research/v2_feature_discovery_agent.py` |
| Tests | `tests/test_governance_v2_gates.py` |
| Findings | `docs/findings.md` |

## Results（fact）

### Long-horizon OHLCV

| TF | source | pair | rows | span | gaps | n_dup |
| :--- | :--- | :--- | ---: | ---: | ---: | ---: |
| 15m | GMO public klines | BTC/JPY | 69193 | 729.3d | 118 | 0 |
| 30m | GMO public klines | BTC/JPY | 34623 | 729.3d | 104 | 0 |
| 15m ref | Binance public | BTC/USDT | 70080 | 730d | 0 | 0 |

Overlap vs local bitFlyer 15m: n=4629 · ret_corr=0.977 · ratio_med=1.0004  
Cache（gitignore）: `data/mm_research/long_horizon_ohlcv/`

### Long-horizon F1/F2/F3（c_rt=2.5bp · trials=75）

| Fam | best params | Train PF/N | OOS PF/N | WF | plateau | Gate |
| :--- | :--- | ---: | ---: | ---: | :---: | :---: |
| F1 M2/15m | EMA20/60 z=0.0 | 1.036/748 | 0.992/462 | 3/5 | F | FAIL |
| F2 M1/30m | N=28 exit_r=0.35 | 1.032/540 | 0.975/354 | 3/5 | F | FAIL |
| F3 M3/30m | k=3.5 trail=2.0 | 1.010/185 | 1.279/118 | 3/5 | F | FAIL |

**Verdict: NO-GO** · report: `data/research/signal_interaction/long_horizon_tf_v2_bt.{md,json}`（data/ gitignore）

### Feature Discovery v2（153.514h · trials=125）

| Stage | Fact |
| :--- | :--- |
| Stage0 | 26 causal tape features（A volume-clock / B burst / C impact / D size-skew）· no LOB/WOBI |
| Stage1 Top5 | `D_large_vs_small_align_Q85` · `D_large_flow_share_Q85` · `B_burst_z_10_300` · `D_large_taker_streak_Q90` · `A_vc_imb_V12` |
| Stage2 best OOS | `A_vc_imb_V12` PF=1.356 N=44 sum=+149bp · Train PF=0.717 · WF=1/5 · plateau=F · p_adj=1.0 → FAIL |
| gate_pass | **0/125** |
| timer | **NO** |

Report: `data/research/feature_discovery_v2/discovery_report.{md,json}`（data/ gitignore）

## Verification

```
python3 scripts/research/audit_agent_work.py → AUDIT_PASSED (Gates a–f)
Gate e: v2_pass=0 ok=0; legacy_pre_honest_count=122
experiment_ledger.jsonl SHA8 a8331fb4（不変・非追記）
LIVE×3: gapcore-tf-live / agy-tf-brain / agy-runtime100-live = inactive/disabled
agy-market-feeder = active（非停止）
systemd discovery timer = 未作成
```

## Non-touch

`experiment_ledger.jsonl` · feeder / shadow / critic timer · production LIVE code paths · GO_* flags · push

## Governance

GOV: WIRE=NO · ENFORCE=0 · LIVE=OFF · AUTO_APPLY=False · Economic_PASS=NO · ledger非追記 · LIVE×3停止維持

## Canonical paths

- `scripts/research/governance_v2_gates.py`
- `scripts/research/{audit_agent_work,unified_critic_sentinel,autonomous_247_loop}.py`
- `scripts/research/{fetch_long_ohlcv_btc,long_horizon_tf_v2_bt,v2_feature_discovery_agent,deep_vol_mm_v2_bt,mid_horizon_tf_v2_bt}.py`
- `docs/AGY_STRICT_GOVERNANCE_SPEC.md` · `.cursor/rules/00_agy_strict_governance.mdc`
- FIX.me CSR-705 · MEM §203 · `docs/findings.md`
