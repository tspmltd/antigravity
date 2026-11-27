# CSR-702 — mid_horizon 隔離追試（regime / session+4h）＋ TFL 07:46 RO監査ロック

- ts_jst: 2026-11-27T08:59:00+0900
- event: MID_HORIZON_ISOLATE_SESSION_SWING_AND_TFL_RO_AUDIT
- product: FX_BTC_JPY
- wire: NO
- live: OFF / untouched
- AUTO_APPLY_LIVE: false
- Economic_PASS: NO
- Step3_dryrun_canary: **NO-GO**（引き続き dual_stable=0）
- operator_go: YES（CSR / FIX.me / MEM / GIT 正本化）

## Summary

CSR-701 の後続として、本番台帳・dryrun・TFL に非接触の隔離探索を 2 本追加し、いずれも **dual_stable=0** を確認した。加えて今朝の本番 `tape_feature_lab` Stage2 追記（L623–L630）を読み取り専用で監査し、**PASS / CANDIDATE_PROMOTED_FOR_REVIEW なし**・`peak_rss_mb≈1601.7` を記録する。Step3 キャナリー接続はしない。

## A — HTF regime filter dual_stable（隔離）

| Item | Value |
| :--- | :--- |
| Script | `scripts/research/mid_horizon_lab/regime_filter_dual_stable.py` |
| Out | `data/mm_research/mid_horizon_lab/regime_filter_dual_stable_report.json` |
| mtime | 2026-11-26 22:10 JST |
| Base | TrendBO 近傍 8 本 × HTF ER/ATR グリッド → **n_regime_grid=288** |
| Cost / gap | −3.0bp RT · `gap_action=skip` · 単一ポジ · 因果 IS/OOS |
| **n_dual_stable** | **0** |
| is_side_stable / IS N≥20∧med>0 | 0 / 2 |

診断（正本）: IS は高 ER 帯でも中央値が負（ER≥0.35 med≈−37bp）。OOS では同フィルターが改善するが、前半レジーム自体が順張り不利。緩和グリッドでも dual_stable 未達。最良近傍 Fast3h ER0.2×ATR0.8 は IS med≈+5 / PF≈1.22 だが **L3≈−273**。

## B — JST 時間帯固定 ＋ 4h 長期スイング（隔離）

| Item | Value |
| :--- | :--- |
| Script | `scripts/research/mid_horizon_lab/session_and_swing_explore.py` |
| Out | `data/mm_research/mid_horizon_lab/session_swing_report.json` |
| mtime | 2026-11-27 07:49 JST |
| Cost / gap | −3.0bp RT · skip · 単一ポジ · `train_max < test_min` |
| elapsed | ≈7.1s |
| GOV | WIRE=NO · ENFORCE=0 · LIVE=OFF · AUTO_APPLY_LIVE=False |

### 軸A — Session / Fixed-Time Entry

- 候補 **400**（毎時 JST × long/short × hold 30/60/120/240m × 全日/平日）
- ゲート: IS∧OOS `N≥20 ∧ med>0 ∧ L3>0 ∧ PF>1.2` ∧ OOS `p_pnl<0.05`
- **`n_dual_stable = 0`**

上位1件 `session_0000_short_h120_all` · corr_vs_meanrev=**−0.367**（失敗理由: **IS L3≈−77 ≤ 0**）

| Split | N | WR | median_bp | L3 | PF | maxDD | sum_bp | p_pnl |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| IS | 23 | 0.609 | +3.67 | **−76.8** | 2.04 | −134.8 | +280.3 | 0.164 |
| OOS | 25 | 0.640 | +16.13 | +719.9 | 4.91 | −121.3 | +1573.4 | **0.0083** |

傾向: OOS で 00:00 / 09:00 / 23:00 short が強いが、IS は L3 または med/PF で落ちる。

### 軸B — 4h 長期スイング（保有 12h/24h/48h）

- 候補 **72**（trend pullback / extreme revert）
- N は水増しなし。いずれも **N≪30** · dual なし

上位1件 `swing4h_trend_pb_es20_ef5_pb0.8_tr3.0_h12` · corr=**−0.111**

| Split | N | WR | median_bp | L3 | PF | maxDD | sum_bp | p_pnl |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| IS | 13 | 0.538 | +48.4 | −675.2 | 0.48 | −615.7 | −451.8 | 0.789 |
| OOS | 15 | 0.667 | +29.1 | −186.7 | 1.63 | −308.1 | +428.3 | 0.238 |

## C — 読み取り専用: 今朝 TFL Stage2（L623–L630）

本番 `agy-tape-feature-lab` が 07:46–07:50 に `experiment_ledger.jsonl` へ TF_ 行を追記（隔離スクリプト起因ではない）。

| L | verdict | hypothesis（要約） |
| ---: | :--- | :--- |
| 623 | **FAIL** | overheat_stall_rev_1200 taker_entry_maker_exit |
| 624–626 | NEED_MORE_DATA | overheat_stall_rev_short_1200 maker_* |
| 627 | **FAIL** | overheat_stall_rev_short_1200 taker_entry_maker_exit |
| 628–630 | NEED_MORE_DATA | auto_flow_imb_10s_lt__rsi_gt_signed_cdA_1200 maker_* |

- **PASS = 0** · 相対最良は L628（OOS med≈+10.7 / L3≈+29 / PF≈1.88 / N=27 / p≈0.089 → NEED_MORE）
- `promotions_pending.json` **不在**
- `auto_specs.jsonl`: n=40 · active=20 / rejected=20 · **全件 `promotion_state=""`**
- Stage2 scorecard `20261127_071427`: **n_passed=0** · auto_lifecycle `promoted=0`
- **`CANDIDATE_PROMOTED_FOR_REVIEW` 未発生**
- **`peak_rss_mb = 1601.70`**（stage1/stage2 同一）

## Governance / verification

```
隔離スクリプト → ledger / dryrun / systemd / TFL 非接触（出力は mid_horizon_lab 配下 JSON のみ）
agy-unified-dryrun / agy-market-feeder → active（無停止）
Economic_PASS=NO · Step3 = NO-GO
```

GOV: LIVE=OFF · WIRE=NO · ENFORCE=0 · AUTO_APPLY_LIVE=False · Economic_PASS=NO

## Canonical paths

- `scripts/research/mid_horizon_lab/{regime_filter_dual_stable,session_and_swing_explore}.py`
- `data/mm_research/mid_horizon_lab/{regime_filter_dual_stable_report,session_swing_report}.json`
- `data/mm_research/tape_feature_lab/stage{1,2}_scorecard_20261127_071427.json`
- FIX.me CSR-702 · MEM §200
