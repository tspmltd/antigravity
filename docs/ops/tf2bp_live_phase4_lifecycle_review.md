# TF2BP LIVE Phase 4 — 執行ライフサイクル審査

**STATUS:** LOCK（2026-10-21 21:44 JST · CSR-612 · **Gate 4 PASS（統治）**）  
**前段:** CSR-611 = Review HOLD（21:40）。本 GO は HOLD 閉じのみ。  
**LIVE:** 未再開。`.env` `ENABLE_REAL_TRADING=false`。  
**SCOPE:** 未承認発注を物理的に不可にする。PnL / 経済 PASS / 路線 B は見ない。

## 判定

| 項目 | 判定 | 意味 |
|------|------|------|
| 受入6条件（事故チェーン） | **PASS** | Gate 1–3。変更なし |
| Review Board 統治 | **PASS** | 旧 GO2 失効 · プロセス LIVE ピン解除 · REAL は 1..20 + ACTIVE GO2 |
| G1 / G2 / G3（経済） | **N/A** | 見ない |
| 0.001 × 20 再試験 | **未実施** | CSR-618: 20×5 プロトコル LOCK。セット1は `GO2 TF2BP` |
| 路線 B | **未開** | この GO では開かない |

**Gate 4 = PASS（統治）。再試験許可ではない。**

---

## CSR-612 で閉じた穴

| 操作 | 結果 |
|------|------|
| `data/GO2_TF2BP.flag`（2026-10-05） | 退避 `data/GO2_TF2BP.flag.expired-20261005-csr581` |
| 失効記録 | `data/GO2_TF2BP.REVOKED` |
| `data/tf2bp-live.env` | `ENABLE_REAL_TRADING=false` · `CONFIRM_GO2=REVOKED` |
| `data/TF2BP_LIVE_STOP.flag` | **残す**（10/07）。消さない |
| `.env` | 非触 · `false` |

新 GO2 は `status=ACTIVE` 行が無いと無効。旧旗を戻しても通らない。

## 起動ゲート（REAL）

全部必要:

1. `GO2_TF2BP.flag` が存在し `status=ACTIVE`
2. シェル `CONFIRM_GO2=TF2BP`
3. プロセス `ENABLE_REAL_TRADING=true`（`.env` に書かない）
4. `--confirm-go MICRO574`
5. `MAX_TRADES` ∈ 1..20（0=無制限は paper のみ）
6. `TF2BP_LIVE_STOP.flag` が無い

## 証明（2026-10-21 21:43 JST）

| 注入 | 結果 |
|------|------|
| systemd wrapper（STOP 残） | `REFUSE: STOP flag` · exit 0 |
| `start.sh DRY_RUN=0` + 旧鍵 | `REFUSE: STOP flag` · exit 2 |
| `start.sh MAX_TRADES=0` REAL | `REFUSE: REAL MAX_TRADES must be 1..20` · exit 2 |
| soak `--real --max-trades 0` | `REFUSE: --real requires --max-trades 1..20` · exit 2 |
| soak プロセス | 無し |
| unit | inactive |
| Gate 1–3 スタブ | 13 tests OK |

## 再試験を開く条件（まだ開かない）

明示トークン **`GO2 TF2BP`** が来て、オペレータが:

1. 新 `data/GO2_TF2BP.flag` を `status=ACTIVE` 付きで置く  
2. `tf2bp-live.env` をその回だけ作り直す  
3. STOP を外す  
4. systemd または `MAX_TRADES=20` で起動  

成功 = 誤FLAT→BUY→`-205` 嵐が 0。PnL は見ない。

## やらないこと

Taker 廃止 · PEG · 往復 0bp · 経済 PASS · 無制限 LIVE · DeSeva/PRD/CAP を LIVE へ · Watchdog 自動 flatten · 路線 B · `.env` 反転
