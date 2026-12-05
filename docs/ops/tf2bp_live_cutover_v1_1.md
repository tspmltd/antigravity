# TF2BP LIVE Cutover Plan v1.1

**STATUS:** CUTOVER DONE / MICRO LIVE SOAK RUNNING / 無制限 LIVE NO (2026-10-06 09:16 JST)  
**SOURCE:** Cutover-specific facts (PID 21810, flock gap, stop≠flat, SIGTERM SELL) use the Cursor read-only investigation as primary evidence. M365 re-search across TF2BP / cutover / flock / stop / LONG adopt / PID 21810 did not produce an independent corroborating record.

**GATES:**

| Gate | 判定 |
|------|------|
| State Machine v1.1 | PASS候補 → 新プロセスで `BOOT → RECONCILING → READY_FLAT` を確認 |
| P0修正 | PASS報告 |
| Alpha pin | Frozen（size 0.001） |
| `GO_FOR_CUTOVER_PLAN` | **YES** |
| `GO_FOR_CUTOVER_EXECUTION` | **DONE**（H1–H3 を閉じて実施） |
| 実LIVE試験 | **RUNNING** — 0.001 BTC × 最大20回 |
| 無制限 LIVE | **NO** |

実行結果（2026-10-06 09:15–09:16 JST）:

- 旧 PID 21810 を停止。成功条件は process zero。停止前も停止後も `venue_net=0.0`。SIGTERM 区間の SELL / FLATTEN 行は 0。補償 BUY は出していない。
- 新 PID `52191`、`run_id=62212720dd05`、heartbeat pid 一致、`lock=HELD`、`reconcile_completed=true`、state `READY_FLAT`、venue `0.0`。
- 起動引数は `--size 0.001 --max-trades 20`。

**NON-GOALS:** 無制限 LIVE は開かない。size は 0.001、closed trades は最大 20。
---

## 0. Pre-cutover snapshot (2026-10-06 review, before the stop)

This table is the state before cutover. The running process after cutover is PID 52191.

| Item | Value |
|------|--------|
| Old runner PID | `21810` (started 2026-10-06 05:07 JST) |
| Code loaded | **pre–SM v1.1** (no flock, no SM heartbeat file) |
| `tf2bp_live_runner.lock` | **absent** (old process never acquired it) |
| `tf2bp_live_heartbeat.json` | **absent** |
| systemd | `tf2bp-micro-live.service` active, MainPID=21810 |
| Log note | prior `adopted venue long size=0.001` seen — treat venue as **possibly positioned** |

**Invariant reminder:** Old stopped ≠ FLAT. New must `BOOT → RECONCILING → READY_FLAT | LONG adopt`.

---

## 1. Invariants (must hold for entire cutover window)

```
I1  ¬ (OLD_RUNNER_ACTIVE ∧ NEW_RUNNER_ACTIVE)
I2  active TF2BP LIVE runner ≤ 1
I3  NEW never sends BUY before RECONCILING completes
I4  venue position is SoT; local memory / “we stopped” is never FLAT proof
I5  Cutover stop MUST NOT force flatten (position may remain for LONG adopt)
```

### Critical code fact (gap vs naive flock trust)

- SM v1.1 flock (`data/tf2bp_live_runner.lock`) only serializes **v1.1+ runners**.
- **Old PID 21810 does not hold the lock.**  
  Therefore: **starting NEW while OLD still runs can succeed the flock and create dual runners.**
- Cutover **must** use process-absence gates (pgrep / systemd inactive), not lock-alone.

---

## 2. Required sequence (operator checklist)

### PRE-CHECK (before any stop/start)

- [ ] Disk has SM v1.1 (`tf2bp_live_state_machine.py`, `tf2bp_live_lock.py`, runner lock at start)
- [ ] Alpha pins unchanged (THR/P2/tn6_be5/buy_only/0.001)
- [ ] Watchdog TF2BP path = systemd-only (no Popen) on disk
- [ ] `GO2_TF2BP.flag` + `tf2bp-live.env` present; no unintended `TF2BP_LIVE_STOP.flag`
- [ ] Operator accepts: **cutover ≠ flatten**; remaining inventory is OK
- [ ] **Do not use** `scripts/stop-tf2bp-micro-live.sh` as-is for this cutover  
  (it waits for flatten / errors if venue non-flat — conflicts with I5)

