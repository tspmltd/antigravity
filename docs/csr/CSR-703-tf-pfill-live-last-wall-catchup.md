# CSR-703 — TF LIVE `last_wall_ms` シグナル取りこぼし修正（tip-only → 未処理バー走査）

- ts_jst: 2026-11-28T20:24:00+0900
- event: TF_PFILL_LIVE_LAST_WALL_CATCHUP
- product: FX_BTC_JPY
- size_btc: 0.001
- wire: YES（GO_TF_LIVE ACTIVE · confirm gates）
- live: ON（`run_tf_live.py` · maker_exit_pfill_repeg_wide）
- AUTO_APPLY_LIVE: false（tf_dryrun 側）
- Economic_PASS: NO（本CSRは執行バグ修正 · 経済判定の変更なし）
- operator_go: YES（CSR / FIX.me / MEM / GIT 正本化）

## Summary

DRYRUN は `find_start_index` → `process_chunk` で未処理バー全行を評価するが、LIVE `TfLiveEngine.step_latest` は **tip（`i=n-1`）のみ** を見ていた。BB/OVERHEAT 特徴量は **単バー（≈0.2s）インパルス** のため、実効周期 ≈5s の LIVE は高確率で取りこぼす。

再現（2026-11-28）: DRYRUN は 16:05:21 BB / 16:09:00 OVERHEAT を拾い 16:08 / 16:14 にクローズ。LIVE は 15:45:58 `HORIZON_FORCE_CROSS` 以降 `ENTRY_QUOTE` なし（`signals=0`）。閾値・特徴量式・cooldown（2s）・`quote_hold_s=60` は同一で原因ではない。

## Fix（最小差分）

| Item | Value |
| :--- | :--- |
| Engine | `scripts/live/tf_pfill_live/live_engine.py` |
| Runner | `scripts/live/tf_pfill_live/run_tf_live.py` |
| Tests | `tests/test_tf_pfill_live.py` |

1. `TfLiveEngine.last_wall_ms` + `find_start_index` で未処理バーを走査し `last_sig_side/t`・`n_signals` を更新
2. **初回ガード**: `last_wall_ms<=0` のときは tip のみ ingest → tip の `wall_ms` で初期化（リング過去30分を遡って発火しない）
3. OMS `post` は従来どおり flat & `working is None` のとき 1 回；exit / SL / horizon / repeg は tip 維持
4. heartbeat に `n_rows` / `tip_wall_ms` / `last_wall_ms` を追加

非変更: `GO_TF_LIVE.flag` · `gates.py` ロジック · `tf_dryrun` · `experiment_ledger.jsonl`

## Verification

```
pytest tests/test_tf_pfill_live.py → 16 passed
  - mid-chunk 0.2s impulse → ENTRY_QUOTE on cycle 2
  - cold start ignores historical impulses
  - replay 16:05:21 BB / 16:09:00 OVERHEAT → ENTRY_QUOTE
Flat pre-restart: NET_BTC=0 · ACTIVE_ORDERS=0
Restart: PID 3449540 → 3454399
hb: WIRE=YES · LIVE=ON · error=null · n_rows/tip/last_wall advancing
agy-tf-dryrun / agy-unified-dryrun / agy-market-feeder → active（無停止）
ledger SHA (read-only): 9bb31f787117a728d953e1e45bc61ed5b5b96a7fa34d103ed8b6ff6bf84e19c9
```

## Governance

GOV: LIVE=ON · WIRE=YES · lot=0.001 · ENFORCE 非触 · AUTO_APPLY_LIVE=False · Economic_PASS=NO · ledger 非追記 · dryrun/feeder 無停止

## Canonical paths

- `scripts/live/tf_pfill_live/{live_engine,run_tf_live,oms,gates,preflight}.py`
- `tests/test_tf_pfill_live.py`
- FIX.me CSR-703 · MEM §201
