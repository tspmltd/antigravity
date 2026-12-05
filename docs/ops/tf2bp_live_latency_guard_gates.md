# LIVE 低遅延ガード検証項目（測定可能ゲート）

対象: TF2BP micro LIVE REST runner（`run_micro_live_soak_csr574`）  
根拠データ: `tf2bp_live_latency_baseline.jsonl` + `tf2bp_live_sys_metrics.jsonl`

## Layer 1 — 共存プロセス

| ID | 検証 | 測定 | PASS | FAIL |
|----|------|------|------|------|
| C1 | SHADOW 非稼働 | sys `shadow_alive==false` が計測期間の ≥99% | 満たす | 満たさない |
| C2 | DRYRUN 非稼働 | sys `dryrun_alive==false` ≥99% | 満たす | 満たさない |
| C3 | LIVE runner 単一 | `run_micro_live_soak_csr574` PID 数 == 1 | 1 | ≥2 |

## Layer 2 — API 予算

| ID | 検証 | 測定 | PASS | FAIL |
|----|------|------|------|------|
| A1 | 公開API 429 | lat `http_429` 件数 / 全ループ | &lt; 0.1% | ≥ 0.1% または連続 ≥10 |
| A2 | board/exec 失敗 | `fetch_error` 率 | &lt; 1% | ≥ 1% |
| A3 | 私有 reconcile | POS_ALERT `RECONCILE_FAILURE` | 0 / 1h | ≥1 / 1h |

## Layer 3 — ループ周期

| ID | 検証 | 測定 | PASS | FAIL |
|----|------|------|------|------|
| L1 | decision_latency p99 | lat `decision_latency_ms` p99 | ≤ 2000ms（REST 2s 予算内） | &gt; 2000ms |
| L2 | decision_latency p99.9 / max | 同 | 記録し max を明示（ハード停止は運用判断） | max が INTERVAL×3 超で要注意 |
| L3 | heartbeat 鮮度 | hb `timestamp` age | &lt; 10s | ≥ 30s |

## Layer 4 — 発注経路

| ID | 検証 | 測定 | PASS | FAIL |
|----|------|------|------|------|
| E1 | exchange_roundtrip p99 | `exchange_roundtrip_ms` on `order_submit` | ≤ 1000ms | &gt; 1000ms |
| E2 | internal_execution_latency | T7−T0 on order_submit | 記録必須 | 欠測 |
| E3 | ACK 欠落 | order_submit で T8 欠測率 | 0 | &gt; 0 |

## Layer 5 — ホスト資源

| ID | 検証 | 測定 | PASS | FAIL |
|----|------|------|------|------|
| H1 | MemAvailable | sys `mem_available_mb` | ≥ 1200 | &lt; 1200 |
| H2 | load1 | sys `load1` | &lt; vCPU 数 | 持続的に &gt; vCPU |
| H3 | spike×共住相関 | report `spikes_top` | SHADOW/DRYRUN false 時のみ評価 | spike 時に coworker true |

レポート: `scripts/ops/tf2bp_live_latency_baseline_report.py`
