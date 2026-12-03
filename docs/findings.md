# Confirmed Findings (fact-only)

Read this file **before** proposing R&D / strategy / gate changes. Entries below are locked facts from scorecards / audit JSONs — not hypotheses. Do not re-propose patterns already marked REJECTED.

Governance for all cited runs: `WIRE=NO` · `ENFORCE=0` · `LIVE=OFF` · `AUTO_APPLY_LIVE=false` unless a LIVE GO flag is separately ACTIVE.

---

## Adoption gates (Stage2 / CF)

- **OOS PASS rule (tape_feature_lab Stage2):** `N≥30 ∧ median_bp>0 ∧ leave_top3_net_bp(L3)>0 ∧ PF>1.2 ∧ p_pnl<0.05`.
- **Cost model:** Maker TP via `HonestPaperBook` + `ToxicFillBias`; SL / horizon force-cross **`FORCE_CROSS=-1.5` bp** (legacy `0.02` / hardcoded Net>+4708 baselines are **stale / unverified**).
- **CF/PASS shorthand (backlog ops line):** `N≥30 ∧ L3>0 ∧ PF>1.2 ∧ p` · same FORCE_CROSS.

Source: `stage2_scorecard_*.json` `pass_rule`; `docs/research_backlog.md` CF/PASS line; CSR-698/699.

---

## Tape Feature Lab — adopted / rejected profiles

### ADOPTED (Stage2 PASS examples; do not regress without new OOS)

| feat | profile | h | N | med | L3 | PF | p | backlog id |
|------|---------|---|---|-----|----|----|---|------------|
| `bollinger_band_reentry` | `maker_patient` | 900 | 33 | 12.37 | 210.47 | 3.48 | 0.0030 | `TF_20261125_bollinger_band_reentry_900_maker_patient` |
| `bollinger_band_reentry` | `maker_patient_wide` | 900 | 31 | 15.03 | 255.55 | 4.15 | 0.0016 | `TF_20261125_bollinger_band_reentry_900_maker_patient_wide` |
| `bollinger_band_reentry` | `maker_repeg_wide` | 900 | 31 | 15.03 | 255.55 | 4.15 | 0.0016 | `TF_20261125_bollinger_band_reentry_900_maker_repeg_wide` |
| `regime_flow_1s` | `maker_patient` | 900 | 38 | 9.08 | 160.86 | 2.31 | 0.0236 | `TF_20261125_regime_flow_1s_900_maker_patient` |
| `regime_flow_1s` | `maker_patient` | 600 | 39 | 11.21 | 145.15 | 2.18 | 0.0280 | `TF_20261124_regime_flow_1s_600_maker_patient` |

LIVE path for TF series uses **`maker_exit_pfill_repeg_wide`** with **`exit_only` P_fill re-peg** (`pfill_theta=0.50`, `repeg_cooldown_s=2.5`) — profile is the operational sibling of Stage2 maker_repeg_wide; do not swap back to fixed 900s/−90bp SL on LIVE without a new GO.

### REJECTED / do-not-rehash (representative)

- Short horizons **60–90s** scalps as primary CF edge: multi-horizon OBSERVE (CSR-535 family) never graduated to ENFORCE; treat as **non-adopted**.
- **Entry-immediate cancel** as alpha: not an adopted Stage2 winner; LIVE entry-wait cancel was previously a no-op (`pass`) until ops_guards — ops cancel is **safety**, not edge.
- Recent Stage2 cards (`stage2_scorecard_20261201_*`): **`n_passed=0`** under current pass_rule — no new OOS promotions from that wave.
- Features that repeatedly fail Stage2 under maker_patient / taker_entry_maker_exit (see backlog `status=fail`) — do not re-queue without a material feature or cost-model change.

---

## Model D / M2 portfolio (offline audit)

| Artifact | Fact |
|----------|------|
| `data/audit/model_d_v2_oos_report.json` | **`overall_verdict=KEEP_V1_ONLY`**. OOS v1: N=83 med=+0.53 L3=+41.82 PF=1.60; v2_A/B/C all worse Total_Net / L3 vs v1 on same OOS slice. |
| `data/audit/m2_plus_model_d_bt.json` | M2×ModelD 1h PnL corr pearson **−0.064** (low); overlap hold same_dir=12 opp_dir=17 on quoted window. |
| `data/audit/inlet_stability_gate_bt.json` | Inlet micro tiers on M2: Tier1+ **`FAIL_SHADOW_ONLY`** (pass-rate ok but not promote); Tier0 baseline only. Offline DuckDB 1t/512MB. |

Do **not** propose Model D v2 promotion while `KEEP_V1_ONLY` stands.

---

## Ops annotations (2026-12-02)

- TF LIVE / dryrun ledgers stamp **`code_tag=tf_ops_v1+<gitshort>`** (env `TF_CODE_TAG` override). Aggregate by `code_tag` so pre/post patches do not mix.
- TF LIVE entry halt: **`FEED_STALE`** when tape lag ≥10s (recover ≤5s hysteresis); **`MAINT`** JST **03:58–04:15**. Discord on state transition only. Does not change fill cost path.

---

## Strict audit — Promotion Gate v2 / NO-GO (2026-12-03)

| Track | Fact | Verdict |
|-------|------|---------|
| Track A Candidate B (`F1∧F2` / `B×FlowDecay`) hybrid taker+maker | Train PF=0.94 (<1.15); 5-Fold WF=3/5; `plateau_3x3_pass=False` | **NO-GO** |
| Track B MM M0–M4 / deep_vol_mm_v2 honest maker BT | Train/OOS PF ≪ 1.15; WF &lt;4/5 under Honest Maker | **NO-GO** |
| Mid-horizon TF 49d (15m/30m archetypes) | CONDITIONAL at best; Gate v2 full pass not met | **NO-GO / CONDITIONAL** |
| Long-horizon TF 730d GMO BTC/JPY F1/F2/F3 (`trials=75`, `HONEST_TAKER`) | gate_pass=0/75; F3 OOS PF=1.279 N=118 but Train/WF/plateau/p_adj FAIL | **NO-GO** |
| Feature Discovery v2 (`trials=125`, `HYBRID_TAKER_MAKER`, 153.5h tape) | gate_pass=0/125; `A_vc_imb_V12` OOS PF=1.356 N=44 sum=+149 but Train/WF/plateau/p_adj FAIL; timer=NO | **NO-GO** |
| Pre-v2 ledger `PASS` (touch-instant / mid-markout era) | `audit_schema_version` absent; no Honest exec fields | **`LEGACY_PRE_HONEST`** quarantine — append-only ledger unchanged; blocked from `active_shadow_rules.json` |
| Promotion Gate v2 | Honest exec ∧ Train∧OOS ∧ WF≥4/5 ∧ 3×3 ∧ oos_net_bp>0 ∧ multiple-testing | Required for `VERIFIED_PASS_V2` only |

Governance lock unchanged: `WIRE=NO` · `ENFORCE=0` · `LIVE=OFF` · `AUTO_APPLY_LIVE=false`. CSR-705.

---

## How to extend

1. Cite artifact path + numeric fields.
2. Mark ADOPTED / REJECTED / OPEN explicitly.
3. Never write proposals here — proposals go to backlog / CSR after checking this file.
