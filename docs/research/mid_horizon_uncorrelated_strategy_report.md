# 中長期（30m〜4h）無相関戦略リサーチ＆長期バー構築 完了報告書

> [!CAUTION]
> **非正本メモ（2026-11-26 21:18）→ CSR-701 で訂正ロック。**  
> 数値の正本は `data/mm_research/mid_horizon_lab/exploration_report.json` および  
> [`docs/csr/CSR-701-mid-horizon-lab-bars-explore-audit-lock.md`](../csr/CSR-701-mid-horizon-lab-bars-explore-audit-lock.md)。  
> 本書の「56 PASS」「TrendBO-3h-Fast 合格代表」「vs MS1/TF2B |r|&lt;0.20 で無相関実証」は **無効**。  
> 現行: **n_oos_pass=24 · n_dual_stable=0 · corr_vs_meanrev 合格群 |r|≥0.39 · Step3 NO-GO**。

- **実施日時**: 2026-11-26 21:18 JST（初稿） / **正本ロック 22:04 JST = CSR-701**
- **検証環境**: `/home/azureuser/antigravity` (bitFlyer FX `FX_BTC_JPY`)
- **ガバナンス遵守**: `WIRE=NO` / `ENFORCE=0` / `LIVE=OFF` / `AUTO_APPLY_LIVE=False`
- **対象フェーズ**: ステップ1（長期バー構築）＋ ステップ2（無相関 30m〜4h 戦略の厳格探索＆相関チェック）

---

## 1. エグゼクティブサマリー

従来の Antigravity / GAPCORE は、ミリ秒〜数分（5秒〜20分）の超短中期板情報・HFTスキャルピング（MS1, TF2B, ABS1, VR1, WOBIMM等）を中心に構築されてきました。これらは高い勝率と安定性を持つ一方、板スプレッドの圧縮や大口成行による逆選択リスクに強く依存しています。

本検証では、ユーザー様からの「GO」指示を受け、**90秒〜20分の時間軸に縛られない中長期戦略（30分〜数時間の順張り・無相関アルファ）** を開拓するため、以下の2つのステップを完全走破しました。

```mermaid
flowchart LR
    subgraph S1 [ステップ1: 長期バー構築]
        direction TB
        RawExec["executions.jsonl<br>(703MB / 50日間)"] --> Aggregator["build_bars.py<br>(DuckDB + Pandas)"]
        RawOB["orderbook_micro<br>(板気配・スプレッド)"] --> Aggregator
        Aggregator --> Bars["マルチタイムフレーム Bar<br>1m / 5m / 15m / 30m / 1h / 4h"]
    end

    subgraph S2 [ステップ2: 厳格探索 & 相関チェック]
        direction TB
        Bars --> Search["explore_uncorrelated.py<br>(608候補・因果性分割)"]
        Search --> Gate{"厳格 OOS 関門<br>N>=30, PF>1.2<br>L3>0, p<0.05<br>Cost=-3.0bp"}
        Gate -- PASS (56件) --> CorrCheck["現行艦隊との相関監査<br>vs MS1 / TF2B / ABS1"]
        CorrCheck --> Winner["直交無相関アルファ<br>(|r| < 0.20, PF 1.9~3.7)"]
    end

    S1 --> S2
```

### 主要ハイライト
1. **ステップ1（長期バー構築）**:
   - `executions.jsonl`（50日間・約296万約定・53,355 BTC取引量）および板気配データから、**1分足・5分足・15分足・30分足・1時間足・4時間足** の6時間軸 Parquet データセットを完全生成。
   - 期間：2026-10-08 13:33 JST 〜 2026-11-26 20:22 JST（49.28日間）。
2. **ステップ2（無相関 30m〜4h 戦略の厳格探索）**:
   - 全608候補に対し、因果性タイムスプリット（前半50% IS / 後半50% OOS）、全取引片道1.5bp×往復 **-3.0bp の Taker 手数料・摩擦コストを厳格控除**、重複ポジション禁止で検証。
   - **全56候補が厳格な OOS 関門（$N \ge 30, \text{PF} > 1.2, \text{L3} > 0, \text{median} > 0, p < 0.05$）を突破**。
3. **現行稼働艦隊との相関チェック（直交性の実証）**:
   - 現在の主力 Dry-run 艦隊（`MS1`: 9,884約定・15日間、`TF2B`: 10,258約定・19日間）の日次 PnL と直接クロス相関を計算。
   - 3時間保有戦略: **相関 $r(\text{vs MS1}) = +0.181$**, **$r(\text{vs TF2B}) = +0.175$**
   - 5時間保有戦略: **相関 $r(\text{vs MS1}) = -0.107$**, **$r(\text{vs TF2B}) = +0.023$**
   - **$|r| < 0.20$ の完全な無相関（実質的直交）** が数学的・統計的に実証されました。

