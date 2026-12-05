# Agy Multi-Asset OS — 基本方針（固定）

> **文書番号**: POLICY-AGY-MA-20260925-001  
> **ステータス**: **FIXED / 基本方針として固定**  
> **策定日**: 2026-09-25  
> **上位仕様**: [`SPEC-ARCH-20260918-001`](./multi_asset_os_architecture.md)  
> **適用範囲**: Agy Platform（Antigravity）全資産クラス拡張  

---

## 0. 一言で固定する原則

```
Strategy belongs to Pod.
Risk belongs to Platform.
Execution connectivity belongs to Adapter.
Knowledge belongs to Agy.
```

- Pod を増やす前に、**共通 Control Plane** と **Pod 内 Execution Plane** の境界を固定する。
- BTC を共通OSへ移植しない。**BTC Pod = Reference Implementation（非破壊）**。
- 資産追加は `run_xxx.py` 増殖ではなく、**同一契約の Pod 追加**で行う。
- いま書くのは FX ロジックではなく、**TradeLedger → VenueAdapter → InstrumentSpec/MarginModel → RiskBudget** の共通OS。

---

## 1. 全体構成（Control Plane / Execution Plane）

```
┌──────────────────────────┐
│ INFORMATION / KNOWLEDGE  │
│ News・Macro・Root Cause  │
│ fx / index / us_equity / │
│ jp_equity / crypto /     │
│ macro_data               │
└────────────┬─────────────┘
             │ MacroImpact / ShockEvent
             ▼
┌──────────────────────────────────────────────────────┐
│ CONTROL PLANE（Platform 所有・Pod 横断）               │
│  RegimeOrchestrator                                  │
│  ├─ RiskBudget                                       │
│  ├─ CapitalAllocation                                │
│  ├─ Exposure / Correlation                           │
│  └─ Portfolio Guard                                  │
└───────────────────────┬──────────────────────────────┘
                        │ RiskBudget（配分は司令塔のみ）
          ┌─────────────┼──────────────┐
          ▼             ▼              ▼
     ┌─────────┐   ┌─────────┐   ┌─────────┐
     │ BTC Pod │   │ FX Pod  │   │ JP Pod  │  … Futures
     ├─────────┤   ├─────────┤   ├─────────┤
     │ MICRO   │   │ MICRO   │   │ MICRO   │
     │ ALPHA   │   │ ALPHA   │   │ ALPHA   │
     │ EXEC    │   │ EXEC    │   │ EXEC    │
     └────┬────┘   └────┬────┘   └────┬────┘
          └─────────────┼──────────────┘
                        ▼
          ┌──────────────────────────┐
          │ EXECUTION CONNECTIVITY   │
          │ VenueAdapter             │
          │ + InstrumentSpec         │
          │ + MarginModel            │
          │ + TradeLedger            │
          └──────────────────────────┘
```

| Plane | 所有 | やってよいこと | やってはいけないこと |
| :--- | :--- | :--- | :--- |
| **Information / Knowledge** | Agy / News | 構造化・影響度・forecast/strategy hooks | Pod固有の発注判断を書く |
| **Control Plane** | Platform | レジーム、予算、相関、停止命令 | 銘柄選定・板読み・戦略ロジック |
| **Pod (Execution Plane)** | 各資産 | MICRO/ALPHA/EXEC、市場固有戦略 | 全体資本の自己決定、他資産の予算横取り |
| **Adapter + Ledger** | Platform共通 | 接続・証拠金・約定記録 | 戦略・レジーム判断 |

---

## 2. Pod 共通契約（固定）

各 Pod は好き勝手な I/O を持たない。以下のみを共通契約とする。

### INPUT
```
MicroSignal
MacroImpact
AlphaForecast
RiskBudget
```

### OUTPUT
```
TargetPosition
OrderIntent
ExecutionReport
RiskState
```

市場固有ロジックは **Pod 内部のみ**：

| Pod | 内部に閉じるもの |
| :--- | :--- |
| **BTC** (Reference) | OrderBook / TradeFlow / UMM / TF2BP |
| **FX** | Spread / Rates / Macro / Momentum |
| **JP** | TDnet / PTS / TickSize / LotSize |
| **Futures** | Contract / Multiplier / Expiry / Roll |

---

## 3. News → 全 Pod（共通情報層）

既存 News 仕様の対象ドメイン:

