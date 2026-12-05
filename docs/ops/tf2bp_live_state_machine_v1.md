# TF2BP LIVE State Machine v1

**STATUS:** DESIGN LOCK (no implementation in this document)  
**DATE:** 2026-10-06  
**BASIS:** Cursor TF2BP LIVE investigation (00:34–05:07 JST incident) + operator design principles  
**NON-GOALS:** Change CSR-499 THR / P2 / tn6_be5. Auto-flatten as Watchdog primary action. Patchwork of 7 independent fixes without this machine.

---

## 0. Incident chain (confirmed, not a single bug)

Four P0s formed one chain:

```
LONG 0.001 open (healthy)
  → no ENTRY/EXIT → log quiet
  → Watchdog: mtime ≥120s = STALL
  → SIGTERM while positioned
  → process restart
  → runner.position = 0 ; strategy.position_side = None
  → no bitFlyer reconcile (accident-era)
  → misread as FLAT
  → BUY 0.001 again
  → venue exposure accumulates
```

When margin exhausted:

```
BUY → -205 Margin insufficient
  → all order exceptions treated retryable
  → BUY retry storm (empty shots)
```

Measured separation (after 00:34):

| Class | Count | Meaning |
|-------|------:|---------|
| REAL BUY attempts | 198 | total submit attempts |
| Successful ENTRY | 9 | real exposure increases |
| -205 / fail | 189 | empty shots after margin exhaustion |
| Successful EXIT | 3 | normal closes |

→ Do **not** describe the incident as “189 add-ons.” Exposure growth = successful ENTRY side; 189 = post-margin storm.

---

## 1. Design principles (locked)

### P1 — Exchange position is the fact of exposure

```
Strategy state
Runner state
Persistent state
        ↓  auxiliary only

bitFlyer actual position (get_positions)
        ↓  FACT of exposure
```

Invariant: after any number of process restarts, if venue net ≠ 0, the system is **never** FLAT.

### P2 — Strategy and Lifecycle are fully separated

**Strategy (TF2BP / CSR-499 pins — DO NOT CHANGE in this incident work):**

```
10s bar close
  → THR 0.55
  → ask > bid (buy_only)
  → P2 ≥ 0.50
  → BUY signal
  → (in position) tn6_be5 exits: be_stop | mom_dead | fade_tp | trail | timeout
```

**Lifecycle / runner decides whether a signal may become an order.**

Strategy never owns restart, kill, flatten authority, or venue truth.

### P3 — Watchdog is separated from Strategy

Forbidden equivalence:

```
no trades = no logs = hang
```

Watchdog may only judge **liveness heartbeat** (explicit periodic hb), never “absence of ENTRY/EXIT.”

### P4 — Restart is not kill/start

LIVE restart is a state transition (see §3). No strategy resume before RECONCILE.

### P5 — -205 is not a transient network error

On this incident path:

```
-205 → ENTRY_HALT → alert → position/margin inspect
```

Never: `-205 → retry BUY`.

### P6 — Flatten authority is NOT Watchdog-primary

Rejected pattern:

```
Watchdog mis-detect → SIGTERM → auto-flatten
```

That would turn the next false STALL into **forced close of a healthy position**.

Flatten requires a separate, explicit safety authority (operator / SAFE_FLATTEN policy), not Watchdog’s first reaction.

---

## 2. Roles

| Role | Owns | Must not own |
|------|------|----------------|
| **Strategy** | signals: buy / exit / hold + reason | orders, restart, flatten, venue truth |
| **Lifecycle (runner)** | order gate, ENTRY_HALT, RECONCILE, adopt | changing THR/P2/tn6_be5 |
| **Watchdog** | process liveness, ENTRY_HALT request, alert | flatten; kill while POSITIONED |
| **systemd** | unit supervision under Lifecycle policy | strategy semantics |
| **Exchange** | actual exposure | — |

---

## 3. States

```
BOOT
  → RECONCILE
  → READY_FLAT | READY_POSITIONED | SAFE_HALT | BLOCKED_MARGIN
      ↓
  RUN_FLAT ⇄ RUN_POSITIONED
      ↓ (anomaly / -205 / operator / watchdog halt request)
  ENTRY_HALT
      ↓
  SAFE_HALT          (positioned: no kill; alert; wait policy)
  or RESTART_ARMED   (only if safe-to-restart predicate true)
      ↓
  RESTART → BOOT → RECONCILE → …
```

### State definitions

| State | Meaning |
|-------|---------|
| **BOOT** | Process start; no strategy orders yet |
| **RECONCILE** | Read `get_positions`; compute venue_net; compare aux states; set exposure fact |
| **READY_FLAT** | venue_net ≈ 0; may arm strategy for entries |
| **READY_POSITIONED** | venue_net ≠ 0 within max size; **ENTRY forbidden**; exit path may run |
| **RUN_FLAT** | Strategy may emit BUY; Lifecycle may submit if gates pass |
| **RUN_POSITIONED** | Strategy may emit exit/hold; **BUY hard-blocked** regardless of signal |
| **ENTRY_HALT** | No new BUY under any signal; exits may still be allowed by policy |
| **SAFE_HALT** | Trading paused; if positioned, **forced kill forbidden**; alert human/ops |
| **BLOCKED_MARGIN** | -205 or equivalent; ENTRY_HALT sticky until margin/position clear |
| **RESTART_ARMED** | Restart allowed only after safe predicate (see §5) |

---

## 4. Exposure fact & gates

### 4.1 Exposure fact (every RECONCILE / before BUY)

