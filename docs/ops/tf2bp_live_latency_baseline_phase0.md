# TF2BP LIVE Low-Latency Baseline — Phase 0

**Status:** MEASUREMENT ONLY · no Market Core · no strategy/risk/API behavior change  
**Target path:** TF2BP micro LIVE soak (`run_micro_live_soak_csr574`) — **REST poll, not WebSocket**

## 1. Current data flow

```text
bitFlyer Public REST
  GET /v1/board              ─┐
  GET /v1/executions?count=50 ─┴─ every INTERVAL (default 2.0s)
           │
           ▼
  urllib response body + json.loads          (T0 / T1)
           │
           ▼
  inline extract mid/bid/ask/depth + buy/sell vol  (T2)
           │
           ▼
  TF2BPStrategy.on_tick
      _roll 10s bar → scores / P2 / exit rules     (T3..T5)
           │
           ▼
  TF2BPLiveStateMachine.can_submit_buy|exit        (T6; lifecycle gate; no Fusion)
           │
           ▼
  BitFlyerClient.send_order
      POST /v1/me/sendchildorder                   (T7 → T8 ACK)
```

WebSocket path (`core/tick_stream.py`, `execution/tick_live_trader.py`) exists in the repo but is **not** on the micro-LIVE hot path.

## 2. Code map (A–M)

| ID | Concern | Location | Phase 0 |
|----|---------|----------|---------|
| A | Market receive | `antigravity/quant_pipeline/run_micro_live_soak_csr574.py` `_fetch_board` / `_fetch_exec_vols` | timed |
| B | WS decode | N/A on this path | N/A |
| C | Book update | same runner loop (bids/asks/mid/depth extract) | timed |
| D | Features | `antigravity/strategies/tf2bp_strategy.py` `_roll` / `_scores_at` | timed |
| E/F | Strategy in/out | `TF2BPStrategy.on_tick` | timed |
| G | Fusion / Risk | Fusion absent; SM `can_submit_*` only | T6=SM |
| H | final_signal | `res["action"]` | in T5 |
| I/J | Execution | `BitFlyerClient.send_order` | timed |
| K | ACK | `sendchildorder` HTTP response / acceptance_id | T8 |
| L | Logging | print + JSONL + heartbeat; latency → async JSONL | async |
| M | Shared workers | SHADOW/DRYRUN separate procs, same public API IP | sys metrics observe only |

## 3. Timestamp mapping

| Mark | Meaning | Clock |
|------|---------|-------|
| T0 | HTTP body received (board leg first) | `perf_counter_ns` |
| T1 | JSON parse done | monotonic |
| T2 | book + exec vol extract done | monotonic |
| T3 | after bar roll / feature prep | monotonic |
| T4 | strategy decision gates entry | monotonic |
| T5 | `on_tick` return | monotonic |
| T6 | SM submit gate done | monotonic |
| T7 | immediately before `send_order` | monotonic |
| T8 | order HTTP ACK received | monotonic |

Wall-clock fields (`wall_ns`, `ts_jst`) are logged separately and never mixed into interval math.

## 4. Artifacts

| File | Role |
|------|------|
| `data/mm_research/tf2bp_live_latency_baseline.jsonl` | per-loop / per-order latency records |
| `data/mm_research/tf2bp_live_sys_metrics.jsonl` | CPU/mem/load + coworker flags |
| `scripts/ops/tf2bp_live_latency_baseline_report.py` | offline percentiles / spikes |
| `antigravity/quant_pipeline/live_latency_probe.py` | probe + async writer + sys sampler |

## 5. Market Core insertion boundary (analysis only)

Minimal future swap point: replace `_fetch_board` + `_fetch_exec_vols` behind a read-only market snapshot interface consumed by the same runner loop. Strategy / SM / `send_order` stay unchanged. **Not implemented in Phase 0.**

## 6. Safety

Allowed: timestamps, light correlation ids, async metrics.  
Forbidden: strategy pins, risk, size, API URLs/retry/timeout, WS cutover, SHADOW/DRYRUN redesign.
