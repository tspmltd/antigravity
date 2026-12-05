# 【Agy Platform】Strategy Contract & Feature Pipeline Specification
> **Governance Constraint**: `WIRE=NO` / `ENFORCE=0` / `auto_apply=OFF` (完全Read-Only & 観測研究レーン)

---

## 1. 戦略概要・取引契約 (Strategy Contract)
- **Strategy ID**: `TF2BP_PEG_HYBRID` (または任意の検証対象戦略)
- **対象アセット**: bitFlyer `FX_BTC_JPY`
- **取引ホライゾン**: ミクロ〜秒スキャル (100ms〜30s)
- **執行方式**: Maker Offset Entry (Post-Only, 3s Timeout Clean Cancel)
- **決済ルール**: Trail Stop + TP 15bp (※一律機械的成行損切りのAgingGuardは完全禁止)
- **目的変数 (Target Variables in bp)**:
  - **期待増分 $\mu$**: $\Delta\text{mid}_{1\text{s}}\text{ bp} = (\text{mid}_{t+1\text{s}} - \text{mid}_t) / \text{mid}_t \times 10^4$
  - **逆選択 Markout $m_{\text{adv}}$**: 約定後1秒・5秒の逆行幅 ($\text{markout}_{1\text{s}}\text{ bp}, \text{markout}_{5\text{s}}\text{ bp}$)
  - **約定確率 $p_{\text{fill}}$**: 発注後 10 ティック / 3 秒以内の taker 被ヒット有無
  - **予約価格 $\text{EV}$**: $p_{\text{fill}} \cdot (\text{capture} + \mu - m_{\text{adv}} - q \cdot \gamma \cdot \sigma^2 - \text{fee})$

---

## 2. 参照データソース (Parquet Data Lake)
DuckDB から直接参照可能な Parquet レイク（Azure VM 上）:
- **`data/mm_research/wobimm_honest_dryrun/ticks/orderbook_micro/date=*/*.parquet`**
  - カラム: `timestamp`, `spread_bp`, `micro_dev`, `bid_depth_1`, `ask_depth_1`, `total_bid_depth`, `total_ask_depth`, `imbalance`, `cancel_rate`, `refill_rate`, `taker_volume_bid`, `taker_volume_ask`, `mid_price`
- **`data/ml_spine/training_reservation_labels.parquet`**
  - カラム: `timestamp`, `mid_price`, `best_bid`, `best_ask`, `spread_bp`, `micro_dev`, `wobi_l1`, `tip_thin_bid`, `tip_thin_ask`, `cushion_bid_vol`, `cushion_ask_vol`, `cancel_rate`, `taker_volume_bid`, `taker_volume_ask`, `delta_mid_1s`, `delta_mid_5s`, `is_toxic_strike_1s`, `is_hard_stop_50t`
- **`data/mm_research/tf2b_wobi3_live/paired_ledger.jsonl`**
  - 実弾約定台帳: `ts`, `action`, `price`, `size`, `pnl_bp`, `pnl_jpy`, `exit_reason`, `source`

---

