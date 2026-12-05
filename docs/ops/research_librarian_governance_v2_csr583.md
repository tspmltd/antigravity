# Research Librarian Governance v2 — CSR-583

**GLOBAL:** WIRE=NO · ENFORCE=0 · AUTO_APPLY=OFF · LIVE=OFF  
**Role:** Research Librarian only — no new agent proliferation.  
**Primary deliverable:** one OOS teacher table joining Inventory · Council · Micro · Execution on `execution_id`.

## Thesis

Do **not** add agents. Complete the teacher that answers:

> Which **state** should have stopped / unwound / vetoed — explained OOS.

Lake remains: `orderbook_micro` ⊥ `fusion_log` ⊥ `execution_log` → Parquet → DuckDB  
Fusion already holds trend direction/strength/regime/pressure/fake-breakout/latency-risk/`realized_pnl`.

## NOT_USEFUL policy

On a NOT_USEFUL lane:

| Forbidden | Allowed |
|-----------|---------|
| hyperparameter tuning | root-cause |
| threshold tuning | ablation |
| new version | metric audit |
| automatic search | feature audit |
| | label redesign |
| | attribution |

## P0 — Factor IC

**Primary:** `spread × inventory_proxy` vs `spread-only`  
**Next candidates:** hold_ladder · inventory_age · inventory_side · Council state  

**Eval:** OOS IC · rank IC · loss separation · EER explainability

## P0 — Inventory

- Fixed-horizon exit **forbidden** as teacher target
- Save CF: 10 · 20 · 30 · 45 · 60 · 90 s
- Goal: classify **STATE** where early unwind helps  
  `P(EARLY_UNWIND_BETTER | state)` — not “how many seconds”

## P0 — FakeBO

- Primary sample: `veto_effective=true` AND `decision ∈ {BUY, SELL}`
- Economic label: `veto_value_bp`
- **Do not** count REDUNDANT veto as economic benefit

## P1 — Trend state

- strength `1.00` must **not** be treated as probability
- Store: `raw_trend_move` · `prev_direction` · `current_direction` · `time_since_flip`
- Research labels: CONTINUE · WEAKEN · FLIP · REACCELERATE

## PEG — STATUS=NOT_USEFUL

Optimization **CLOSED**.

Allowed: Maker Entry ablation · Aging CF · metric audit · opportunity attribution  
Forbidden: PEG_v4 · threshold tuning · promotion

## TrendFollow — STATUS=NOT_USEFUL

Forbidden: ¥400 tuning · 30s tuning  
Allowed: label redesign · tip-pattern interaction · confidence calibration · direction flip attribution

## Fusion teacher

Use: `candidate` · `decision` · `realized_pnl`  
Forbidden: `final_action` alone  

Required keys: `run_id` · `execution_id` · `candidate_id`

## Adverse

Maintain: SHADOW_OFF · NULL · `valid=false`  
Forbidden: NULL→0  
Economic evaluation **before** health gate: forbidden

## Commands

```bash
python3 -m antigravity.quant_pipeline.csr583_research_librarian_governance_v2_lock
```
