# CSR-704 — TF ops: FEED_STALE/MAINT · code_tag · findings.md

- ts_jst: 2026-12-02T06:48:00+0900
- event: TF_OPS_FEED_STALE_MAINT_CODE_TAG_FINDINGS
- product: FX_BTC_JPY
- AUTO_APPLY_LIVE: false
- Economic_PASS: NO（本CSRは運用ガード・計測・知見正本 · 経済ゲート変更なし）
- operator_go: YES（Phase1 Plan → ユーザー「GO」→ Phase2/3）

## Summary

TF LIVE / DRYRUN の運用欠落3点を最小差分で埋めた。

1. **FEED_STALE / MAINT**: テープ遅延 ≥10s（回復 ≤5s ヒステリシス）および bitFlyer FX 日次メンテ窓 **JST 03:58–04:15** で新規 `ENTRY_QUOTE` 停止＋resting entry キャンセル。Discord は状態遷移時のみ。
2. **`code_tag`**: `tf_ops_v1+<git short>` を `tf_live_events` / closed trades / `tf_dryrun_ledger` に付与。Discord 1h と dryrun report でタグ別 `N/WR/med/L3/PF/sum_bp`。
3. **`docs/findings.md`**: 台帳・スコアカードの確定事実のみ集約。`docs/research_backlog.md` 冒頭に参照導線（FIM 対象 `.mdc` 非接触）。

コスト経路（`HonestPaperBook` / `ToxicFillBias` / `FORCE_CROSS=-1.5`）は不変更。

## Fix（最小差分）

| Item | Path |
| :--- | :--- |
| Guards | `scripts/live/tf_pfill_live/ops_guards.py` |
| Engine | `scripts/live/tf_pfill_live/live_engine.py`（`set_ops_pause` · `entries_paused` · `code_tag` on `_append`/closed） |
| Runner | `scripts/live/tf_pfill_live/run_tf_live.py`（`eval_ops_pause` · Discord ops） |
| Notify | `scripts/live/tf_pfill_live/discord_notify.py`（ops 遷移 · `by_code_tag`） |
| Dryrun | `scripts/research/tf_dryrun/{engine,report_tf_dryrun}.py` |
| Docs | `docs/findings.md` · `docs/research_backlog.md` pointer |
| Tests | `tests/test_tf_pfill_live.py` · `tests/test_tf_dryrun.py` |

非変更: `GO_*` flags · `experiment_ledger.jsonl` · feeder / unified / m2-live · PIN IH

## Verification

```
pytest tests/test_tf_pfill_live.py tests/test_tf_dryrun.py → 31 passed
Flat pre-gate: NET_BTC=0 · ACTIVE_ORDERS=0
GO_TF_LIVE=STOPPED → run_tf_live 武装再起動なし（process 既停止）
agy-tf-dryrun restart → cycle≥1 err=None
agy-market-feeder / agy-unified-dryrun / agy-m2-live → active（無停止）
SENTINEL_ALL_CLEAR · FIM UnauthorizedChanges=0
experiment_ledger SHA 不変:
  0ed0cf21e33fc1052de687748d60a4dc0e01be77f5c5828bd611e1cd535f857b
code_tag runtime sample: tf_ops_v1+b506eef
```

## Companion facts（findings に記録 · 本CSRで昇格なし）

| Artifact | Verdict |
| :--- | :--- |
| `data/audit/model_d_v2_oos_report.json` | `KEEP_V1_ONLY` |
| `data/audit/inlet_stability_gate_bt.json` | Tier1+ `FAIL_SHADOW_ONLY` |

## Governance

GOV: GO_TF_LIVE=STOPPED · WIRE default NO until separate GO · ENFORCE=0 · AUTO_APPLY_LIVE=False · Economic_PASS=NO · ledger 非追記 · dryrun/feeder/m2 無停止（dryrunのみ安全再起動）

## Canonical paths

- `scripts/live/tf_pfill_live/{ops_guards,live_engine,run_tf_live,discord_notify}.py`
- `scripts/research/tf_dryrun/{engine,report_tf_dryrun}.py`
- `docs/findings.md` · `docs/research_backlog.md`
- FIX.me CSR-704 · MEM §202
