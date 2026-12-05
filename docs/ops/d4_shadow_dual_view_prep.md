# D4 — SHADOW Dual View 移管準備

**Prerequisite:** D3 FROZEN_PASS via D3-Q (`data/market_feeder/d3_freeze.json`)  
**Feeder redesign:** 禁止（Async Raw / Async Exec / latest-state をそのまま使う）

## Frozen public market topology (post-D3)

```text
bitFlyer
        │ Public WS × 1
        ▼
BF Integration
        ▼
     FEEDER
        │ OrderBookReplica · latest-state
   ┌────┴────┐
   ▼         ▼
 DRYRUN    SHADOW
shared_feeder ┌──┴──┐
              ▼     ▼
           Legacy  Latest
             1s
```

**Market Data Foundation FROZEN**（`data/market_feeder/market_data_foundation_freeze.json`）。  
Consumer から bitFlyer への Market Data 直接アクセスはなし。LIVE Market Input は完全別 Track。

## フェーズ

| 段 | 内容 | SHADOW 独自 WS |
|---|---|---|
| **D4-A** | `dual_view_observe=true` · Latest OBSERVE only · 判断は Legacy WS | **維持** |
| **D4-B** | `dual_view_form=true` · Feeder→Legacy(1s Consumer)+Latest 形成。判断は旧 WS primary | **維持** |
| **D4-C** | `market_primary=shared_feeder` · Dual View が判断 primary · 旧 WS は rollback standby | **standby 維持** |
| **D4-D** | `ws_standby=false` · `rest_fallback=false` · Feeder STALE→SHADOW STALE（bitFlyer へ逃げない） | **廃止** |

## D4-A 境界

- DRYRUN = D3 FROZEN（触らない）
- SHADOW 独自 WS / Legacy poll 維持
- Latest View = OBSERVE ONLY（判断に使わない）
- Track A B1/C3/A2 変更しない
- stale REST fallback はこの段では撤去しない
- LIVE inactive · 新規 Public WS なし（Feeder + SHADOW の既存 2 本のみ）

## D4 目的（切替ではない）

| やること | やらないこと |
|---|---|
| SHADOW に Feeder latest の **OBSERVE** 経路を足す | SHADOW 独自 WS の即廃止 |
| Legacy vs Feeder の Dual View 比較ログ | Strategy / LIVE / 新 Gate |
| 準備完了後に Dual View 接続 → その後 WS 廃止判断 | Feeder 再設計 |

## ロールバック境界

- **D4-C まで:** Shared primary 失敗 → Shadow WS standby
- **D4-D 以降:** Feeder STALE/DOWN → SHADOW STALE → 判断抑制 / 停止（bitFlyer REST/独自 WS へ逃げない）
- DRYRUN / Feeder / LIVE は触らない

## Exit（順序固定）

1. D4-C 短時間確認 → PASS なら間を置かず D4-D  
2. D4-D 完了 → **Market Data 基盤凍結**（これ以上 MD 検証テーマを増やさない）  
3. 次 Track = **Agents → FEEDER Consumer 化**（NEWS Agent 等は市場接続責務を切り離し、必要情報のみ FEEDER から受ける）  
4. **LIVE Market Input は触らない**（完全別 Track）
