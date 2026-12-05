# MS1 入口シグナル全書き出し（BT前正本）

**Status:** LOCK for 9-cell BT · 2026-11-12  
**Scope:** BUY ONLY / BUYSELL / SELL ONLY 入口選別に使える計測器の完全リスト  
**非対象:** Economic_PASS · ゲート即変更 · LIVE配線

---

## 使い方

- BTの特徴セット S1/S2/S3 はこの一覧から選ぶ。
- 結果ものさしは **mk*** / **ae*** / **rt_pnl**（D群）であり、選別特徴（A–C,F）と混ぜない。
- IDは安定参照用（削除しない · 追加は末尾）。

---

## A. 板エンジン `WOBIDirectionalEngine3`（状態）

| ID | 名前 | 定義要約 |
|--|--|--|
| A01 | wobi | 深さ重み板偏り |
| A02 | norm_disloc / micro_dev_bp | ミクロ価格乖離 |
| A03 | raw_directional_score | α·wobi+β·disloc+γ·(cp_ask−cp_bid) |
| A04 | z_score | raw_score rolling z |
| A05 | d_wobi_dt | wobi 時間微分 |
| A06 | d_mdev_dt | micro_dev 時間微分 |
| A07 | recent_ofi | tip OFI 直近〜2s 累積 |
| A08 | ask_wall_vol | ask 壁厚 |
| A09 | ask_depletion_vel | ask 減速度 (/s) |
| A10 | cancel_bid | bid側レベル減少圧 |
| A11 | cancel_ask | ask側レベル減少圧 |
| A12 | best_bid | tip bid |
| A13 | best_ask | tip ask |
| A14 | mid | (bid+ask)/2 または board mid |
| A15 | best_bid_size | tip bid size |
| A16 | best_ask_size | tip ask size |
| A17 | spread_bp | (ask−bid)/bid · 1e4 |
| A18 | cancel_spread | cancel_ask − cancel_bid |

**小計 A: 18**

---

## B. Feeder / snap フロー（状態）

正本: `feeder_board_source` / `ingestion.process_board_data`

| ID | 名前 | 定義要約 |
|--|--|--|
| B01 | taker_volume_bid | 区間テイカー買い数量 |
| B02 | taker_volume_ask | 区間テイカー売り数量 |
| B03 | taker_delta | B01−B02（買い優勢がプラス） |
| B04 | taker_aggressiveness | tip 攻撃度合成 |
| B05 | cancel_rate | 板変化に占める cancel 比率 |
| B06 | refill_rate | 板変化に占める refill 比率 |
| B07 | last_buy_price | 直近買い約定値 |
| B08 | last_sell_price | 直近売り約定値 |
| B09 | latency_ms | board age / ingest latency |
| B10 | board_wall_ms | 板時刻 |
| B11 | bid_depth_1 | L1 bid 厚（parquet列） |
| B12 | ask_depth_1 | L1 ask 厚 |
| B13 | total_bid_depth | bid合計厚 |
| B14 | total_ask_depth | ask合計厚 |
| B15 | imbalance | (bid−ask)/(bid+ask) 厚み |
| B16 | micro_price | サイズ加重ミクロ価格 |

**小計 B: 16**

---

## C. 配置・キュー（POST/FILL）

| ID | 名前 | 定義要約 |
|--|--|--|
| C01 | wall_anchor_tag | `calculate_optimal_order_price` 説明タグ |
| C02 | entry_px | 発注/仮想刺さり価格 |
| C03 | dist_to_bid_bp | (entry−best_bid)/mid · 1e4（BUY） |
| C04 | dist_to_ask_bp | (best_ask−entry)/mid · 1e4（SELL） |
| C05 | post_ofi | POST時点 ofi |
| C06 | post_wobi | POST時点 wobi |
| C07 | post_spread_bp | POST時点 spread |
| C08 | fill_ofi | FILL時点 ofi |
| C09 | fill_wobi | FILL時点 wobi |
| C10 | fill_spread_bp | FILL時点 spread |
| C11 | d_ofi | fill_ofi − post_ofi |
| C12 | d_wobi | fill_wobi − post_wobi |
| C13 | queue_wait_s | POST→FILL秒 |
| C14 | shadow_pulled | resting ofi逆転の仮想pull有無 |
| C15 | shadow_pull_ofi | pull時 ofi |
| C16 | shadow_pull_wait_s | POST→shadow秒 |
| C17 | post_adverse_score | queue kit任意スコア |
| C18 | gate_tag | entry_gate reason 文字列 |

**小計 C: 18**

---

## D. 結果時計（合否ものさし · 選別に使わない）

