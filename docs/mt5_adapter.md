# MT5 VenueAdapter（Agy Multi-Asset OS）

> **位置**: `antigravity/multi_asset/adapters/mt5_adapter.py`  
> **契約**: `VenueAdapter`（POLICY-AGY-MA-20260925-001）  
> **既定**: `ENABLE_MT5_REAL=false` → **paper モード**（端末不要）

## 段階パイプライン（発注なしから）

```
MT5 (demo)
  → MT5Adapter (Tick only)
  → MT5MarketDataIngestion
  → Parquet data/parquet/mt5_tick/date=YYYY-MM-DD/
  → (後続) compare_mt5_vs_fusion
  → (十分検証後) デモ発注
```

### Tick レコーダ起動

```bash
# この Linux ホスト（MetaTrader5 無し）→ paper tick でパイプライン検証
cd /home/azureuser/antigravity
PYTHONPATH=. ./venv/bin/python3 -m antigravity.multi_asset.adapters.run_mt5_tick_recorder \
  --symbols USDJPY --seconds 30 --poll 0.3

# Windows + MT5 デモログイン済み
set ENABLE_MT5_REAL=true
set MT5_LOGIN=...
set MT5_PASSWORD=...
set MT5_SERVER=...
python -m antigravity.multi_asset.adapters.run_mt5_tick_recorder --symbols USDJPY --seconds 0 --real
```

出力: `data/parquet/mt5_tick/date=<UTC>/part_*.parquet`

### Fusion 照合（観測）

```bash
PYTHONPATH=. ./venv/bin/python3 -m antigravity.multi_asset.adapters.compare_mt5_vs_fusion \
  --symbol USDJPY
```

現状 `fusion_log` は BTC ライン中心のため、USDJPY 本格照合は FX 仮想 Fusion 出力追加後。

## 役割


```
FX Pod / Futures Pod
        ↓ OrderIntent
   MT5Adapter  ← Connectivity ∈ Adapter
        ↓
 MetaTrader 5 terminal (Windows)
```

Pod は `MetaTrader5` SDK を直接呼ばない。

## 実装メソッド

| VenueAdapter | MT5 |
|---|---|
| `subscribe_market` | tick ポーリング（`symbol_info_tick`） |
| `submit_order` | `order_send`（MARKET/LIMIT） |
| `cancel_order` | `TRADE_ACTION_REMOVE` |
| `get_orders` | `orders_get` |
| `get_positions` | `positions_get` |
| `get_balance` | `account_info` |
| `get_margin` | margin / margin_free → `MarginSnapshot` |
| `fetch_instrument_spec` | `symbol_info` → `InstrumentSpec` |

## 環境変数

```
MT5_TERMINAL_PATH=
MT5_LOGIN=
MT5_PASSWORD=
MT5_SERVER=
MT5_SYMBOL_SUFFIX=          # 例: .a / m
ENABLE_MT5_REAL=false
MT5_MAX_SPREAD_PIPS=3.0
MT5_TICK_POLL_SEC=0.5
```

## 使い方

```python
from antigravity.multi_asset.adapters import MT5Adapter
from antigravity.multi_asset.contracts.pod_io import OrderIntent

ad = MT5Adapter(enable_real=False)  # paper
ad.subscribe_market(["USDJPY"], on_tick=lambda t: print(t["mid"]))
rep = ad.submit_order(OrderIntent(
    asset_class="FX", symbol="USDJPY", venue="mt5",
    side="BUY", qty=0.1, order_type="MARKET",
))
```

## 実接続（Windows）

1. MT5 端末インストール + 口座ログイン可能な状態  
2. `pip install MetaTrader5`  
3. `.env` に login/password/server/path  
4. `ENABLE_MT5_REAL=true`  

Linux Azure 上では公式パッケージが動かないため、**paper または Windows 実行ホスト**を前提とする。

## 安全装置

- `ENABLE_MT5_REAL` 既定 false  
- `MT5Risk`: 日次CB・スプレッドショック・ロット上限  
- 接続失敗時は paper へフォールバック