```
venue_net = Σ size_BUY − Σ size_SELL   # FX_BTC_JPY
max_size  = 0.001                        # LIVE micro cap
```

| Predicate | Result |
|-----------|--------|
| `abs(venue_net) ≤ ε` | FLAT |
| `ε < abs(venue_net) ≤ max_size` | POSITIONED (adopt; exit-only) |
| `abs(venue_net) > max_size` | **ABNORMAL** → ENTRY_HALT + alert; flatten only via separate authority |

### 4.2 Order gate (Lifecycle)

```
can_submit_BUY =
    state ∈ {RUN_FLAT, READY_FLAT}
    AND not ENTRY_HALT
    AND not BLOCKED_MARGIN
    AND venue_net ≈ 0          # re-check immediately before send
    AND strategy.action == buy
    AND size ≤ max_size

can_submit_SELL_exit =
    state ∈ {RUN_POSITIONED, READY_POSITIONED, ENTRY_HALT?}  # policy: allow exit while halt
    AND strategy.action == exit
    AND venue_net > 0
```

Strategy `action==buy` while POSITIONED is **ignored** (not an error of Strategy; Lifecycle drop).

---

## 5. Restart / Watchdog transitions

### 5.1 Watchdog allowed actions

On suspected stall / down:

1. Require **missing liveness heartbeat** (not missing trades).  
2. Transition request: **ENTRY_HALT** + alert.  
3. If **POSITIONED** → **SAFE_HALT** (do **not** SIGTERM).  
4. If **FLAT** and heartbeat dead → may RESTART_ARMED → restart unit.

### 5.2 Safe-to-restart predicate

```
safe_to_restart =
    ENTRY_HALT
    AND (venue_net ≈ 0 OR policy explicitly allows restart-while-positioned
         with mandatory RECONCILE before any BUY)
```

Default for TF2BP LIVE v1: **prefer no kill while POSITIONED**.  
If process is truly wedged while POSITIONED → SAFE_HALT + human / separate playbook (not auto-flatten).

### 5.3 Post-restart sequence (mandatory)

```
RESTART
  → BOOT
  → RECONCILE          # get_positions = fact
  → adopt / READY_* 
  → clear strategy aux to match fact (or ignore aux until matched)
  → only then RUN_*
```

No BUY before RECONCILE completes.

---

## 6. -205 (Margin insufficient)

```
on order error -205:
  → BLOCKED_MARGIN
  → ENTRY_HALT
  → alert
  → RECONCILE (position + collateral)
  → do not retry BUY
```

Exit / reduce may follow a **separate** policy later; v1 minimum is **stop the storm**.

---

## 7. Flatten authority (separated)

| Actor | Flatten? |
|-------|----------|
| Watchdog | **No** (primary) |
| Strategy | **No** (only exit *signals*) |
| Lifecycle auto on SIGTERM | **No** (rejected for Watchdog-driven kills) |
| Operator / explicit SAFE_FLATTEN playbook | **Yes** |
| Optional future: Lifecycle on confirmed ABNORMAL oversize with dual-key / flag | Design later; not v1 Watchdog path |

Normal strategy exits (`tn6_be5` reasons) remain Strategy→Lifecycle SELL and are **not** “Watchdog flatten.”

---

## 8. Observability (decision vs fill)

Align with existing platform idea: **decision log ≠ execution/fill log**.

Minimum session counters (JSONL):

- `ENTRY_signal` / `ENTRY_submit` / `ENTRY_ok` / `ENTRY_blocked`
- `EXIT_signal` / `EXIT_ok`
- `orphan_open` (ENTRY_ok without EXIT_ok before process death)
- `margin_205_count`
- `reconcile_venue_net` at BOOT
- `watchdog_halt_request` / `safe_halt_positioned`

---

## 9. Implementation sequencing (when coding is allowed)

Do **not** land 7 parallel patches. Ordered slices:

| Slice | Deliverable | Depends |
|------|-------------|---------|
| **S0** | This State Machine v1 LOCK | — |
| **S1** | RECONCILE + BUY gate on venue fact; ENTRY_HALT / BLOCKED_MARGIN | S0 |
| **S2** | Watchdog: hb liveness only; no kill if POSITIONED; ENTRY_HALT+SAFE_HALT | S1 |
| **S3** | Restart path = BOOT→RECONCILE→RUN only | S1–S2 |
| **S4** | -205 → halt/alert (no BUY retry) | S1 |
| **S5** | Persistent aux state (optional) + decision/fill split metrics | S1 |
| **S6** | SAFE_FLATTEN playbook (operator-triggered), never Watchdog-primary | S2 |

CSR-499 strategy pins untouched across all slices.

---

## 10. Explicit rejects

- Watchdog STALL on trade-log silence  
- Restart without RECONCILE  
- Treating aux memory as exposure truth  
- -205 BUY retry loops  
- Auto-flatten as default SIGTERM / Watchdog action  
- Changing THR / P2 / tn6_be5 as “incident fix”

---

## 11. Acceptance (design-level)

v1 is satisfied when all are true **by design**:

1. 30 process restarts cannot invent FLAT if venue holds 0.001.  
2. Strategy can scream BUY while POSITIONED and no order is sent.  
3. Quiet book with healthy hb never causes kill.  
4. POSITIONED + false stall → SAFE_HALT, not flatten.  
5. -205 cannot produce a BUY storm.  
6. CSR-499 entry/exit math unchanged.

---

**LOCK:** TF2BP LIVE State Machine v1 — awaiting operator confirm before any code slice (S1+).