## 3. 特徴量レジストリ (Feature Registry)
| ID | 特徴量名 | ターゲット項 | 物理的意味 / 計算ロジック | ゲート・閾値基準 |
|:---|:---|:---:|:---|:---|
| **[F01]** | `spread_bp` | capture | スプレッド幅 | $\le 1.3\text{ bp}$ のみ発注許可 |
| **[F02]** | `micro_dev` | $\mu$ | Micro-Price と Mid の乖離幅 (円/bp) | 短期板乖離の回帰シグナル |
| **[F03]** | `wobi_l1` | $\mu$ / $m_{\text{adv}}$ | Best気配加重板圧インバランス | 方向性判定（$> +0.2$ で買い優勢） |
| **[F04]** | `cancel_rate` | $m_{\text{adv}}$ | 直近の注文キャンセル頻度 | 見せ板・ダマシ警戒度 |
| **[F05]** | `tip_thin_bid/ask` | $p_{\text{fill}}$ | 最良気配の残量枯渇度合い (0 or 1) | 0 のとき約定確率急上昇 |
| **[F06]** | `cushion_vol` | $m_{\text{adv}}$ | 直下クッション板の厚み | 壁崩壊リスクの判定 |
| **[F07]** | `cancel_spike_no_taker` | $m_{\text{adv}}$ | 成行を伴わないキャンセル急増 (Fake BO) | `cancel_rate >= 0.35 AND taker_vol == 0` (※反事実検証でREJECT) |
| **[F08]** | `precursor_drop_200ms` | $m_{\text{adv}}$ | 直前200msの先行急落 (Taker雪崩フラグ) | `delta_mid_200ms < -50.0` (**Net $\Delta\text{bp} = +598.51\text{ bp}$ 【Economic PASS】**) |

---

## 4. DuckDB 特徴量抽出クエリテンプレート (Feature Generation SQL)
```sql
-- scripts/research/extract_micro_features.sql
CREATE OR REPLACE TABLE training_features AS
WITH raw_book AS (
    SELECT 
        to_timestamp(timestamp / 1000.0) AS ts,
        spread_bp,
        micro_dev,
        wobi_l1,
        cancel_rate,
        taker_volume_bid,
        taker_volume_ask,
        tip_thin_bid,
        tip_thin_ask,
        cushion_bid_vol,
        cushion_ask_vol,
        mid_price,
        delta_mid_1s,
        delta_mid_5s,
        (delta_mid_1s / mid_price) * 10000.0 AS delta_mid_1s_bp,
        (delta_mid_5s / mid_price) * 10000.0 AS delta_mid_5s_bp,
        is_toxic_strike_1s
    FROM read_parquet('data/ml_spine/training_reservation_labels.parquet')
),
enriched_features AS (
    SELECT 
        *,
        -- [F07] 成行を伴わないキャンセル急増 (Fake Breakout フラグ)
        CASE 
            WHEN cancel_rate >= 0.35 AND (taker_volume_bid + taker_volume_ask) <= 0.001 
            THEN 1 ELSE 0 
        END AS is_fake_cancel_spike
    FROM raw_book
)
SELECT * FROM enriched_features
WHERE spread_bp <= 1.3;
```

---

## 5. バックテスト・反事実検証基準 (Validation Criteria)
1. **標本サイズ**:
   - 日次検証: $N \ge 30$
   - 週次本検証: $N \ge 1,000$
2. **統計有意性**: $p < 0.05$ (t検定 / 回帰 $R^2$)
3. **経済性判定 (Economic PASS: 反事実検証)**:
   - **Good Skip（毒性回避成功）**: フィルターが止めた（VETO）指値のうち、約定していたら $\Delta\text{mid}_{1\text{s}} < 0$ だった損失の総和 ($+|\text{loss}|$)
   - **Bad Skip（機会損失・利益取りこぼし）**: フィルターが止めた（VETO）指値のうち、約定していたら $\Delta\text{mid}_{1\text{s}} > 0$ だった利益の総和 ($-\text{profit}$)
   - **合格条件**: $\text{Net } \Delta\text{bp} = \sum \text{Good Skip} - \sum \text{Bad Skip} > 0$
     （※単に取引を止めて損失を減らすだけでなく、逃した利益を上回ること）
4. **昇格判定 (Promotion Gate)**:
   - 勝率 $\ge 55\%$ かつ 24h PnL $> +40\text{ bp}$ $\rightarrow$ `PROMOTE_TO_PAPER`
   - 24h PnL $< -30\text{ bp}$ $\rightarrow$ `INVESTIGATE`
   - 24h PnL $< -100\text{ bp}$ $\rightarrow$ `QUARANTINE`（即時停止・安全隔離）
