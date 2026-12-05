# 路線 B2 — Maker / Taker 隔離

**STATUS:** LOCK（2026-10-21 21:52 JST · CSR-615 · Gate B2 PASS）  
**SCOPE:** PEG2-B だけが Maker 入口。TF2BP soak は MARKET のまま。  
**LIVE:** 未再開。ピン非触。0bp は見ない。

## 隔離

| レーン | 入口 | 同時稼働 | flatten |
|--------|------|----------|---------|
| TF2BP soak | MARKET only | PEG2-B がいたら REFUSE | しない（人手手順） |
| PEG2-B Trial | LIMIT only | soak がいたら REFUSE | Trial 内の成行 FLAT。soak/SM に混ぜない |

正本: `antigravity/quant_pipeline/tf2bp_exec_lanes.py`  
試験: `tests/test_tf2bp_route_b2_lanes.py` · 7 tests OK

## 証明

- `assert_taker_market("LIMIT")` → LaneViolation
- `assert_maker_entry_limit("MARKET")` → LaneViolation
- soak は `_send_taker_market` のみ。ソースに `"LIMIT"` 無し
- soak は `run_peg2b_live_trial` を import しない
- PEG2-B pid があると soak start `peg2b_lane_active`
- start.sh / systemd wrapper も PEG2-B を拒否

## 次

B3 feeder I/O 一本化。着手は GO 後。PEG2-B LIVE / `GO2 TF2BP` は別トークン。
