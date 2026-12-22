# CSR-710 — Alpha Arena `veto=off / alphacore=on` Separation & R1–R4 Governance Contract（2026-12-22）

**Status:** FIXED / VERIFY · Economic_PASS=NO  
**Authority:** `gapcore-platform-alpha`（本ファイルは antigravity 側ポインタ）

```json
{"wire":"NO","live":"OFF","auto_apply":false,"veto_profile":"off","alphacore_core":"on","arm_live":false}
```

## Summary

- Reverted `entry_guard.go` (`38d2c77` reverting `55ae55e`).
- Fixed MD-only shell regression (`53c0588`): separated `--veto-profile off` (no shared entry/pull GATE) from `--alphacore-core on` (paper runtime active for Arena/SOLE effect SoT).
- Locked `veto_profile=off` in `improve_agent.py` / `arena_auto_promote.py` / launchers (prevent GATE resurrection) and added `candidate_meta.json` emission in `start-alpha-ab-arena.sh`.
- Contracted R1–R4 + failure prohibitions: Audit (`WATCH`) monitors `veto=off / alphacore=on` & config hashes (R2); `AGY` (`RESEARCH`) is observe/propose-only (`09:30/18:00` digest, `ticket <= 3` stop-when-full R4, FALSIFIED pre-check R3); Cold Path `AIRM -> (if USEFUL) cross-model 2x2 with raw inputs (R1) -> Human GO`.

## Canonical

gapcore-platform-alpha  
`docs/ops/alpha_arena_adaptive_strategies_twoway_mm_csr710_20261220.md`

## GOV

WIRE=NO · LIVE=OFF · AUTO_APPLY=false · ARM_LIVE禁止 · Explore≠Effect · 共有GATE復活禁止 · 設定分裂監視 · 同系LLM自己レビュー昇格禁止
