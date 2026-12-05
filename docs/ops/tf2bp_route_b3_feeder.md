# 路線 B3 — soak 一次板 = shared_feeder

**STATUS:** LOCK（2026-10-21 21:55 JST · CSR-616 · Gate B3 PASS）  
**SCOPE:** soak の板は feeder IPC が一次。REST は stale/欠落時だけ。  
**LIVE:** 未再開。ピン非触。0bp は見ない。発注経路は変えない。

## 経路

```
shared_feeder latest.json  (age≤5s · stale=false)
        ↓ 取れない
REST GET /v1/board + executions   → 連続429は従来どおり ENTRY_HALT
```

- `read_feeder_board()` は読み取りだけ。発注しない。
- REST に落ちたときだけ 429 を数える。feeder 成功は 429 カウンタをリセットする。

正本: `feeder_board_source.read_feeder_board` · soak `_fetch_market`  
試験: `tests/test_tf2bp_route_b3_feeder.py`

## 次

B4 コスト観測。Economic PASS 禁止。着手は GO 後。
