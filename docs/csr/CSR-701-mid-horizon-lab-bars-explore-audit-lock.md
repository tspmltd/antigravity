# CSR-701 — mid_horizon_lab 長期バー構築 · 無相関探索 · 厳格監査ロック（Step3 NO-GO）

- ts_jst: 2026-11-26T22:04:00+0900
- event: MID_HORIZON_LAB_BARS_EXPLORE_AUDIT_LOCK
- product: FX_BTC_JPY
- wire: NO
- live: OFF / untouched（VR1 LIVE 含む既存稼働は無停止）
- AUTO_APPLY_LIVE: false
- Economic_PASS: NO
- Step3_dryrun_canary: **NO-GO**（dual_stable=0 · vs meanrev |r|≥0.39）
- operator_go: YES（CSR / FIX.me / MEM / GIT 正本化）

## Summary

49日 `executions.jsonl` + ~30日 `orderbook_micro` から 1m/5m/15m/30m/1h/4h 連続バーを構築し、往復 **-3.0bp**・単一ポジ・因果 IS/OOS で 30m〜4h 順張りファミリーを探索した。OOS 単独ゲート通過は **24/608** あるが、**両側安定（IS∧OOS）は 0件**。逆張り基準 `meanrev_bb_ref` との日次相関は合格群すべて **r ∈ [−0.810, −0.395]**（目標 |r|<0.3 未達）。`docs/research/mid_horizon_uncorrelated_strategy_report.md`（21:18）の「56 PASS・艦隊直交」は **非正本**（現行 `exploration_report.json` 21:56 と矛盾）。Step3 キャナリー接続はしない。

## Step1 — bars

| Item | Value |
| :--- | :--- |
| Script | `scripts/research/mid_horizon_lab/build_bars.py` |
| Out | `data/mm_research/mid_horizon_lab/bars_{1m,5m,15m,30m,1h,4h}.parquet` |
| Span | 2026-10-08T13:33 → 2026-11-26T21:26 JST · **49.328 d** |
| Counts | 1m=67681 · 5m=13950 · 15m=4683 · 30m=2342 · 1h=1173 · 4h=295 |
| spread_coverage_1m | 0.3736（古い区間は NaN） |
| gaps_1m | max **761 min**（11-09 03:15→15:56）· ≥5min=57（report: n_ge_5m=80, max≈760） |
| gaps_30m | max **750 min** |
| Runtime | elapsed≈975.8s · peak_rss≈2986.9 MB |
| GOV | WIRE=NO · ENFORCE=0 · LIVE=OFF · nice/ionice · DuckDB threads=1 |

## Step2 — explore

| Item | Value |
| :--- | :--- |
| Script | `scripts/research/mid_horizon_lab/explore_uncorrelated.py` |
| Cost | round-trip **−3.0bp**（entry/exit 各 −1.5） |
| Split | 前半 IS / 後半 OOS · `train_max_ts < test_min_ts` = True |
| Gate | OOS N≥30 ∧ med>0 ∧ L3>0 ∧ PF>1.2 ∧ p_pnl<0.05 |
| Dual gate | IS & OOS both N≥20 ∧ med>0 ∧ L3>0 ∧ PF>1.2 |
| n_candidates | **608** |
| n_oos_pass | **24**（すべて `trend_breakout_atr` / 30m） |
| n_dual_stable | **0** |
| elapsed / RSS | ≈212.3s · peak RSS ≈246 MB（`/usr/bin/time`） |
| Families | donchian_trail · trend_ema_mom · session_window · trend_breakout_atr · meanrev_bb_ref |
| Gap sim | `gap_action=skip` · 命名戦略の gap_bridged_trades=**0** |

### Named scorecards（正本数値）

**TrendBO-3h-Fast** `lb8_ema100_v1.2_atr3.0_mh6` — **OOS_pass=False**（p=0.0808）· corr_vs_meanrev=**−0.7908**

| Split | N | WR | median_bp | L3 | PF | maxDD | sum_bp | p_pnl |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| IS | 50 | 0.400 | −14.62 | −761.0 | 0.73 | −569.8 | −342.8 | 0.789 |
| OOS | 53 | 0.528 | +9.67 | +351.7 | 1.73 | −628.9 | +1329.7 | 0.081 |

**TrendBO-30m-Vol** `lb14_ema50_v1.5_atr2.5_mh12` — OOS_pass=True · dual_stable=False · corr=**−0.4191**

| Split | N | WR | median_bp | L3 | PF | maxDD | sum_bp | p_pnl |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| IS | 38 | 0.421 | −24.45 | −699.4 | 0.85 | −380.2 | −166.1 | 0.645 |
| OOS | 30 | 0.667 | +32.20 | +567.0 | 3.02 | −460.1 | +1640.1 | 0.0276 |

**PASS 上位3**（いずれも IS 赤字 · dual_stable=False）

| Rank | name | corr_vs_meanrev | IS med/L3/PF | OOS N/med/L3/PF/p |
| :--- | :--- | ---: | :--- | :--- |
| 1 | `...lb8_ema100_v1.2_atr2.5_mh24` | −0.458 | −30.6 / −723 / 0.96 | 36 / +22.6 / +825 / 2.96 / 0.017 |
| 2 | `...lb14_ema50_v1.0_atr2.5_mh24` | −0.613 | −34.4 / −976 / 0.68 | 31 / +25.3 / +797 / 3.38 / 0.018 |
| 3 | `...lb14_ema50_v1.0_atr2.5_mh12` | −0.666 | −27.5 / −941 / 0.72 | 36 / +16.8 / +795 / 3.02 / 0.018 |

### Correlation lock（正しい基準）

- 正本相関 = 同一バー上の **`meanrev_bb_ref`（5m BB±2.5σ）日次 PnL** との `corr_vs_meanrev`
- OOS_pass 24件: **|r|<0.3 は 0件**（min −0.810 · max −0.395 · median −0.484）
- MS1/TF2B 旧台帳日次相関は **本ゲートの代替に使わない**（CSR-701 で明示棄却）

## Doc correction

`docs/research/mid_horizon_uncorrelated_strategy_report.md` は探索初期メモ。以下は **無効**:

- 「56 PASS」→ 正本 **24**
- TrendBO-3h-Fast を合格代表扱い → 現行 **OOS_pass=False**
- 「vs MS1/TF2B |r|<0.20 で無相関実証」→ 無相関ゲート正本は **vs meanrev**（未達）

## Governance / verification

```
tests/test_mid_horizon_lab.py → 11 passed
audit_agent_work.py → AUDIT_PASSED
unified_critic_sentinel.py --once → SENTINEL_ALL_CLEAR
experiment_ledger.jsonl → 605 lines · SHA256=74bdf67cff887a9751a996f42a797c13f918d8d6c49dc66b1b400ef1d3067af1（前後不変）
agy-unified-dryrun / agy-market-feeder → active（無停止）
```

GOV: LIVE=OFF · WIRE=NO · ENFORCE=0 · AUTO_APPLY_LIVE=False · Economic_PASS=NO · ledger 非追記 · dryrun/feeder/200ms tape/VR1 無停止

## Canonical paths

- `scripts/research/mid_horizon_lab/{build_bars,explore_uncorrelated,common}.py`
- `tests/test_mid_horizon_lab.py`
- `data/mm_research/mid_horizon_lab/{bars_*.parquet,build_bars_report.json,exploration_report.json}`
- FIX.me CSR-701 · MEM §199
