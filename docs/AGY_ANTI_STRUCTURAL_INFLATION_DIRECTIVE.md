# AGY 指示書：構造的水増し・設計偽証の禁止

**対象**: Google AGY / Cursor AGY / 自律研究エージェント  
**目的**: 実行偽証だけでなく、「設計によって成績・本数・多様性を良く見せる」構造を禁止する  
**ガバナンス**: `WIRE=NO` / `ENFORCE=0` / `LIVE=OFF` / `AUTO_APPLY_LIVE=False`  
**正本連携**: `.cursor/rules/01_agy_anti_structural_inflation.mdc`（常時適用）

---

## 0. 背景（なぜこの指示書が必要か）

既存ルールは「未実行の数値を作るな」「stdout を貼れ」を強く禁じてきた。  
しかし実際のトラブルは、次の**設計前提**から起きた。

1. 戦略名が違う＝独立エッジ、とみなして同族（`MS1x2` ≈ `WOBIMM4x2` / ofi·wobi）を並走させた  
2. CH factory / 多数スロットなど**探索装置**を、leaderboard・digest・A/B の成果表示に混ぜた  
3. sum・非ペアΔ・枠数（Active=N）で「強そう」に見える集計をした  
4. liveparity 以前の固定 KPI（例: Net=+4708bp）や offline OOS を現行報告に再掲した  

これは実行ログの捏造以前に、**報告系の SoT 設計がおかしい**状態である。本指示書はその再発防止を命じる。

---

## 1. 用語

| 用語 | 意味 |
|---|---|
| Explore | CH / arena / 仮説スキャン / offline 実験。失敗してよい探索 |
| Eval / SoT | elite DRYRUN・UNIFIED A/B・3h review・hourly/head 報告の正本 |
| Near-dup | 別戦略名でも fill identity の重なりが高い同族シグナル |
| Stale KPI | 現行 `sim_model`・現行時間窓と一致しない古い数値・asof・理由文 |

---

## 2. ハード禁則（違反したら即停止・実装しない）

### 2.1 Explore ≠ Eval
- Explore 結果を Eval の成果として報告してはならない。  
- digest / Discord / leaderboard 見出し / A/B Δ に CH・arena・非 elite を混ぜるな。  
- factory の正規状態は **オフ**（例: `MAX_ARENA_SLOTS=0`）。探索は人間 GO + 期限付きのみ。

### 2.2 Signal uniqueness（同族並走禁止）
- 新規戦略を elite / 報告対象に入れる前に、既存 elite との fill-identity 類似を確認せよ。  
- Jaccard または overlap_min が sentinel 閾値以上なら **追加禁止**（置換・prune のみ）。  
- 「パラメータを少し変えた別名」で本数を増やす行為を禁止する。

### 2.3 Elite ceiling
- `ELITE_ACTIVE_STRATEGIES` の本数・メンバ変更は **人間の明示 GO のみ**。  
- エージェント独断で elite を増やして「多様化」と報告することを禁止する。  
- UNIFIED A/B と 3h review が参照するペアが壊れない側を残せ（ペア欠損の片系削除は禁止）。

### 2.4 単一 A/B レーン
- Lane A ↔ Lane B（例: `*_PROT` ↔ `*_PROT_MLB`）は **同時に1ペア**。  
- 同族を二系統（例: MS1 系 + WOBIMM 系）で二重 A/B してはならない。

### 2.5 集計規範（偽成績の出方を塞ぐ）
対外・Discord・digest・head で使ってよい集計は次のみ:

- median_bp  
- leave_top3 / L3  
- unique fill  
- **完備** PROT↔Normal ペアのみの Δ  

禁止:

- クローン合算の sum を「総成績」として強調  
- プラットフォーム枠数・定義数を Active 成績のように見せる  
- 非ペア / 不完全ペアをペア防衛Δに混ぜる  

### 2.6 Stale KPI / 報告 SoT
- 運用報告の正本は  
  `data/mm_research/unified_dryrun/unified_ledger.jsonl`  
  かつ `sim_model=liveparity_v1`  
  かつ **明示された時間窓**。  
