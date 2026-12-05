# InventoryHazard LIVE / SHADOW Wiring

generated_at_jst: 2026-11-29T20:02:32+09:00
governance: WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
scope: design-only (no active_rules write in this run)

## 1. Implementation paths

| Role | Path | mtime_jst | bytes |
|--|--|--|--|
| LUT | `data/config/distilled_policy_lut.json` | 2026-11-29T18:05:32+09:00 | 6961 |
| Loader | `antigravity/quant_pipeline/distilled_policy.py` | 2026-11-15T11:15:57+09:00 | 5409 |
| Dryrun exit | `antigravity/quant_pipeline/run_unified_dryrun_platform.py` (`ML_INVENTORY_HAZARD_EXIT`) | — | — |
| Trainer / CSR-521 | `scripts/research/ml_auto_trainer.py` (`evaluate_inventory_hazard_family`) | 2026-11-24T07:26:39+09:00 | 32983 |
| SHADOW CF | `scripts/research/shadow_counterfactual_1h.py` (`INVENTORY_PREFIXES`) | 2026-11-23T20:51:19+09:00 | 18509 |
| Catalog | `data/config/rule_catalog.json` family=`ML_FAMILY_INVENTORY_HAZARD` | 2026-11-23T08:51:06+09:00 | 44288 |
| Active rules | `data/config/active_shadow_rules.json` | 2026-11-24T00:05:22+09:00 | 284 |
| Digest alias | `scripts/research/hourly_rd_digest.py` `ML_INVENTORY_HAZARD` → InventoryHazard | — | — |

Latest catalog rule_id: `ML_INVENTORY_HAZARD_20261123_085100`
```json
{
  "rule_type": "EXIT_HAZARD",
  "condition": {
    "feature": "hold_sec",
    "op": ">=",
    "threshold": 10.0
  },
  "conditions": [
    {
      "feature": "hold_sec",
      "op": ">=",
      "threshold": 10.0
    },
    {
      "feature": "p_hardstop",
      "op": ">=",
      "threshold": 0.65
    }
  ],
  "family": "ML_FAMILY_INVENTORY_HAZARD",
  "description": "ML continuous policy (ML_INVENTORY_HAZARD_20261123_085100)",
  "lut_path": "data/config/distilled_policy_lut.json"
}
```

## 2. Formula / LUT schema

LUT top keys: ['schema_version', 'updated_at_jst', 'governance_lock', 'target_env', 'reservation_skew', 'inventory_hazard', 'entry_veto_enabled']
`updated_at_jst`: 2026-11-29T18:05:32.864534+09:00
`governance_lock`: {"WIRE": "NO", "ENFORCE": 0, "LIVE": "OFF", "AUTO_APPLY_LIVE": false}
`entry_veto_enabled`: False

### inventory_hazard
- `default_p_hardstop`: 0.0
- `exit_p_threshold`: 0.65
- `hold_edges`: [10.0, 20.0, 30.0]
- `dd_edges`: [1.0, 2.0, 3.5]
- `mfe_rec_edges`: [0.5, 1.0, 2.0]
- `table_n`: 64
- train `features`: ["cancel_velocity_qty_1s", "cancel_velocity_qty_3s", "cancel_velocity_cnt_1s", "cancel_spike_no_taker", "book_replenish_ratio", "book_regen_vs_evaporate", "liquidity_evaporate_tail", "queue_depletion_rate_bid", "queue_depletion_rate_ask", "micro_dev_delta_rate", "micro_dev", "spread_bp", "l1_ratio", "hold_sec", "drawdown_bp", "mfe_recovery_bp"]

### Hot-path inference (`DistilledPolicyLUT`)
1. Inputs (trade-native): `hold_sec`, `drawdown_bp`, `mfe_recovery_bp`
   - aliases in CF: `hold_sec←hold_s`, `drawdown_bp←mae_bp`, `mfe_recovery_bp←mfe_bp`
2. Bucket each dim with edges → key `"h:d:m"`
3. `p_hardstop = table[key].p_hardstop` else `default_p_hardstop`
4. `should_hazard_exit`:
   - require `10.0 <= hold_sec <= 30.0`
   - return `(p_hardstop >= exit_p_threshold, p_hardstop)` with threshold default `0.65`

### CSR-521 / CF residual EV accounting (`shadow_counterfactual_1h.py`)
- InventoryHazard CF is early-exit CF (not entry-veto):
  - `VIRTUAL_EXIT_BP = -2.0`
  - `FORCE_CROSS_SLIP_BP = -1.5`
  - virtual exit mark = `VIRTUAL_EXIT_BP + FORCE_CROSS_SLIP_BP`
  - `saved_bp = sum(virtual_exit_mark - ret_bp)` on triggered fills
  - `bad_skip = #{delta < 0}`
- Legacy trainer conditions (pre-LUT continuous): `hold_sec>=15` ∧ `drawdown_bp>=2.0` ∧ `mfe_recovery_bp<=0.5`

