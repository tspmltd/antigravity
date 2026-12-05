# 路線 B — 既存経路ギャップ表（B0）

**STATUS:** READ-ONLY AUDIT（2026-10-21 21:46 JST · CSR-613）  
**CODE:** 変更なし。フラグ削除なし。LIVE 未再開。  
**採点表:** `docs/ops/tf2bp_route_b_scorecard.md`

分類: ①閉じている · ②未証明 · ③残存リスク

監査対象: `run_peg2b_live_trial.py` · `start-peg2b-live-trial.sh` · `market_feeder_service.py` · soak `_fetch_board` · CSR-588 調査メモ

---

## 経路マップ

| 役割 | いま使うもの |
|------|----------------|
| PEG2-B Trial | `run_peg2b_live_trial.py`（停止中） |
| TF2BP soak | `run_micro_live_soak_csr574.py` → REST `GET /v1/board`（MARKET） |
| 板 feeder | `market_feeder_service.py` **稼働中**（Public WS · 発注なし） |
| 使わない | soak は feeder snapshot を読まない |

物理（21:46 JST）:

| 観測 | 値 |
|------|-----|
| `GO_PEG2B_LIVE_TRIAL.flag` | **残存** · `GO CSR-588c Run-2 first real LIVE` |
| PEG2-B プロセス | 無し |
| market_feeder | PID 3667481 · 発注なし |
| `.env` REAL | false |
| TF2BP GO2 | 無し（CSR-612 失効済み） |

---

## 受入6条件 × 分類

| # | 条件 | 判定 | 根拠 | B段 |
|---|------|------|------|-----|
| 1 | COMPLETED なら ADOPT | **①** | cancel 前後 lookup → `ADOPT_*`。Sandbox で timeout 0 · LIMIT 0 | **閉じた（CSR-614）** |
| 2 | レース後に死なない | **①** | 例外は `E:race_exception` で stop。NameError 注入でも runner 生存 | **閉じた（CSR-614）** |
| 3 | LIMIT は venue_net==0 | **①** | `_post_limit` → `BLOCK_LIMIT_NOT_FLAT` をスタブ証明 | **閉じた（CSR-614）** |
| 4 | oversize 増玉しない | **①** | `executed_size=0.002` で stop · 追加 LIMIT 0 | **閉じた（CSR-614）** |
| 5 | TF2BP 非侵 | **①** | 本監査で strategy / soak SM 未編集。ピン値は 0.55/0.50/tn6_be5 | 以後も差を空に |
| 6 | 0bp を合格にしない | **①** | 本表は Economic PASS を出さない | B4 まで測定のみ |

---

## ③ 残存リスク

| ID | 場所 | 内容 | 層 |
|----|------|------|----|
| RB1 | `data/GO_PEG2B_LIVE_TRIAL.flag` | 588c 旧旗 | **閉じた（CSR-614）** 退避+REVOKED。新旗は `status=ACTIVE` |
| RB2 | PEG2-B stop → auto FLAT | Trial 停止は成行 FLAT。TF2BP の人手 flatten と方針が違う | **隔離（CSR-615）** soak は flatten しない。混ぜない |
| RB3 | soak REST 板 | 2s `GET /v1/board`。feeder は別プロセスで既に WS | **閉じた（CSR-616）** 一次=IPC · REST=退避 |
| RB4 | PEG2-B 単体試験 0 | レース試験 | **閉じた（CSR-614）** `tests/test_peg2b_route_b1_race.py` |
| RB5 | TF2BP soak は MARKET | Maker 純化を soak に入れると路線 A を破る | **閉じた（CSR-615）** taker helper + LIMIT 拒否 |

---

## Gate B0 実務

- 文言 LOCK: 本 CSR
- ギャップ表: 本ファイル
- Gate B1（CSR-614）: Sandbox レース PASS。`tests/test_peg2b_route_b1_race.py` · `docs/ops/tf2bp_route_b1_race.md`。
- Gate B2（CSR-615）: Maker/Taker 隔離 PASS。`docs/ops/tf2bp_route_b2_lanes.md`。
- Gate B3（CSR-616）: soak 一次板=shared_feeder。`docs/ops/tf2bp_route_b3_feeder.md`。
- Gate B4（CSR-617）: コスト観測 PASS。Economic_PASS=NO。`docs/ops/tf2bp_route_b4_cost.md`。
- 路線 B 一本道はここで閉じる。実弾は別トークン。
