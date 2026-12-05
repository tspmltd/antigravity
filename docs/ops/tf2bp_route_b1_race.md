# 路線 B1 — PEG2-B レース（Sandbox）

**STATUS:** LOCK（2026-10-21 21:50 JST · CSR-614 · Gate B1 PASS）  
**SCOPE:** cancel vs COMPLETED の ADOPT。死なない。増玉 0。  
**LIVE:** PEG2-B Trial 未再開。TF2BP 非触。

## 証明

正本: `tests/test_peg2b_route_b1_race.py` · 5 tests OK

| # | 注入 | 結果 |
|---|------|------|
| 1 | PRE_CANCEL COMPLETED | ADOPT · timeout 0 · LIMIT 0 |
| 1b | cancel 後 COMPLETED | `ADOPT_POST_CANCEL_*` · timeout 0 · LIMIT 0 |
| 2 | adopt 中 NameError(`exe_sz`) | `E:race_exception:NameError` · プロセス生存 · LIMIT 0 |
| 3 | venue 0.001 で LIMIT | `BLOCK_LIMIT_NOT_FLAT` · send 0 |
| 4 | executed_size 0.002 | oversize stop · 追加 LIMIT 0 |

本番: `_timeout_cancel_and_reconcile` が例外を飲み、`request_stop` して死なない。

## 統治

- 旧 `GO_PEG2B_LIVE_TRIAL.flag`（588c）を退避+REVOKED
- 新旗は `status=ACTIVE` 必須
- REAL start は旗無しで REFUSE（証明済み）

## 次

B2 Maker 隔離。着手は GO 後。PEG2-B LIVE 再開は別トークン。0bp は見ない。