### A. Old runner state

- [ ] Record PID, start time, cmdline (`run_micro_live_soak_csr574 --real`)
- [ ] Confirm single match only (`pgrep -af run_micro_live_soak_csr574`)

### B. Venue position (read-only)

- [ ] `get_positions FX_BTC_JPY` → record `venue_net`, avg entry
- [ ] Expectation classes:
  - `net ≈ 0` → NEW should end READY_FLAT (or ENTRY_HALT if halt flag)
  - `0 < net ≤ 0.001` → NEW should **LONG adopt**, BUY blocked
  - `net > 0.001` or short → NEW → **SAFE_HALT** (no BUY; no auto-flatten)

### C. Open orders (read-only)

- [ ] `getchildorders` ACTIVE for FX_BTC_JPY
- [ ] If any active: resolve/cancel **by operator policy** before NEW start, or accept NEW → SAFE_HALT

### D. Stop OLD — see §8 (ONLY remaining open item before EXECUTION)

Do **not** use `scripts/stop-tf2bp-micro-live.sh` for cutover success.  
Success = **OLD process count == 0**, never venue flat.

### E. Old fully stopped (mandatory gate)

- [ ] `pgrep -af run_micro_live_soak_csr574` → **empty**  ← **hard gate**
- [ ] `systemctl --user is-active tf2bp-micro-live.service` → not `active`
- [ ] unit not in restart loop (`Restart=on-failure`)
- [ ] pidfile stale/absent or PID not alive

### F. Lock + process dual gate before NEW

```
old runner process count == 0
AND
(no holder on tf2bp_live_runner.lock  OR  file absent)
```

Lock alone is **insufficient** (H1: OLD never acquired flock).
### G. Start NEW

- [ ] Only after E+F
- [ ] `systemctl --user start tf2bp-micro-live.service` (or approved wrapper)
- [ ] Confirm **exactly one** new PID

### H. BOOT → RECONCILING (mandatory)

From NEW logs / audit JSONL, require in order:

1. exclusive lock acquired  
2. `state BOOT` / begin reconcile  
3. `RECONCILING`  
4. venue snapshot applied  

**Fail cutover** if any BUY/ORDER_SUBMIT appears before step 4.

### I. Heartbeat identity

- [ ] `data/tf2bp_live_heartbeat.json` exists
- [ ] `hb.pid ==` MainPID of NEW runner
- [ ] `hb.run_id` non-empty and stable for the session
- [ ] `hb.state` ∈ {READY_FLAT, LONG, ENTRY_HALT, SAFE_HALT} after reconcile  
- [ ] Reject stale: hb.pid ≠ process ⇒ not “alive”

### J. Venue SoT vs SM state

| Venue | Required SM state | BUY |
|-------|-------------------|-----|
| flat + no open orders | READY_FLAT (or ENTRY_HALT) | only if READY_FLAT |
| 0.001 LONG | LONG (adopt) | **blocked** |
| unknown / open orders / oversize | SAFE_HALT | **blocked** |

- [ ] `local` must not claim FLAT if venue non-flat
- [ ] Alert `ADOPT_LONG_ON_BOOT` expected when venue long

### K. 実LIVE試験（定義 GO、未実行）

この経路そのものが実LIVE試験である。別の無制限 LIVE は開かない。

```
cutover
  → 新SM確認（run_id / heartbeat identity / BOOT→RECONCILING / venue SoT / READY_FLAT|LONG）
  → 0.001 BTC × 最大20回
```

開始は `GO_FOR_CUTOVER_EXECUTION` の再判定後。現時点は HOLD。

---

## 3. SM v1.1 alignment matrix