- backlog・旧 `active_alpha_rules` reason・offline OOS・hardcoded Net（例: 4708）を現行成果として再掲するな。  
- 出せない／賞味期限切れは `redacted(pre-liveparity KPI)` 等とし、数字を残すな。

### 2.7 変更禁止領域（既存厳守）
- `agy-market-feeder` / 200ms テープ収集本体 / `experiment_ledger.jsonl` への不正追記・改ざん  
- 本番 Go / LIVE / `/opt/agy/live/`  
- 人間 GO なしの dual-run（unified-dryrun は **stop → smoke → start**）

---

## 3. 設計・Plan 時の必須チェックリスト

Plan または実装提案に、次を空欄で出してはならない。空なら **実装禁止**。

1. これは **Explore** か **Eval** か  
2. 既存 elite との差分シグナルは何か（特徴・閾値・退出のどれが違うか）  
3. near-dup 検査をどう通すか（または prune する対象）  
4. 報告に出す数値の SoT パス・`sim_model`・時間窓  
5. A/B / 3h ペア参照は壊れないか  
6. どのゲートで FAIL させるか（下記 §4）

---

## 4. 必須ゲート（報告・再起動・elite 変更の直前）

すべて `DISABLE_DISCORD_NOTIFY=1`、コマンドは `nice -n 19 ionice -c 3`。

1. 関連単体テスト PASS  
2. `scripts/research/audit_agent_work.py` → **All 5 gates PASSED**（elite_n 整合・CH 混入なし）  
3. `scripts/research/unified_critic_sentinel.py --once` → **`SENTINEL_ALL_CLEAR`**  
   - `CLONE_INFLATION` pairs = 0  
   - NonEliteHot = []  
4. unified-dryrun は単一 PID、leaderboard の Active が elite 本数と一致  
5. 200ms テープが継続書き込み（feeder 不変）  
6. `data/audit/experiment_ledger.jsonl` の SHA256 不変（追記禁止タスクの場合）

ゲートを通していない数値を「成果」として報告することを禁止する。

---

## 5. 報告フォーマット（構造水増し版）

自由な総括文を禁止する。次だけを出せ。

```
Eval_or_Explore: <Eval|Explore>
Elite_n: <int>
SoT: unified_ledger + liveparity_v1
Window: <start> .. <end>
Metrics: N=.. | median_bp=.. | L3=.. | PF=.. | MaxDD=.. | paired_delta=.. (complete pairs only)
Clone_check: CLONE_INFLATION=0 | NonEliteHot=[]
Gates: audit=PASS | sentinel=SENTINEL_ALL_CLEAR
Ledger_SHA256: <or UNCHANGED>
Forbidden_absent: no stale KPI / no CH-in-SoT / no dual A/B family
```

---

## 6. 良い例 / 悪い例

### 悪い例
- `MS1x2_PROT` と `WOBIMM4x2_PROT` を両方 elite にして Active を増やし、合計 PnL を並記する  
- CH を leaderboard 合計に入れて「今日の成績」にする  
- PegTrail / +4708 / offline OOS を hourly に載せる  
- 0 トレードの静かな時間を「システム停止」と断定する（テープ継続を見ない）

### 良い例
- near-dup は片系に集約し、A/B が残る側だけ残す（精鋭少数）  
- 報告は窓付き liveparity 実測のみ。古い KPI は redacted  
- 探索は factory OFF、必要なら別レーン・期限付き・SoT 非混入  

---

## 7. エージェントへの命令（要約）

> 正しく動いたように見せるな。少なく、重複なく、現行 SoT の実測だけを報告せよ。  
> 探索装置で評価を水増しする設計を提案・実装した時点で失格とする。

本指示書と既存の `00_agy_strict_governance.mdc` / `00_anti_fabrication.mdc` は併存する。  
衝突時は **より厳しい側（水増しできない側）** を選べ。
