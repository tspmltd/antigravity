# CSR-706 — M1 P1 三原則（STAGED/WIRE=NO）＋ gapcore OMS 棚卸し

- ts_jst: 2026-12-04T22:39:00+0900
- event: M1_P1_THREE_PRINCIPLES_STAGED_AND_GAPCORE_OMS_INVENTORY
- product: FX_BTC_JPY
- AUTO_APPLY_LIVE: false
- Economic_PASS: NO
- operator_go: YES（CSR / FIX.me / MEM / GIT 正本化）

## Summary

M1 LIVE 試行で発生した target=0 / level-trigger 過回転 / 緊急フラットの後、**WIRE=YES 禁止**のまま三原則をコード化し、`GO_M1_LIVE.flag=STAGED`（`wire=NO` · `live=OFF`）で固定。併せて将来の単一エンジン（Stateless Python Signal → Go OMS）向けに `gapcore-platform` を **READ-ONLY** 棚卸しした。

### A. M1 三原則（実装 · LIVE 非武装）

1. **Edge-trigger**: 決済後は `need_signal_dark` で再入場を禁止し、信号エッジ復帰までダーク（level 連続発火による churn 遮断）。
2. **1s bar sync**: UDS intent は 1s バー確定時のみ送信（Shadow の `int(signal_ts)` ロールと揃える）。市場 tip は `FeederIpcClient(/tmp/agy_feeder_live.sock)`。
3. **Non-cross**: LIVE 経路のみ post-only（`BUY < best_ask` · `SELL > best_bid`）。Go bridge 側 `clampPassiveLimitTicks` + Python `lane_b` live-only pullback。

### B. 緊急停止（事実）

- `GO_M1_LIVE.flag`: `status=STAGED` · `wire=NO` · `live=OFF` · `strategy=M1_P1_ONLY` · `note=EMERGENCY_STOP_FLATTEN_20261204_175016` · `stopped_jst=2026-12-04T17:50:16+0900`
- `confirm_go_required=M1_P1_ONLY` · `auto_apply_live=false` · `lot_btc=0.001` · `daily_loss_limit_jpy=300.0`
- LIVE×3 / m1-live: **inactive/disabled**（本 CSR 時点で再武装なし）

### C. gapcore-platform READ-ONLY 棚卸し（再発明防止）

| Component | Status | 正本アンカー |
| :--- | :---: | :--- |
| OMS `RequiredQty=T−A−P` | IMPLEMENTED | `internal/positionmgr/types.go:67-70` |
| 注文 SM submit→working→cancel | IMPLEMENTED | `internal/ordermgr/order.go` · `FillGap` `driver.go` |
| PEG 価格（`PEGPassive` 等） | IMPLEMENTED | `internal/ordermgr/peg.go`（独立 pkg 名 `peg` なし） |
| `PaperVenue` 仮想約定 | IMPLEMENTED | `internal/omsadapter/paper_venue.go` |
| adverse wall/pull/kill | IMPLEMENTED | `internal/ordermgr/adverse_*` |
| 名前付き `orbs` pkg | MISSING | 板模倣は `PaperVenue` |
| `cancel_spike`（M1 tip） | Python 主体 | `scripts/portfolio_runtime/features_incremental.py` |
| Shadow/Live 同一ホットパス | IMPLEMENTED | `internal/liveapp.Run` ← `shadow-runner` / `live-bot` |
| `m1-live-bridge` | PARTIAL | OMS 共用だが **liveapp 外の並行 main** |

**統合結論**: 単一エンジン再利用核 = `positionmgr`+`ordermgr`+`omsadapter`+`liveconfig`+`liveapp.Run`。M1 は現状 bridge フォーク。WIRE=YES 前に Shadow 1:1（WIRE=NO dry-run）必須。

## Artifacts

| Item | Path | SHA8 |
| :--- | :--- | :--- |
| Signal | `scripts/live/m1_gapcore_signal.py` | `3d21a5d9` |
| Lane B / edge+non-cross | `scripts/portfolio_runtime/lane_b_maker.py` | `518878b8` |
| Go bridge | `gapcore-platform/cmd/m1-live-bridge/main.go` | `6b66bba5` |
| Start helper | `scripts/live/start_m1_gapcore_live.sh` | — |
| Tests | `tests/test_m1_gapcore_live_bridge.py` · `tests/test_lane_b_p1_p2_parity.py` | **20 passed**（2026-12-04） |
| Flag | `data/GO_M1_LIVE.flag` | STAGED（非コミット対象） |

## Governance（fact）

| Key | Value |
| :--- | :--- |
| WIRE | NO |
| LIVE | OFF |
| ENFORCE | 0 |
| AUTO_APPLY_LIVE | false |
| Economic_PASS | NO |
| experiment_ledger | 非追記 · SHA8 `a8331fb4` |
| agy-runtime100-shadow | active（無停止） |
| agy-market-feeder | active（無停止） |
| LIVE×3 / m1-live | inactive/disabled |

## Next（明示 GO 待ち · 本 CSR では未実施）

1. WIRE=NO Shadow/dry-run で P1 の 1:1 パリティ確認  
2. 合格後のみ `GO_M1_LIVE` ACTIVE + `wire=YES`（別 CSR）  
3. 長期: M1 bridge → `liveapp`+共通 UDS への一本化（orbs 契約=PaperVenue）

## 正本リンク

- FIX.me CSR-706 · MEM §204