| Cutover step | SM / runner guarantee | Doc coverage |
|--------------|----------------------|--------------|
| NEW start lock | `ExclusiveRunnerLock` before strategy | Yes |
| Dual v1.1 | T9/T18 | Yes |
| Dual OLD+NEW | **Not enforced by flock** | **Hazard §4** |
| BOOT→RECONCILE | `begin_reconcile` + `apply_reconcile` before loop | Yes |
| LONG adopt | Case B reconcile | Yes |
| No BUY before reconcile | `entry_allowed=false` until READY_FLAT | Yes |
| Stop ≠ FLAT | NEW does not invent flat | Yes |
| Stop without flatten | NEW `stop()` → SAFE_HALT if positioned | Yes for NEW; **OLD stop script conflicts** |
| Watchdog twin | no Popen for tf2bp | Yes |
| Heartbeat identity | pid+run_id | Yes |

---

## 4. Hazards (blockers / controls)

### H1 — OLD does not hold flock (P0 for naive cutover)

**Risk:** NEW starts while OLD alive → dual BUY.  
**Control:** Hard gate: zero `run_micro_live_soak_csr574` processes before start. Do not rely on lock alone.

### H2 — `stop-tf2bp-micro-live.sh` assumes flatten (P0 vs adopt-LONG cutover)

**Risk:** Script waits for flatten / exits 3 if venue non-flat; fights I5.  
**Control:** Use cutover-specific stop (systemd stop + process absence + **read-only** venue record). Do not require `STOP_OK venue_flat` for cutover success.

### H3 — OLD in-memory flatten-on-SIGTERM (observation, not a compensating trade)

**Risk:** PID 21810 predates SM; SIGTERM may still submit SELL, fill SELL, and change venue position.  
**Control:** During OLD stop, watch these three as facts:

- SELL submit
- SELL fill
- venue position change

If any occur, NEW does **not** send a compensating BUY. NEW starts only at `BOOT → RECONCILING` and adopts the venue state at that moment as SoT (`READY_FLAT` or `LONG adopt`).

### H4 — systemd `Restart=on-failure`

**Risk:** unclean exit respawns during window.  
**Control:** Confirm unit stays down after intentional stop; StartLimit not fighting you.

### H5 — Open orders at cutover

**Risk:** NEW RECONCILE → SAFE_HALT.  
**Control:** PRE-CHECK open orders; accept SAFE_HALT or clear first.

---

## 5. Forbidden during cutover

- Start NEW while OLD process exists  
- Watchdog Popen / manual second `start-tf2bp-micro-live.sh` while live  
- Treat “stopped old runner” as venue FLAT  
- Skip RECONCILING / trade before heartbeat SoT  
- Use flatten-mandatory stop script as the cutover success criterion  
- REAL size &gt; 0.001 / alpha pin changes  

---

## 6. Review verdict (locked 2026-10-06)

| Gate | 判定 |
|------|------|
| State Machine v1.1 | PASS候補 |
| P0修正 | PASS報告 |
| Alpha pin | Frozen |
| `GO_FOR_CUTOVER_PLAN` | **YES** |
| `GO_FOR_CUTOVER_EXECUTION` | **DONE** |
| 実LIVE試験 | **RUNNING** — cutover → 新SM確認 → 0.001 BTC × 最大20回 |
| 無制限 LIVE | **NO** |

HOLD 理由は H1 / H2 / H3 の 3 点。残り作業は OLD stop の運用境界（§8.5）であり、SM 本体の再設計ではない。

---

## 7. Hazards (H1–H3) — acknowledged

| ID | Hazard | Required control |
|----|--------|------------------|
| **H1** | OLD outside flock → OLD+NEW dual possible | NEW start only if `process==0` **and** NEW acquires exclusive lock |
| **H2** | Legacy stop = flatten/flat success | Cutover stop success = `process==0` only; venue flat **not** required |
| **H3** | OLD SIGTERM may SELL submit / SELL fill / change venue position | Watch those three. NEW must not compensate with BUY. `BOOT → RECONCILING` adopts venue SoT as fact |

**Neither LONG-remain nor FLAT-after-old-stop is a cutover failure.**  
Exchange position decides NEW path:

```
venue LONG  → BOOT → RECONCILING → LONG adopt   (BUY blocked)
venue FLAT  → BOOT → RECONCILING → READY_FLAT
```