| ID | 名前 | 定義要約 |
|--|--|--|
| D01 | mk100 | FILL後100ms mid markout bp |
| D02 | mk500 | 500ms |
| D03 | mk1s | **1s（主EV）** |
| D04 | mk3s | 3s |
| D05 | ae_100ms | AdverseExcursion 100ms |
| D06 | ae_500ms | 500ms |
| D07 | ae_1s | 1s |
| D08 | ae_3s | 3s |
| D09 | ae_10s | 10s |
| D10 | ae_30s | 30s |
| D11 | mae_bp | 最大逆行 |
| D12 | mfe_bp | 最大順行 |
| D13 | hit_order | mfe5 vs mae4 先達 |
| D14 | t_mfe5_s | +5bp到達秒 |
| D15 | t_mae4_s | −4bp到達秒 |
| D16 | rt_pnl_bp | 往復実現（出口込み·副） |
| D17 | rt_hold_s | 往復保有秒 |

**小計 D: 17**

---

## E. 政策タグ・閾値定数（切り分け）

| ID | 名前 | 定義要約 |
|--|--|--|
| E01 | FAVORABLE_WOBI | 0.20 |
| E02 | FAVORABLE_Z | −0.20 |
| E03 | FAVORABLE_MDEV | −0.30 |
| E04 | FAVORABLE_DWOBI | −0.02 |
| E05 | FAVORABLE_OFI | 0.0（strict >） |
| E06 | DEPLETION_VEL | 0.25 |
| E07 | INVERT_WOBI | −0.35 |
| E08 | INVERT_OFI | −0.15 |
| E09 | tag_WOBI3_FAVORABLE | gate通過タグ |
| E10 | tag_QUEUE_DEPLETION_BREAKOUT | depletion通過タグ |
| E11 | tag_ADVERSE_FLOW | gate拒否タグ群 |
| E12 | edge_invert | decide pull 条件 |
| E13 | live_long_ev | 保有 soft EV（EXIT側） |
| E14 | live_long_ev_hold | 保有 hard EV（EXIT側） |

**小計 E: 14**

---

## F. 派生・符号付き（方向BT用）

| ID | 名前 | 定義要約 |
|--|--|--|
| F01 | side_sign | BUY=+1 / SELL=−1 |
| F02 | ofi_aligned | recent_ofi · side_sign > 0 |
| F03 | wobi_aligned | wobi · side_sign ≥ 0.20 |
| F04 | taker_delta_aligned | taker_delta · side_sign > 0 |
| F05 | depletion_aligned | BUY: ask_depletion_vel / SELL: bid側対称proxy |
| F06 | mk1s_signed | mk1s（既に side 方向で定義） |

**小計 F: 6**

---

## G. 明示除外（入口に使わない）

| ID | 名前 | 理由 |
|--|--|--|
| X01 | VENUE_FLAT偽FILL | 計測汚染 |
| X02 | rt_pnlを入口合格に単独使用 | 出口テール混入 |
| X03 | TF pred_rate / TRQ | 別戦略·CLOSE済探索 |
| X04 | UMM kill_cell / SoftAdv | 別レーン |
| X05 | Adverse KILL ENFORCE | WIRE別系統 |

**除外 G: 5（参考·BT特徴に入れない）**

---

## 合計

| 群 | 個数 |
|--|--|
| A エンジン | 18 |
| B feederフロー | 16 |
| C キュー配置 | 18 |
| D 結果時計 | 17 |
| E 政策タグ | 14 |
| F 方向派生 | 6 |
| **選別+結果 合計 (A–F)** | **89** |
| G 除外（非特徴） | 5 |

※「約100」は A–F の 89 + 将来追加枠。BTは全組合せ探索せず、下記9セルのみ。

---

## 9セルBT（方向×セット）

### 方向 D

- D1 BUY ONLY
- D2 BUYSELL 両方向
- D3 SELL ONLY

### 特徴セット S（発火条件 · 固定ピン）

- **S1 ofi核:** `ofi_aligned`（F02）
- **S2 現行ゲート相当:** `ofi_aligned ∧ wobi_aligned`（F02∧F03）· z/mdev/dwobi は現行どおり副条件として S2b に含めない（本BTは核心のみ）
- **S3 ofi+フロー:** S1 ∧ `taker_delta_aligned` ∧ `refill_rate ≥ 0.10` ∧ `cancel_rate ≤ 0.55`

### ものさし

- 主: **D03 mk1s**（仮想刺さり= BUY@bid / SELL@ask の maker仮定、または mid±0）
- 副: D02 mk500 · D04 mk3s
- n&lt;20 → UNJUDGED

### データ

- 優先: ローカル `data/market_feeder/raw/date=*` + `executions.jsonl`
- 補助: `orderbook_micro` parquet（B群揃い · A群は再計算）
- GCS: `gs://bf-hft-trading-logs/archives/market_feeder_raw/`（CLI未整備時はローカルで開始）
