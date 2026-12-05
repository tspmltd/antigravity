# Agent Operating Contract & 6-Department Research Organization

> **文書番号**: SPEC-AGENT-ORG-20260930-001  
> **ステータス**: DRAFT / 提案中  
> **改定日**: 2026年9月30日  
> **対象システム**: Antigravity / GapcorePJ 全Agent群

---

## 1. 目的 & コアパラダイムの転換

本仕様書は、Antigravityにおけるエージェント（AGENT）の役割を、「自律的に相場を判断して自動執行・パラメータ変更を行う部品」から、**「毎日仕事をして、証拠を残し、改善案を作る『研究開発組織』」** へとパラダイムシフトするための組織再編およびシステム契約を定義する。

### 変更の核心
* 既存の「4AGENT評議会」をトップから降格させ、BTC-FXの1つの研究・意思決定ユニットとする。
* 代わりに **Research / Portfolio Supervisor** をトップに置き、全AGENTを共通の物差し（System Contract）で評価・統括する並列型の研究ラボ（Microstructure, Adverse, Strategy Factory 等）を構築する。

---

## 2. 全AGENT共通 System Contract (絶対遵守事項)

全てのAGENTは自律執行者ではなく、**研究・監視エージェント**として振る舞うこと。
目的は「実現PnLを改善する再現可能な証拠を発見すること」である。

### 必須事項 (MUST)
1. **観測事実と仮説を分離する**
2. **realized PnLと必ず結合する**
3. **Baselineを必ず設定する**
4. **Counterfactual (反事実/CF) を可能な限り計測する**
5. **Sample N を必ず記録する**
6. **相場レジーム別に分解する**
7. **新しい発見は直接LIVEへ送らず「SHADOW」へ送る**
8. **経済的改善（Economic EV）が未確認のままPASSを出さない**

### 禁止事項 (MUST NOT)
* LIVE環境の直接変更
* 凍結（frozen）パラメータの変更
* `approved_weights` 等の自動更新・自己書き換え
* サンプル不足（Nが過少）での結論出し
* PnLの裏付けを伴わない「良さそう」という定性判断
* 同時に複数パラメータを変更・評価すること

### 統一出力フォーマット (Standard Output Schema)
全AGENTの出力・レポートは以下のJSONスキーマに従い、Librarian（統括側）が同一の基準で全AGENTを評価できるようにする。

```json
{
  "agent": "...",
  "timestamp": "...",
  "observation": "...",
  "hypothesis": "...",
  "evidence": {
    "n": 0,
    "actual_bp": 0,
    "baseline_bp": 0,
    "delta_bp": 0
  },
  "counterfactual": {
    "tested": false,
    "delta_bp": null
  },
  "confidence": 0.0,
  "verdict": "USEFUL | NEED_MORE | NOT_USEFUL",
  "recommendation": "...",
  "next_test": "...",
  "wire": "NO",
  "auto_apply": false
}
```

---

## 3. 6部門への組織再編 (6-Department Architecture)

### 1. Portfolio Supervisor (統括・成績管理)
* **役割**: UMM/TF2BPだけでなく、全BOTの成績管理責任者。
* **業務**: 毎時ではなく**日次**で成績（strategy_id, trades, PnL bp, win rate, MAE/MFE, adverse excursion, hold time, regime別PnL, long/short別PnL, 前日比, 研究ステータス）を集約。
* **判定**: 各BOTを `PROMOTE / KEEP / INVESTIGATE / DEMOTE / STOP` に分類。
* ※パラメータの自動変更は行わず、「改善案と根拠の作成」までをタスクとする。

### 2. Microstructure Research Agent (板研究所)
* **役割**: 単なるBUY/SELL判定ではなく、板特徴量の研究と仮説生成。
* **業務**: 毎日、約定結果と板特徴量（depth, imbalance, micro-price, taker aggressiveness, cancel/refill, latency等）を結合し、勝ち/負けトレードで差が大きい板特徴を単独＆ペア（2特徴の組合せ）で上位10個抽出。
* **出力先**: 新戦略への直接配線はせず、発見事項を **SHADOW hypothesis** として登録。

### 3. Strategy Factory Agent (戦略構築・新設)
* **役割**: 研究結果を「テスト可能な戦略仮説」へ変換すること（ゼロからの思いつきではない）。
* **業務**: Microstructure等の出力（例: `tip_thin_ask × one_way_buy`）を元に、戦略の仮説、horizon、filtersを明確に定義。
* **検証**: 必ず既存戦略（TF2BP, best Arena strategy, no-trade）とCF比較を行う。

### 4. Adverse / Risk Research Agent (逆選択・拒否権レイヤー)
* **役割**: 「方向を予測する」のではなく、「良いシグナルなのに入ってはいけない瞬間を見つける」拒否権（Veto）レイヤー。
* **業務**: FakeBreakoutやLatency Riskなどを独立したリスク補正として扱い、Candidate Alphaが執行（Execution）へ向かう前のフィルターとして機能させる。

### 5. Strategy Improvement Agent (戦略改善・新設)
* **役割**: Portfolio Supervisorから `INVESTIGATE` 判定を受けたBOTの改善。
* **業務**: PnLを要素（entry contribution, spread capture, adverse selection, holding cost, exit cost等）に分解。
* **厳格ルール**: コード修正案を出す前に **Counterfactual bp を要求する**（例: 「30秒でexitすれば良さそう」という定性提案は禁止。必ずサンプルN件に対し30秒exitのCFを計測し、Actualとの差を評価した上で提案する）。

### 6. NEWS / Macro Intelligence Agent (ニュース・マクロハブ)
* **役割**: 単なるニュース配信ではなく、ニュースを戦略・予測・アルファ探索へ結びつけるハブ。
* **3段階処理**:
  1. **NEWS速報**: 人間向けのサマリー配信。
  2. **Market Impact**: 機械向けのスコアリング（macro_score, micro_score, risk_level, forecast_hooks）。
  3. **Strategy Research**: 事後（例: `news_event → BTC 1m/5m/30m → spread / adverse / strategy PnL`）結合し、「このニュースが出た時はUMMを止めた方がいい」などの仮説を検証可能にする。

---

## 4. 統合パイプライン (The Research Value Chain)

全てのシステムは以下のフローで研究・開発サイクルを回す。

```text
MARKET DATA
   │
   ├────────────────────────┐
   │                        │
Microstructure       NEWS / MACRO
   │                        │
   └──────────┬─────────────┘
              ↓
      Research Lake (DuckDB)
    (Parquet + Execution + PnL)
              │
              ↓
  ┌───────────┼───────────┐
  ↓           ↓           ↓
Adverse    Strategy   Portfolio
Research   Factory    Supervisor
  │           │           │
  └───────────┼───────────┘
              ↓
      Improvement Agent
              ↓
      SHADOW CANDIDATES
              ↓
       Arena / A-B Test
              ↓
        Human approval
              ↓
             LIVE
```

---
**結論**: 各AGENTは「いっぱい動いているのに何をしているかわからない」状態を脱し、観測 → 問題発見 → 仮説 → CF検証 → Arena → 人間承認 → LIVE を回す堅牢な研究開発組織として機能する。