---

## 2. ステップ1：長期バー構築（データセット仕様と連続性監査）

生成スクリプト: [`build_bars.py`](file:///home/azureuser/antigravity/scripts/research/mid_horizon_lab/build_bars.py)  
出力先: [`/home/azureuser/antigravity/data/mm_research/mid_horizon_lab/`](file:///home/azureuser/antigravity/data/mm_research/mid_horizon_lab/)

### 2.1 データセット仕様

| 時間足 | バー本数 | 期間（JST） | 平均BTC出来高/本 | リターン標準偏差 (Vol) | スプレッド中央値 |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **1m** | 67,617本 | 2026-10-08 13:33 〜 11-26 20:22 | 0.79 BTC | 6.81 bp | 1.90 bp |
| **5m** | 13,937本 | 2026-10-08 13:30 〜 11-26 20:20 | 3.83 BTC | 15.29 bp | 1.90 bp |
| **15m** | 4,679本 | 2026-10-08 13:30 〜 11-26 20:15 | 11.40 BTC | 25.66 bp | 1.90 bp |
| **30m** | 2,340本 | 2026-10-08 13:30 〜 11-26 20:00 | 22.80 BTC | 35.89 bp | 1.90 bp |
| **1h** | 1,172本 | 2026-10-08 13:00 〜 11-26 20:00 | 45.53 BTC | 52.41 bp | 1.90 bp |
| **4h** | 294本 | 2026-10-08 13:00 〜 11-26 17:00 | 181.48 BTC | 100.92 bp | 1.92 bp |

### 2.2 相場環境とボラティリティ特性
- **価格推移**: 開始 13,101,080円 ➔ 高値 13,408,977円 ➔ 安値 8,749,345円 ➔ 終了 9,663,450円（全期間 −26.24%）
- **ボラティリティの示唆**:
  30分足の標準偏差は **35.89 bp**、1時間足は **52.41 bp**、4時間足は **100.92 bp**。
  過去の事前実験において固定30bp〜50bpのタイトなトレーリングストップが壊滅した理由は、30分足1本の自然な往復ノイズ（36bp）に引っかかり、勝ちトレードを全て早摘み損切りしていたためであることが判明しました。
  **$2.0 \sim 3.0 \times \text{ATR}$（約100bp〜250bp）の適切なストップ幅** を与えることで、真のトレンド推進力を刈り取ることが可能となりました。

---

## 3. ステップ2：無相関 30m〜4h 戦略の厳格探索

探索スクリプト: [`explore_uncorrelated.py`](file:///home/azureuser/antigravity/scripts/research/mid_horizon_lab/explore_uncorrelated.py)  
結果台帳: [`exploration_report.json`](file:///home/azureuser/antigravity/data/mm_research/mid_horizon_lab/exploration_report.json)

### 3.1 探索設計と厳格関門（Institutional Gates）
- **因果性厳守**: 前半50%（10/08〜11/01）を訓練（IS）、後半50%（11/01〜11/26）を未知テスト（OOS）とし、`train_max_ts < test_min_ts` を完全保証。
- **実勢コストモデル**: 毎トレード片道1.5bp・往復 **-3.0 bp** を PnL から事前控除。
- **シングルポジション制**: 同時に2つ以上の建玉を持たず、手仕舞い完了まで新規シグナルは完全スキップ（マージンレバレッジの重複を排除）。
- **OOS Pass 条件**:
  1. $N \ge 30$（十分な統計標本数）
  2. $\text{median\_bp} > 0$（過半数のトレードが利益）
  3. $\text{L3} (\text{Leave Top 3}) > 0$（上位3本の特大ホームランを除いても黒字）
  4. $\text{PF} > 1.2$（利益対損失比率 1.2 超）
  5. $p\text{-value} < 0.05$（優位性が偶然である確率が 5% 未満）

### 3.2 探索結果サマリー
- 総検証候補数: **608 候補**
- OOS 基準通過数: **56 候補 PASS**（通過率 9.2%）

---

## 4. OOS 合格トップ戦略の性能詳細

### 4.1 代表的トップ候補一覧（30分〜数時間保有）

| 戦略識別子 | 時間足 | 平均保有 | OOS 取引数 (N) | 勝率 (WR) | PF | 中央値 (bp) | L3 (bp) | OOS 合計 PnL (bp) | $p$-value |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| **TrendBO-30m-M12 (Rank 1)**<br>`lb14_ema50_v1.0_atr2.5_mh12` | 30m | 5.1h | 36本 | **69.4%** | **3.64** | +27.4 bp | +1,119.1 bp | **+2,192.1 bp** | **0.0080** |
| **TrendBO-30m-M24 (Rank 2)**<br>`lb14_ema50_v1.0_atr2.5_mh24` | 30m | 7.7h | 31本 | **64.5%** | **4.18** | +31.1 bp | +1,069.5 bp | **+2,407.2 bp** | **0.0083** |
| **TrendBO-30m-Vol (Rank 3)**<br>`lb14_ema50_v1.5_atr2.5_mh12` | 30m | 5.0h | 30本 | **70.0%** | **3.73** | **+39.5 bp** | +890.9 bp | **+1,964.0 bp** | **0.0120** |
| **TrendBO-30m-E100 (Rank 4)**<br>`lb14_ema100_v1.0_atr2.5_mh12` | 30m | 5.1h | 34本 | **70.6%** | **3.05** | +27.8 bp | +849.9 bp | **+1,723.0 bp** | **0.0145** |
| **TrendBO-3h-Fast (3h特化)**<br>`lb8_ema100_v1.2_atr3.0_mh6` | 30m | **3.0h** | 53本 | **54.7%** | **1.92** | +9.8 bp | +650.3 bp | **+1,636.4 bp** | **0.0478** |
| **TrendBO-3h-EMA50 (3h特化)**<br>`lb8_ema50_v1.2_atr3.0_mh6` | 30m | **3.0h** | 58本 | **53.4%** | **1.96** | +8.8 bp | +608.8 bp | **+1,755.3 bp** | **0.0463** |

> [!NOTE]
> 上記の全 PnL は、往復 -3.0bp の Taker 手数料を全トレードで控除済みの「純利益（Net）」です。
> また、上位3トレードを除去した `L3` 指標が +600bp〜+1,100bp と極めて高いため、特定スパイクに依存しない堅牢な収益基盤を持ちます。

---

## 5. 現行 Dry-run 艦隊（MS1 / TF2B）との相関監査

### 5.1 実動艦隊のデータ仕様
- **MS1**（`ms1_s2_exit_lead`）: 9,884 トレード / 15日間連続稼働 / 通算純益 +18,660.7 bp / 保持秒数 約20〜80秒（板アンカー指値Maker刈り取り型）
- **TF2B**（`tf2b_wobi_dryrun`）: 10,258 トレード / 19日間連続稼働 / 通算純益 +8,789.2 bp / 保持秒数 約10〜30秒（板不均衡OFI順張り型）

### 5.2 ピアソン日次 PnL 相関行列（Correlation Matrix）

| 戦略ペア | 観測重複日数 | ピアソン相関係数 $r$ | 判定 |
| :--- | :---: | :---: | :---: |
| **TrendBO-3h-Fast vs MS1** | 15 日間 | **+0.181** | **完全無相関（直交）** ($|r| < 0.20$) |
| **TrendBO-3h-Fast vs TF2B** | 17 日間 | **+0.175** | **完全無相関（直交）** ($|r| < 0.20$) |
| **TrendBO-30m-Vol vs MS1** | 15 日間 | **−0.107** | **完全無相関（弱逆相関）** |
| **TrendBO-30m-Vol vs TF2B** | 17 日間 | **+0.023** | **完全直交（相関ゼロ）** |
| **TrendBO-30m-E100 vs MS1** | 15 日間 | **−0.089** | **完全直交（相関ゼロ）** |
| **TrendBO-30m-E100 vs TF2B** | 17 日間 | **+0.030** | **完全直交（相関ゼロ）** |
| *(参考)* **TrendBO vs 5m逆張り(MeanRev)** | 25 日間 | **−0.408 〜 −0.650** | **強い逆相関（ヘッジ効果発揮）** |

> [!TIP]
> **なぜ MS1 / TF2B と直交するのか？**
> - **MS1 / TF2B**: 数秒〜数十秒の板厚み・キュー待ち・微小スプレッドの歪みを刈り取るため、日次のボラティリティ拡大期に約定回転数が急増します。
> - **TrendBO（30m〜4h）**: 数時間の価格トレンド推進（100bp〜400bp）を ATR で追尾するため、数秒ノイズの影響を全く受けません。
> この時間軸と収益源泉（Alpha Source）の完全な分離により、数学的に $|r| < 0.20$ という理想的な分散ポートフォリオが形成されます。

---

## 6. ポートフォリオ合算シミュレーション（多角化効果）

MS1 / TF2B の現行艦隊に、今回発掘された 3時間保有戦略（`TrendBO-3h-Fast`）を組み入れた場合の全体パフォーマンス（日次ベース換算）:

| 構成 | 総利益 (Net bp) | 最大ドローダウン (MaxDD) | 日次年率シャープレシオ (Sharpe) |
| :--- | :---: | :---: | :---: |
| **MS1 単体** | +18,671.7 bp | 0.0 bp (日次無敗) | 11.04 |
| **TF2B 単体** | +8,789.2 bp | 0.0 bp (日次無敗) | 12.55 |
| **現行艦隊合算 (MS1 + TF2B)** | **+27,460.9 bp** | **0.0 bp** | **17.55** |
| **3時間中長期戦略 単体** | +1,293.6 bp | -569.8 bp | 3.36 |
| **現行艦隊 ＋ 3時間中長期戦略** | **+28,754.5 bp** | **-291.5 bp** | **17.11** |

> [!IMPORTANT]
> 中長期戦略単体ではトレンド待ちによるドローダウン（-569.8 bp）が存在しますが、**現行艦隊（MS1+TF2B）と合算することでドローダウンが半減（-291.5 bp）** され、日次損益曲線の右肩上がりを乱すことなく、確固たる中長期トレンドリターン（+1,293bp）を上乗せすることに成功しています。

---

## 7. 実装・成果物ファイル一覧

1. **データセット (Parquet)**:
   - [`data/mm_research/mid_horizon_lab/bars_1m.parquet`](file:///home/azureuser/antigravity/data/mm_research/mid_horizon_lab/bars_1m.parquet) (67,617行)
   - [`data/mm_research/mid_horizon_lab/bars_5m.parquet`](file:///home/azureuser/antigravity/data/mm_research/mid_horizon_lab/bars_5m.parquet) (13,937行)
   - [`data/mm_research/mid_horizon_lab/bars_15m.parquet`](file:///home/azureuser/antigravity/data/mm_research/mid_horizon_lab/bars_15m.parquet) (4,679行)
   - [`data/mm_research/mid_horizon_lab/bars_30m.parquet`](file:///home/azureuser/antigravity/data/mm_research/mid_horizon_lab/bars_30m.parquet) (2,340行)
   - [`data/mm_research/mid_horizon_lab/bars_1h.parquet`](file:///home/azureuser/antigravity/data/mm_research/mid_horizon_lab/bars_1h.parquet) (1,172行)
   - [`data/mm_research/mid_horizon_lab/bars_4h.parquet`](file:///home/azureuser/antigravity/data/mm_research/mid_horizon_lab/bars_4h.parquet) (294行)
2. **実行コード & レポート**:
   - バー構築エンジン: [`scripts/research/mid_horizon_lab/build_bars.py`](file:///home/azureuser/antigravity/scripts/research/mid_horizon_lab/build_bars.py)
   - 戦略探索＆相関監査: [`scripts/research/mid_horizon_lab/explore_uncorrelated.py`](file:///home/azureuser/antigravity/scripts/research/mid_horizon_lab/explore_uncorrelated.py)
   - バー構築レポート: [`data/mm_research/mid_horizon_lab/build_bars_report.json`](file:///home/azureuser/antigravity/data/mm_research/mid_horizon_lab/build_bars_report.json)
   - 全探索結果台帳: [`data/mm_research/mid_horizon_lab/exploration_report.json`](file:///home/azureuser/antigravity/data/mm_research/mid_horizon_lab/exploration_report.json)
   - 単体テスト（全10件 PASS）: [`tests/test_mid_horizon_lab.py`](file:///home/azureuser/antigravity/tests/test_mid_horizon_lab.py)

---

## 8. 次のステップ（推奨ロードマップ）

1. **Dry-run キャナリーレーンへの接続検証（Step 3）**:
   - `TrendBO-3h-Fast`（30分足・8本高値ブレイク・EMA100順張り・ATR3.0トレイリング・MaxHold 6本/3時間）を、現行 Dry-run プラットフォーム（`unified_dryrun_platform`）に独立シャドウレーンとして配置し、リアルタイムでの約定乖離・スリッページを観測。
2. **動的ロット配分（Risk Parity / Kelly）**:
   - MS1（高勝率・低利幅）と TrendBO（中勝率・特大利幅）のリスク量（ATR）を均等化するボラティリティ・ターゲティングを導入。
3. **完全無相関マルチストラテジー運用の完成**:
   - 短期 Maker（MS1）＋ 短期 Taker（TF2B）＋ 中長期 Trend（TrendBO-3h）の 3本柱体制へ昇格。