### Continuation EV_t (LIVE design definition)
On each hold tick t:
```
p_t = inventory_hazard_p(hold_sec_t, drawdown_bp_t, mfe_recovery_bp_t)
E_hardstop_cost_bp := |virtual_exit_mark|   # 3.5 bp under current CF constants
E_recover_bp := max(0, mfe_recovery_bp_t)   # observed recovery so far; no fixed TP
Continuation_EV_t := (1 - p_t) * E_recover_bp - p_t * E_hardstop_cost_bp
```
Conditional Unwind if `p_t >= 0.65` OR `Continuation_EV_t < 0`.
No fixed 900s horizon. No fixed -90bp SL.

## 3. SHADOW reconnection procedure (ENFORCE=0 observe-only)

Current `active_shadow_rules.json`:
```json
{
  "schema_version": "1.0",
  "target_env": "UNIFIED_DRYRUN_SHADOW",
  "governance_lock": {
    "WIRE": "NO",
    "ENFORCE": 0,
    "LIVE": "OFF",
    "AUTO_APPLY_LIVE": false
  },
  "updated_at_jst": "2026-11-24T00:05:22.963322+09:00",
  "active_rules": [],
  "disabled_rules": []
}
```

**This run does NOT mutate active_rules.** To resume UNIFIED_CF Trig/Saved_bp/BadSkip% for InventoryHazard only:

1. Keep `governance_lock` unchanged:
   - `WIRE="NO"`, `ENFORCE=0`, `LIVE="OFF"`, `AUTO_APPLY_LIVE=false`
2. Set `active_rules` to a single EXIT_HAZARD entry copied from catalog `ML_INVENTORY_HAZARD_20261123_085100`:
```json
{
  "rule_id": "ML_INVENTORY_HAZARD_20261123_085100",
  "rule_type": "EXIT_HAZARD",
  "family": "ML_FAMILY_INVENTORY_HAZARD",
  "conditions": [
    {"feature": "hold_sec", "op": ">=", "threshold": 10.0},
    {"feature": "p_hardstop", "op": ">=", "threshold": 0.65}
  ],
  "lut_path": "data/config/distilled_policy_lut.json",
  "enforce": 0
}
```
3. Verify observe-only CF (no experiment_ledger write expected from CF module asserts):
```bash
nice -n 19 ionice -c 3 ./venv/bin/python -m scripts.research.shadow_counterfactual_1h
```
4. Confirm digest alias emits InventoryHazard line with Trig / Saved_bp / BadSkip%.
5. Do not touch `agy-unified-dryrun.service`, feeder, shadow-sync, VR1, or `experiment_ledger.jsonl` during apply.

## 4. LIVE wiring spec (Conditional Unwind → Target)

Fail-Closed. Design-only. Do not set WIRE=YES in this phase.

```
each second while position open:
  feats = {hold_sec, drawdown_bp=max(0,-ret_bp), mfe_recovery_bp}
  if any feat missing/NaN → Target=0 (Fail-Closed)
  p_t, ok = DistilledPolicyLUT.should_hazard_exit(...)
  ContEV_t as above
  if p_t >= 0.65 or ContEV_t < 0 → Target=0 (Conditional Unwind)
  else keep current Target
```

Bridge contract (existing gapcore UDS pattern, e.g. `scripts/live/vr1_gapcore_signal.py`):
- payload `{"target": -1|0|+1, ...}`
- InventoryHazard owns **exit flatten only** (`Target=0`); it does not set direction.
- Abolish TF LIVE fixed 900s / fixed -90bp SL when this path is adopted.
- Non-contact: VR1 LIVE process and `GO_VR1_LIVE.flag` remain untouched.

## 5. Non-goals / locks

- No fixed SL/TP/seconds in this design.
- No AUTO_APPLY_LIVE.
- No ENFORCE=1.
- active_rules write deferred to explicit operator apply after this design doc.


## 6. Implementation status (2026-11-29T20:23:39+09:00)

### SHADOW open
- bak: `data/config/active_shadow_rules.json.bak_20261129`
- active rule: `ML_INVENTORY_HAZARD_20261123_085100` (EXIT_HAZARD, enabled=true, evidence oos_n=33)
- governance_lock unchanged WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=false
- Note: `autonomous_247_loop` / reviewers may rewrite `active_shadow_rules.json`; re-apply if cleared.

### Bridge
- `scripts/live/inventory_hazard_bridge.py` UDS=`/tmp/gapcore_ih.sock` strategy_id=`INVENTORY_HAZARD`
- LUT API: `evaluate_inventory_hazard` + `continuation_ev_bp` + `hazard_valid` Fail-Closed in `distilled_policy.py`
- State machine: FLAT / HOLD (Recovery Protect) / UNWIND_CANDIDATE (irreversible) / never MARKET
- gapcore: `internal/liveconfig/ih.go` + `wobimm_bridge.ValidateTargetMessage` accepts `INVENTORY_HAZARD`
- GO_IH_LIVE required for UDS send; default compute-only
- Current LUT table max p_hardstop=0.0001 → REAL_LUT may not fire; DEMO_P replay proves state machine

### Tests
- `tests/test_inventory_hazard_bridge.py`
- `--self-test-replay`
