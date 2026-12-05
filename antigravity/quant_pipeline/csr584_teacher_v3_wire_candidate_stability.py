#!/usr/bin/env python3
"""CSR-584 — Teacher v3: WIRE-candidate stability scan.

Question: where does spread×inventory_age IC ≈ +0.047 live —
which State, which CF horizon, which periods — stably enough
to be a WIRE candidate (WIRE still NO).

No model complexity. No AUTO_APPLY. No threshold search.
"""
from __future__ import annotations

import json
import math
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "data" / "mm_research" / "daily"
V2_JSONL = ROOT / "data" / "mm_research" / "librarian_teacher_spine_v2_2026-10-05.jsonl"
JST = timezone(timedelta(hours=9))

DAYS = ["2026-10-03", "2026-10-04", "2026-10-05"]
MIN_N = 200
CF_HORIZONS = (10, 20, 30, 45, 60, 90)


def _pearson(xs: List[float], ys: List[float]) -> Optional[float]:
    n = len(xs)
    if n < 30:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx <= 0 or dy <= 0:
        return None
    return num / (dx * dy)


def _loss_sep(factor: List[float], pnl: List[float]) -> Optional[float]:
    if len(factor) < 30:
        return None
    paired = sorted(zip(factor, pnl), key=lambda z: z[0])
    k = max(1, len(paired) // 3)
    low = sum(p for _, p in paired[:k]) / k
    high = sum(p for _, p in paired[-k:]) / k
    return high - low


def _spread_bucket(sp: Optional[float]) -> str:
    if sp is None:
        return "NA"
    if sp < 1.0:
        return "S0_lt1"
    if sp < 2.0:
        return "S1_1to2"
    if sp < 4.0:
        return "S2_2to4"
    return "S3_ge4"


def _ladder(age: Optional[float], inv: Optional[float]) -> str:
    ainv = abs(float(inv)) if inv is not None else 0.0
    age_s = float(age) if age is not None else 0.0
    if ainv < 0.0015 and age_s < 30:
        return "L0_candidate"
    if ainv < 0.003 and age_s < 90:
        return "L1_candidate"
    if age_s < 180:
        return "L2_candidate"
    if age_s < 600:
        return "L3_candidate"
    return "L4_candidate"


def _metrics(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    y, s0, sx = [], [], []
    for r in rows:
        if r.get("spread_bp") is None or r.get("inventory_proxy") is None:
            continue
        y.append(float(r["realized_pnl_bp"]))
        s0.append(float(r["spread_bp"]))
        age = float(r.get("inventory_age_sec") or 0.0)
        sx.append(float(r["spread_bp"]) * abs(float(r["inventory_proxy"])) * (1.0 + age / 60.0))
    ic0, ic1 = _pearson(s0, y), _pearson(sx, y)
    ls0, ls1 = _loss_sep(s0, y), _loss_sep(sx, y)
    return {
        "n": len(y),
        "spread_only": {
            "ic": round(ic0, 4) if ic0 is not None else None,
            "loss_sep_bp": round(ls0, 4) if ls0 is not None else None,
        },
        "spread_x_inv_age": {
            "ic": round(ic1, 4) if ic1 is not None else None,
            "loss_sep_bp": round(ls1, 4) if ls1 is not None else None,
        },
        "delta_ic": round((ic1 or 0) - (ic0 or 0), 4) if ic0 is not None and ic1 is not None else None,
        "delta_loss_sep": round((ls1 or 0) - (ls0 or 0), 4)
        if ls0 is not None and ls1 is not None
        else None,
    }


def load_day_rows(date: str) -> List[Dict[str, Any]]:
    """Build lightweight teacher rows for one day via DuckDB ASOF (no CF loop)."""
    import duckdb

    con = duckdb.connect()
    fusion_g = str(ROOT / f"data/parquet/fusion_log_labeled/date={date}/*.parquet")
    micro_g = str(ROOT / f"data/parquet/orderbook_micro/date={date}/*.parquet")
    fill_g = str(ROOT / f"data/parquet/mm_fill_log/date={date}/*.parquet")

    # inventory age via fill event stream
    fills = con.execute(
        f"""
        SELECT CAST(ts * 1000 AS BIGINT) AS ts_ms, event, inventory_btc
        FROM read_parquet('{fill_g}')
        ORDER BY ts_ms
        """
    ).fetchall()
    open_ts = None
    age_idx: List[Tuple[int, float, Optional[float]]] = []
    for ts_ms, event, inv in fills:
        inv_f = float(inv or 0.0)
        ev = str(event or "")
        if ev == "open_or_add" and abs(inv_f) > 1e-12 and open_ts is None:
            open_ts = int(ts_ms)
        if ev == "close" or abs(inv_f) < 1e-12:
            open_ts = None
        age = (int(ts_ms) - open_ts) / 1000.0 if open_ts is not None else None
        age_idx.append((int(ts_ms), inv_f, age))

    def asof_inv(ts_ms: int) -> Tuple[Optional[float], Optional[float]]:
        if not age_idx:
            return None, None
        lo, hi = 0, len(age_idx) - 1
        if ts_ms < age_idx[0][0]:
            return age_idx[0][1], age_idx[0][2]
        if ts_ms >= age_idx[-1][0]:
            return age_idx[-1][1], age_idx[-1][2]
        while lo <= hi:
            mid = (lo + hi) // 2
            if age_idx[mid][0] <= ts_ms:
                lo = mid + 1
            else:
                hi = mid - 1
        return age_idx[hi][1], age_idx[hi][2]

    sql = f"""
    WITH fusion AS (
      SELECT timestamp AS ts_ms, lower(action) AS decision, realized_pnl AS realized_pnl_bp,
             regime_tag AS regime
      FROM read_parquet('{fusion_g}')
      WHERE lower(action) IN ('buy','sell')
    ),
    micro AS (
      SELECT CAST(timestamp AS BIGINT) AS ts_ms,
             CASE WHEN mid_price > 0 THEN ((best_ask-best_bid)/mid_price)*10000.0 END AS spread_bp,
             mid_price
      FROM read_parquet('{micro_g}')
    )
    SELECT f.ts_ms, f.decision, f.realized_pnl_bp, f.regime, m.spread_bp
    FROM fusion f
    ASOF LEFT JOIN micro m ON f.ts_ms >= m.ts_ms
    ORDER BY f.ts_ms
    """
    df = con.execute(sql).fetchdf()
    rows: List[Dict[str, Any]] = []
    for rec in df.to_dict("records"):
        ts = int(rec["ts_ms"])
        inv, age = asof_inv(ts)
        rows.append(
            {
                "ts_ms": ts,
                "decision": rec["decision"],
                "realized_pnl_bp": float(rec["realized_pnl_bp"] or 0.0),
                "regime": rec.get("regime") or "NA",
                "spread_bp": float(rec["spread_bp"]) if rec.get("spread_bp") is not None else None,
                "inventory_proxy": inv,
                "inventory_age_sec": age,
                "hold_ladder": _ladder(age, inv),
                "spread_bucket": _spread_bucket(
                    float(rec["spread_bp"]) if rec.get("spread_bp") is not None else None
                ),
                "date": date,
            }
        )
    return rows


def horizon_scorecard_from_v2() -> Dict[str, Any]:
    """On Oct-5 v2 teacher: actual − cf_h by state; within-day half stability."""
    if not V2_JSONL.exists():
        return {"error": "v2 missing"}
    rows = []
    with V2_JSONL.open(encoding="utf-8") as f:
        for line in f:
            r = json.loads(line)
            rows.append(r)
    half = len(rows) // 2
    windows = {"first_half": rows[:half], "second_half": rows[half:]}

    def h_stats(part: List[Dict[str, Any]]) -> Dict[str, Any]:
        out = {}
        for h in CF_HORIZONS:
            key = f"cf_{h}s_bp"
            deltas = []
            for r in part:
                cf = r.get(key)
                if cf is None:
                    continue
                deltas.append(float(r["realized_pnl_bp"]) - float(cf))
            if len(deltas) < MIN_N:
                out[str(h)] = {"n": len(deltas), "status": "UNDER_N"}
                continue
            mean = sum(deltas) / len(deltas)
            # negative mean ⇒ holding to h beat actual label / aging path
            out[str(h)] = {
                "n": len(deltas),
                "mean_actual_minus_cf_bp": round(mean, 4),
                "sign": "hold_better" if mean < 0 else "actual_better",
            }
        return out

    by_state_h: Dict[str, Dict[str, Any]] = {}
    # top states by n
    state_n = defaultdict(int)
    for r in rows:
        sk = f"{r.get('hold_ladder')}|{_spread_bucket(r.get('spread_bp'))}|{r.get('regime') or 'NA'}"
        r["_state"] = sk
        state_n[sk] += 1
    top_states = [s for s, n in sorted(state_n.items(), key=lambda z: -z[1]) if n >= MIN_N][:12]

    for st in top_states:
        part = [r for r in rows if r["_state"] == st]
        cell = {"n": len(part), "horizons": {}}
        for h in CF_HORIZONS:
            key = f"cf_{h}s_bp"
            d = [
                float(r["realized_pnl_bp"]) - float(r[key])
                for r in part
                if r.get(key) is not None
            ]
            if len(d) < 80:
                cell["horizons"][str(h)] = {"n": len(d), "status": "UNDER_N"}
            else:
                m = sum(d) / len(d)
                cell["horizons"][str(h)] = {
                    "n": len(d),
                    "mean_actual_minus_cf_bp": round(m, 4),
                    "sign": "hold_better" if m < 0 else "actual_better",
                }
        by_state_h[st] = cell

    # within-day horizon sign stability
    w1, w2 = h_stats(windows["first_half"]), h_stats(windows["second_half"])
    stable_h = []
    for h in CF_HORIZONS:
        a, b = w1.get(str(h), {}), w2.get(str(h), {})
        if a.get("sign") and a.get("sign") == b.get("sign") and a.get("sign") == "hold_better":
            stable_h.append(
                {
                    "horizon_sec": h,
                    "first_half": a,
                    "second_half": b,
                    "verdict": "STABLE_HOLD_BETTER",
                }
            )

    return {
        "source": "librarian_teacher_spine_v2_2026-10-05",
        "within_day_windows": {"first_half": w1, "second_half": w2},
        "stable_hold_better_horizons": stable_h,
        "by_state_horizons_top_n": by_state_h,
    }


def scan_stability() -> Dict[str, Any]:
    day_rows: Dict[str, List[Dict[str, Any]]] = {}
    day_global: Dict[str, Any] = {}
    for d in DAYS:
        rows = load_day_rows(d)
        day_rows[d] = rows
        day_global[d] = _metrics(rows)
        # within-day OOS half
        half = len(rows) // 2
        day_global[d]["oos_half"] = _metrics(rows[half:])

    # State × day metrics
    states = set()
    for rows in day_rows.values():
        for r in rows:
            states.add(f"{r['hold_ladder']}|{r['spread_bucket']}|{r['regime']}")

    state_day: Dict[str, Dict[str, Any]] = {}
    for st in states:
        per = {}
        for d, rows in day_rows.items():
            cell = [r for r in rows if f"{r['hold_ladder']}|{r['spread_bucket']}|{r['regime']}" == st]
            m = _metrics(cell)
            per[d] = m
        state_day[st] = per

    # WIRE candidate selection
    candidates = []
    not_stable = []
    for st, per in state_day.items():
        days_ok = []
        details = {}
        for d, m in per.items():
            details[d] = m
            n = m.get("n") or 0
            ic = (m.get("spread_x_inv_age") or {}).get("ic")
            ls = (m.get("spread_x_inv_age") or {}).get("loss_sep_bp")
            ic0 = (m.get("spread_only") or {}).get("ic")
            # prefer interaction beat spread-only on IC or loss_sep
            beat = False
            if ic is not None and ic0 is not None and ic > ic0 and ic > 0:
                beat = True
            if ls is not None and ls > 0 and (ic is None or ic >= 0):
                beat = True
            if n >= MIN_N and beat:
                days_ok.append(d)
        # G2: ≥2 of 3 days
        if len(days_ok) >= 2:
            # G3: at least one day's oos_half positive interaction IC or loss_sep
            oos_ok = False
            for d in days_ok:
                # recompute oos for this state
                rows = [
                    r
                    for r in day_rows[d]
                    if f"{r['hold_ladder']}|{r['spread_bucket']}|{r['regime']}" == st
                ]
                half = len(rows) // 2
                om = _metrics(rows[half:])
                ic = (om.get("spread_x_inv_age") or {}).get("ic")
                ls = (om.get("spread_x_inv_age") or {}).get("loss_sep_bp")
                if (ic is not None and ic > 0) or (ls is not None and ls > 0):
                    oos_ok = True
                    details[f"{d}_oos_half"] = om
            if oos_ok:
                candidates.append(
                    {
                        "state": st,
                        "days_ok": days_ok,
                        "n_days_ok": len(days_ok),
                        "verdict": "WIRE_CANDIDATE",
                        "metrics_by_day": {d: per[d] for d in DAYS},
                        "definition": {
                            "factor": "spread_bp * abs(inventory_proxy) * (1 + inventory_age_sec/60)",
                            "vs": "spread_bp only",
                            "state": st,
                        },
                    }
                )
            else:
                not_stable.append({"state": st, "reason": "G3_OOS_FAIL", "days_ok": days_ok})
        else:
            # only record near-miss with enough n some day
            if any((per[d].get("n") or 0) >= MIN_N for d in DAYS):
                not_stable.append(
                    {
                        "state": st,
                        "reason": "G2_DAY_SIGN_FAIL",
                        "days_ok": days_ok,
                        "ns": {d: per[d].get("n") for d in DAYS},
                    }
                )

    candidates.sort(key=lambda c: (-c["n_days_ok"], c["state"]))
    horizon = horizon_scorecard_from_v2()

    # Attach horizon hint to candidates when state present in v2 scorecard
    h_by_state = horizon.get("by_state_horizons_top_n") or {}
    for c in candidates:
        if c["state"] in h_by_state:
            hs = h_by_state[c["state"]].get("horizons") or {}
            hold_better = [
                int(h)
                for h, v in hs.items()
                if isinstance(v, dict) and v.get("sign") == "hold_better"
            ]
            c["horizons_hold_better_on_oct5"] = hold_better

    return {
        "csr": 584,
        "event": "teacher_v3_wire_candidate_stability",
        "ts_jst": datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S%z"),
        "title": "Teacher v3 — stable State×horizon×period for spread×inv_age",
        "governance": {
            "WIRE": "NO",
            "ENFORCE": 0,
            "AUTO_APPLY": "OFF",
            "LIVE": "OFF",
            "note": "WIRE_CANDIDATE ≠ WIRE enable",
        },
        "question": (
            "Where does +0.047 live — which State, which horizon, which periods — stably?"
        ),
        "gates": {
            "G1_n": MIN_N,
            "G2_days": ">=2 of 3 calendar days same-sign edge",
            "G3_oos_half": "within-day OOS half IC or loss_sep > 0",
            "G4_horizon": "reported separately from Oct-5 v2 CF",
            "G5": "no threshold search",
        },
        "global_by_day": day_global,
        "wire_candidates": candidates,
        "not_stable_sample": not_stable[:20],
        "n_states_scanned": len(states),
        "n_wire_candidates": len(candidates),
        "horizon_scorecard": {
            "stable_hold_better_horizons": horizon.get("stable_hold_better_horizons"),
            "within_day_windows": horizon.get("within_day_windows"),
        },
        "ops_doc": "docs/ops/teacher_v3_wire_candidate_stability_csr584.md",
        "core": (
            "Narrow +0.047 to stable State×horizon×period cells. "
            "Complexity freeze. WIRE still NO."
        ),
    }


def build_lock() -> Dict[str, Any]:
    return {
        "csr": 584,
        "ts_jst": datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S%z"),
        "title": "Teacher v3 WIRE-candidate stability phase",
        "extends": [583],
        "phase": "correlation_to_stable_conditional_edge",
        "target_signal": "spread × inventory_age IC ~ +0.047 (OOS)",
        "axes": ["state", "cf_horizon", "period"],
        "governance": {"WIRE": "NO", "ENFORCE": 0, "AUTO_APPLY": "OFF", "LIVE": "OFF"},
        "forbid": ["model_complexity", "new_factors_before_shortlist", "single_day_promote"],
        "ops_doc": "docs/ops/teacher_v3_wire_candidate_stability_csr584.md",
    }


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    lock = build_lock()
    (OUT / "2026-10-06_csr584_teacher_v3_wire_candidate_stability_lock.json").write_text(
        json.dumps(lock, ensure_ascii=False, indent=2) + "\n"
    )
    print("scanning multi-day stability...", flush=True)
    report = scan_stability()
    path = OUT / "2026-10-06_csr584_teacher_v3_wire_candidate_stability.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    (ROOT / "data" / "TEACHER_V3_WIRE_CANDIDATE_LATEST.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    )
    # slim print
    slim = {
        "csr": 584,
        "n_wire_candidates": report["n_wire_candidates"],
        "wire_candidates": [
            {
                "state": c["state"],
                "days_ok": c["days_ok"],
                "horizons_hold_better_on_oct5": c.get("horizons_hold_better_on_oct5"),
                "metrics": {
                    d: {
                        "n": c["metrics_by_day"][d]["n"],
                        "ic_x": c["metrics_by_day"][d]["spread_x_inv_age"]["ic"],
                        "ls_x": c["metrics_by_day"][d]["spread_x_inv_age"]["loss_sep_bp"],
                        "ic_0": c["metrics_by_day"][d]["spread_only"]["ic"],
                    }
                    for d in DAYS
                },
            }
            for c in report["wire_candidates"][:15]
        ],
        "global_by_day": {
            d: {
                "n": report["global_by_day"][d]["n"],
                "ic_x": report["global_by_day"][d]["spread_x_inv_age"]["ic"],
                "ic_0": report["global_by_day"][d]["spread_only"]["ic"],
                "oos_ic_x": report["global_by_day"][d]["oos_half"]["spread_x_inv_age"]["ic"],
            }
            for d in DAYS
        },
        "stable_horizons": report["horizon_scorecard"]["stable_hold_better_horizons"],
        "WIRE": "NO",
    }
    print(json.dumps(slim, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
