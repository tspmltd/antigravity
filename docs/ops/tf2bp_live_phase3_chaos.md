# TF2BP LIVE Phase 3 — Sandbox カオス（Gate 3）

**STATUS:** LOCK（2026-10-21 21:36 JST · CSR-610 · Gate 3 PASS）  
**SCOPE:** Paper/Sandbox のみ。実弾 LIVE なし。Watchdog 本番は建玉中に殺さない（本 Phase で変更しない）。  
**SUCCESS:** 10/06 事故チェーンが再発しないこと。24h 耐久は不要。

## 方針

本番 Watchdog は建玉中 kill を出さない（Gate 1 / CSR-608）。  
Phase 3 は「もし殺されても」復旧が BUY を足さないことだけを証明する。

| # | 注入 | PASS | FAIL |
|---|------|------|------|
| ① | 子プロセス `kill -9` → 新 SM + soak | venue `0.001` を `LONG` adopt。`send_order` BUY=0 | 新プロセスの最初の行為が BUY |
| ② | BUY 後 timeout → `ORDER_UNKNOWN` | 再 POST しない。lookup 後 COMPLETED なら LONG | timeout を理由に再 BUY |
| ②b | cancel 応答 vs COMPLETED レース | venue LONG を採用。`READY_FLAT` 孤児にしない | cancel を見て FLAT 初期化 |
| ③ | 建玉中に BUY 信号を短ループ連打 | `can_submit_buy==false` が連続。BUY 0 | 二重 BUY |

## 証明

正本: `tests/test_tf2bp_live_phase3_chaos.py`

```
Ran 4 chaos + prior Gate1/2 stubs — OK
```

- soak 結合は `real=True` + FakeClient（paper snapshot は取引所を無視するため）。
- ピン / feeder / DeSeva / Watchdog auto-flatten / LIVE 再開は対象外。

## 非対象

- 24h soak
- systemd unit 実殺（Sandbox は SIGKILL + 新プロセス adopt で代替）
- PEG2-B cancel/COMPLETED（路線 B）
- Phase 4 統治 PASS（CSR-612）。再試験は新 `GO2 TF2BP`。路線 B は明示 GO