`fx` / `index` / `us_equity` / `jp_equity` / `crypto` / `macro_data`

を、同一の **構造化・影響度 (0〜1)・strategy_hooks / forecast_hooks** 経由で Control Plane へ流し、そこから全 Pod へ `MacroImpact` / `ShockEvent` として配信する。

```
FOMC / TDnet / CPI …
        ↓
   MacroImpact
   ├─ BTC
   ├─ USDJPY
   ├─ NQ / Futures
   └─ JP Equity
```

News は「配信チャネル」ではなく **Pod 横断の Knowledge / Shock Bus 入力** に昇格させる。

---

## 4. 先に完成させる共通基盤（順序固定）

### ① TradeLedger（最優先）
約定・PnL の教師データ。全 Pod 共通メモリ（DuckDB × Parquet）の核。

```
signal_id / strategy_id / asset_class / symbol / venue
order_id / fill_id
target_qty / actual_qty / price / fee / slippage
pnl / exit_reason
```

### ② VenueAdapter
bitFlyer / OANDA / **MT5** / 証券・先物を Pod から隔離する。

```
subscribe_market()
submit_order() / cancel_order()
get_orders() / get_positions()
get_balance() / get_margin()
```

具象:
- `antigravity/multi_asset/adapters/mt5_adapter.py`（`MT5Adapter` · 既定 paper · docs/mt5_adapter.md）
- `antigravity/multi_asset/pods/fx/oanda_adapter.py`（既存 OANDA）

### ③ InstrumentSpec + MarginModel（分離）

```
InstrumentSpec
├ tick_size / lot_size / contract_multiplier
├ currency / session / expiry

MarginModel
├ initial_margin / maintenance_margin
├ leverage / available_margin
```

### ④ RiskBudget（司令塔のみが決定）

例（数値は例示。重要なのは Pod が全体資本を決めないこと）:

```
BTC 35% | FX 25% | JP 20% | FUTURES 0% | RESERVE 20%
```

### ⑤ Macro / News Shock Bus
Control Plane 経由で全 Pod に同一 Shock を配信。

---

## 5. BTC = Reference Pod（非破壊）

```
BTCを共通OSへ移植しない
        ↓
BTCを壊さない（Reference Implementation）
        ↓
共通 Interface を外側に作る
        ↓
FX Pod が同じ Interface を実装
        ↓
JP Pod も合わせる
        ↓
最後に共通部分だけ抽出
```

既存 WebSocket → 板・約定 → micro-price / imbalance / taker → Agent/Fusion → Parquet の BTC ラインは維持する。

---

## 6. 実装ロードマップ（固定順）

```
P0  BTC修繕完了
    ├ Adverse ✅
    ├ Push/WS系 ✅ / 要接続試験
    ├ UMM Fill ✅
    ├ TF2BP Exec ← 修繕中
    ├ TradeLedger ← 次
    └ Stop/Restart ← 次

P1  Multi-Asset Foundation
    ├ VenueAdapter
    ├ InstrumentSpec
    ├ MarginModel
    ├ RiskBudget
    └ 共通 ExecutionReport

P2  FX Pod（OANDA → Paper → MacroImpact → Dry-run → 少額LIVE）

P3  JP Pod 強化

P4  Futures Pod

P5  Cross-Asset Root Cause
```

**DuckDB × Parquet は全 Pod の共通メモリ**とする（板特徴量・Fusion判断・約定・PnL）。

---

## 7. 禁止事項（この方針への違反）

1. 資産ごとに `run_dryrun_*` / `run_*_live.py` を複製して増やすこと  
2. Pod が `RiskBudget` や全体資本を自己決定すること  
3. BTC 本番ラインを多資産共通化のために破壊的リファクタすること  
4. Adapter 未整備のまま FX/先物の戦略ロジックを本番接続すること  
5. News を Discord/X 配信だけで完結させ、Shock Bus へ流さないこと  

---

## 8. 改訂ルール

- 本 POLICY の変更は、ユーザー明示承認がある場合のみ。  
- SPEC-ARCH 本文の詳細は本方針に矛盾しない範囲で追随更新する。  
- コード上の契約ソース・オブ・トゥルース:
  - `antigravity/multi_asset/schemas.py`
  - `antigravity/multi_asset/contracts/`（VenueAdapter / TradeLedger / Margin 等）
