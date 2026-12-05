# 路線 B4 — コスト観測（Economic PASS 禁止）

**STATUS:** LOCK（2026-10-21 21:57 JST · CSR-617 · Gate B4 OBSERVE PASS）  
**SCOPE:** 測るだけ。往復 0bp は合格にしない。発注 0。  
**LIVE:** 未再開。ピン非触。

## 判定

| 項目 | 値 |
|------|-----|
| Economic_PASS | **NO** |
| round_trip_0bp | **false** |
| 発注 | 0 |

観測（feeder 板 · 2026-10-21 21:57 JST）:

| 量 | 値 |
|----|-----|
| spread | 1.45 bp |
| TF2BP taker 往復（ask買い+bid売り） | **1.45 bp** |
| caps 仮定 片道 | 0.25 bp（過小。合格に使わない） |
| PEG2-B 理論 inside | 0.04 bp（offset 0.97） |
| PEG2-B Run 参考 slip | −1.05 bp（10/14 · TECHNICAL_ABORT） |

0bp は観測されていない。Maker 接続や LIVE 再開の根拠にしない。

正本: `tf2bp_route_b4_cost_observe.py` · `data/mm_research/tf2bp_route_b4_cost.json`  
試験: `tests/test_tf2bp_route_b4_cost.py`

## 路線 B 終点

B0–B4 までこの一本道は閉じた。次の実弾は別トークン（`GO2 TF2BP` / PEG2-B 明示 GO）。自動では開かない。