Cutover must **not** choose which; SM + venue SoT decide.

---

## 8. OLD safe-stop playbook (the only item left to lock before EXECUTION)

**Status:** DESIGN — not executed.  
**Forbidden for cutover:** `scripts/stop-tf2bp-micro-live.sh` as success oracle (flatten/flat required).

### 8.1 Success criteria (unified)

```
OLD_STOP_OK  ⇔  count(run_micro_live_soak_csr574) == 0
                ∧  unit not actively restarting
```

`venue_net == 0` is **observation**, not success.

### 8.2 Pre-stop baseline (read-only)

Record before any stop signal:

1. OLD PID / cmdline / unit MainPID  
2. `venue_net` + avg entry (`get_positions`)  
3. ACTIVE open orders count  
4. Tail marker in `logs/tf2bp_micro_live.log` (line offset / timestamp)

### 8.3 Stop actions (when EXECUTION authorized — not now)

1. Stop monitor unit first (avoid noise).  
2. Stop main unit (`systemctl --user stop tf2bp-micro-live.service`) — expect SIGTERM to OLD.  
3. **Watch window** (parallel, read-only):
   - process still listed?
   - log lines: `FLATTEN`, `SELL`, `send_order`, `exit confirmed`, `adopt`
   - venue_net samples (before vs after process exit)
   - new child orders / executions if any  
4. Wait until process count == 0.  
5. Confirm unit not bouncing (`Restart=on-failure`).  
6. Classify outcome:
   - **Path A — inventory preserved:** venue still LONG (or same net) → NEW expected LONG adopt  
   - **Path B — OLD flattened:** venue FLAT + SELL/flatten evidence → NEW expected READY_FLAT  
   - **Path C — unknown:** venue/API unclear → do **not** start NEW; SAFE ops hold  

### 8.4 NEW start gate (both required)

```
[1] old runner process == 0
[2] NEW run_tf2bp acquires ExclusiveRunnerLock successfully
```

Then verify BOOT → RECONCILING → SoT state (READY_FLAT | LONG | SAFE_HALT) and heartbeat `pid`/`run_id`.

### 8.5 Promotion conditions → re-judge `GO_FOR_CUTOVER_EXECUTION`

HOLD until all four are true. Completion is a re-judgment, not an automatic YES.

```
[x] 旧 stop 手順が「process == 0 成功」に変更済み
    （venue flat は成功条件にしない）

[x] OLD 停止後、NEW 開始前に runner process == 0 を確認した
    （2026-10-06 09:15 JST、runners=0 のあと起動）

[x] OLD SIGTERM 時の SELL submit / SELL fill / venue position 変化を
    監視する手順が明文化済み
    （発生しても NEW は補償 BUY しない）
    実施時: venue 0.0 → 0.0、該当ログ 0 行

[x] NEW は flock 取得後、BOOT → RECONCILING からしか開始しない
    実施時: lock=HELD → boot reconcile READY_FLAT
```

NEW 起動条件は次の論理積だけ:

```
OLD process == 0
AND
NEW exclusive lock acquired
```

flock 取得成功だけでは cutover safety の証明にならない。

### 8.6 実LIVE試験の定義（GO）

次の一連を実LIVE試験そのものとして扱う。定義は GO。実行は未着手で、`GO_FOR_CUTOVER_EXECUTION` は HOLD。

```
cutover
  → 新SM確認
      run_id
      Heartbeat identity
      BOOT → RECONCILING
      venue SoT
      READY_FLAT / LONG
      異常なし
  → 0.001 BTC × 最大20回
```

無制限 LIVE は開かない。size は 0.001、回数は最大 20。

---

## 9. Confirmation (2026-10-06 09:16 JST)

- H1–H3 closed, then cutover executed
- Old PID 21810 stopped. Success = process zero. venue 0.0 → 0.0. No SELL/FLATTEN lines. No compensating BUY
- New PID 52191, run_id `62212720dd05`, heartbeat pid match, READY_FLAT, reconcile completed
- Micro LIVE soak is the running service: size 0.001, max 20 closed trades
- Runner count = 1. Monitor active. Unlimited LIVE remains NO  
