# Position Survival Model (回復能力 Recovery Capacity) 仕様書

> **文書番号**: CSR-589-POSITION-SURVIVAL-SPEC  
> **制定日**: 2026-10-15  
> **本質的定義**:
> **Recovery Capacity $\ne$ Exit Model。本質的には「Position Survival Model（ポジション生存モデル）」である。**  
> 「未来15秒で上がるか（価格予測）」ではなく、**「売られ始めた時に、その売りを板が吸収できるか？（生存）」** を予測する。  
> PEG2-B（ロング）のみならず、CSR-521（UMM死ぬ在庫検出）の共通基盤となる。

---

## 1. ガバナンス・禁止事項（Strict Locks）

- ❌ **新規アルファ探索禁止**（価格予測・方向性アルファの追加は一切行わない）
- ❌ **TP（Take Profit）最適化禁止**（TP15bp 等の利確パラメータはいじらない）
- ❌ **HardStop 最適化禁止**（固定損切り幅のパラメータ探索・カーブフィッティング禁止）
- ❌ **Entry 閾値調整禁止**（エントリールール・offset比率はいじらない）
- ❌ **実発注・LIVE配線禁止**（`WIRE=NO`, `ENFORCE=0`, `OBSERVE ONLY`）

---

## 2. 教師ラベル定義（未来15秒窓）

観測時刻を $T_0$ とし、$T_0$ の Mid価格を $P_{T_0}$ とする。  
判定窓は **未来15秒間（固定）**。トレンド予測ではなく「崩壊検出」のため15秒で十分。  
相対リターン系列: $R_t = \frac{P_t - P_{T_0}}{P_{T_0}} \times 10^4\text{ (bp)}$  
最大逆行幅: $\text{MAE}_{15} = \min_{t \in [T_0, T_0+15]} R_t$

### 3クラスの定義 (Position Survival State)

| ラベル | 状態名 | 定義条件 | 物理的・市場構造的意味 |
| :---: | :---: | :--- | :--- |
| **$R_0$** | **`RESILIENT`** | $\text{MAE}_{15} > -1.0\text{ bp}$<br>または ($\text{MAE}_{15} \le -1.0\text{ bp}$ かつ 5秒以内に Entry回復) | **売られない、または即座に押し返す**。<br>健全な生存状態（Hold）。 |
| **$R_1$** | **`RECOVER`** | $\text{MAE}_{15} \le -1.0\text{ bp}$ かつ $5\text{s} < \Delta t_{\text{rec}} \le 15\text{s}$ で Entry回復 | **売られる $\to$ 板が吸収して回復する**。<br>健全な押し目（Hold継続）。 |
| **$R_2$** | **`BREAKDOWN`** | $\text{MAE}_{15} \le -1.0\text{ bp}$ かつ 15秒以内に Entryへ戻らない | **売られる $\to$ 回復せず連鎖崩壊する**。<br>生存不能（即時Exit）。 |

---

## 3. 学習特徴量体系（重要度ランク想定）

「売りを吸収できるか？」を直接測定するため、**Sランク（Group C）** を最重要とする。

| ランク | グループ | 特徴量名 | 物理的・流動性的な意味 |
| :---: | :--- | :--- | :--- |
| **Sランク** | **Group C: 吸収能力<br>【最重要仮説】** | **`refill_rate`**<br>**`cancel_rate`**<br>**`refill_cancel_ratio`** | **「売りを板が吸収して再補充するか？ それとも見せ板が逃げて連鎖崩壊するか？」** を直接捉える指標。 |
| **Aランク** | **Group A: 需給方向** | `imbalance`<br>`delta_imbalance`<br>`micro_dev`<br>`delta_micro_dev` | 気配値の瞬間的な歪み・偏り・歪みの解消速度。 |
| **Bランク** | **Group B: 実需フロー** | `taker_buy`<br>`taker_sell`<br>`flow_imbalance`<br>`aggressiveness` | 板を叩きに来ている実弾成行注文の強さと偏り。 |
| **Cランク** | **Group D: 支持板** | `bid_depth_1`<br>`ask_depth_1`<br>`depth_ratio`<br>`total_bid_depth`<br>`total_ask_depth` | 瞬間的なクッションの厚みと厚みの非対称性。 |

---

## 4. モデル出力 & 3段ゲート設計

モデル出力:
$$P(\text{RESILIENT}), \quad P(\text{RECOVER}), \quad P(\text{BREAKDOWN})$$

### 運用ゲート
- **Entry ゲート**:
  $$P(\text{BREAKDOWN}) < 0.15 \quad \text{かつ} \quad P(\text{RESILIENT}) + P(\text{RECOVER}) > 0.85$$
- **Hold ゲート（押し目耐え）**:
  $$P(\text{BREAKDOWN}) < 0.35 \quad \implies \quad \text{ポジション維持（健全な押し目として保持）}$$
- **Exit ゲート（崩壊即脱出）**:
  $$P(\text{BREAKDOWN}) > 0.50 \quad \implies \quad \text{即時成行脱出（Run-2 の -49bp を -6.5bp でカット）}$$
