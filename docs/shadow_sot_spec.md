# SHADOW SoT Specification (Phase A)

Governance: `WIRE=NO` / `ENFORCE=0` / `LIVE=OFF` / `AUTO_APPLY_LIVE=false`

## Windows

| Stream | Window | Alignment |
|--------|--------|-----------|
| **UNIFIED_CF** (`shadow_counterfactual_1h.py`) | Previous complete hour | Hour-aligned `[HH:00, HH+1:00)` JST |
| **PegTrail** (apex shadow hourly) | Rolling ~60m | Offset window (not hour-aligned; typically `:*42:*`) |

Do not compare PegTrail Net and UNIFIED_CF Remaining Net as if they share the same clock bounds.

## InventoryHazard 1h SoT line (mandatory fields)

Every InventoryHazard CF line MUST include all of:

- `Trig`
- `Saved_bp`
- `Remaining Net`
- `BadSkip%` — when `Trig=0`, emit `0.0% (n=0)`

`Saved_bp` alone is forbidden as a status claim.

Example:

```
**InventoryHazard** (`ML_INVENTORY_HAZARD_…`) 1h UNIFIED_CF: Trig=2件 | Saved=-3.91bp | Remaining Net=-5.58bp | BadSkip%=100.0% (n=2) (SHADOW observe-only) LIVE=OFF
```

## Phase B ContEV dual CF

Same hour-aligned window always emits:

- `Rule_P_ONLY`: `hold>=10 AND p_hardstop>=0.65` (CROSS friction = virtual−2.0 + force_cross−1.5)
- `Rule_CONTEV_OR_P`: hard same as P_ONLY; soft = `hold>=10 AND p<0.65 AND continuation_ev_bp<0` (MAKER friction = virtual−2.0 only)

`ContEV = (1-p)*E_recover - p*E_tail` with `E_tail=3.5bp` (liveparity).

## Phase C LaneB dryrun exit

- `ML_INVENTORY_HAZARD_EXIT_CROSS`: p≥0.65 → cross LIMIT
- `ML_INVENTORY_HAZARD_EXIT_MAKER`: ContEV<0 & p<0.65 → passive LIMIT
- Cum Δ uses `ab_epoch=IH_CONTEV_PHASE_BC_V1` (`data/config/unified_ab_epoch.json`)
- `min_n_for_rollback=30`

## Pin protection

- `shadow_lane_pin: true` rules are preserved by `autonomous_247_loop` (Candidates=0) and skipped by `autonomous_3h_reviewer` AUTO_PURGE.
- Critic-rejected ids are never protected.

## SoT logs

- `data/audit/unified_shadow_eval.jsonl` — RuleHotReload / CF eval / dryrun IH exit events (rotate ~50MB)
- `data/audit/daily_ih_separation.jsonl` — daily danger/safe separation
