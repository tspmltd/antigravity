# 路線 B 採点表 — Gate B0 LOCK

**STATUS:** LOCK（2026-10-21 21:46 JST · CSR-613）  
**前提:** 路線 A（CSR-606–612）Gate 4 統治 PASS。TF2BP 事故チェーンは閉じた。  
**SCOPE:** Maker 執行品質。PEG2-B レース、feeder I/O、コスト観測。  
**外:** TF2BP ピン · 無制限 LIVE · DeSeva/SEVA/PRD/CAP · Watchdog 自動 flatten · 経済 PASS  
**SUCCESS:** 下表6行が落ちないこと。コード行数ではない。

## 一本道（LOCKED）

```
B0  統治と採点（LIVE=OFF · 本表LOCK · 既存経路ギャップ監査）※コード禁止
   ↓ Gate B0
B1  PEG2-B レース（cancel vs COMPLETED を ADOPT · 死なない · 増玉0）※Sandbox
   ↓ Gate B1
B2  Maker 経路の隔離（PEG2-B only · TF2BP は taker のまま）
   ↓ Gate B2
B3  feeder I/O 一本化（soak の一次板は shared_feeder。REST は退避）
   ↓ Gate B3
B4  コスト観測（往復 0bp は測定項目。Economic PASS 禁止）
```

実装着手は **次の GO**（B1）。B0 は文言と読み取りだけ。  
TF2BP 再試験は本表と別。トークンは `GO2 TF2BP`。

---

## 受入6条件

| # | 受入条件 | 判定対象 | PASS（観測キー） | FAIL |
|---|---------|----------|------------------|------|
| 1 | timeout→cancel のあと COMPLETED なら ADOPT | PEG2-B 発注後 | `lookup.filled==true` → 監査 `ADOPT_*`。`maker_timeouts` に数えない。その id の直後に新規 LIMIT=0 | ローカル TIMEOUT のまま次 LIMIT。COMPLETED を NO_FILL 扱い |
| 2 | レース後に例外で死なない | 同 | `exe_sz` / NameError 0。runner 生存。state∈{LONG, SAFE_HALT, pending-adopt} | 例外でプロセス死亡。ローカル FLAT のまま orphan |
| 3 | 新規 LIMIT は venue_net==0 のみ | LIMIT 直前 | 最初の取引所 I/O が `get_positions`。`net!=0` なら `BLOCK_LIMIT_NOT_FLAT` · sendchildorder LIMIT=0 | 残玉ありで LIMIT |
| 4 | oversize / 部分超過は増玉しない | adopt 時 | `executed_size>lot` → stop。追加 LIMIT=0。venue を 0.002 に積まない | 二本目 LIMIT で 0.002 |
| 5 | TF2BP 本体を侵さない | 全ソース | `tf2bp_strategy.py` ピン差空（値）。soak/SM/Watchdog Gate 1–4 を Maker 化しない | THR/P2/tn6_be5 変更。TF2BP soak を勝手に LIMIT 化 |
| 6 | 往復 0bp を合格条件にしない | 審査 | コストは記録のみ。`Economic_PASS=NO` のまま B1–B3 を閉じる | 0bp 未達で Maker 接続や LIVE 再開を強行 |

SM 別名: TF2BP 側の `LONG` は本表の ADOPT 成功と同義でよい。PEG2-B は自前 runner。

---

## 原則

- 一本道。4テーマ同時パッチはしない
- PEG2-B LIVE Trial 再開は Gate B1 後 + 明示トークン（`GO` 単体では開かない）
- `GO_PEG2B_LIVE_TRIAL.flag` の旧旗は失効扱い（B0 では消さない）
- shared_feeder は板の正本候補。発注はしない
- `.env` `ENABLE_REAL_TRADING=false` 維持

## Gate

| Gate | 意味 |
|------|------|
| **Gate B0** | 本表 LOCK + ギャップ表。通過（CSR-613） |
| **Gate B1** | レース PASS（CSR-614 · Sandbox）: ADOPT · NameError で非死亡 · LIMIT は venue_net==0 · 増玉0 |
| **Gate B2** | 隔離 PASS（CSR-615）: soak=MARKET · PEG2-B=LIMIT 入口 · 同時稼働 REFUSE |
| **Gate B3** | feeder PASS（CSR-616）: soak 一次板=shared_feeder · REST は退避 · 429 halt は REST のみ |
| **Gate B4** | 観測 PASS（CSR-617）: taker 往復≈1.45bp を記録。0bp ではない。Economic_PASS=NO |
