#!/usr/bin/env python3
"""CSR-583 — Build Research Librarian teacher spine (v1 materialization).

Joins fusion_log_labeled (candidate/decision/realized_pnl) ASOF orderbook_micro
and mm_fill_log (inventory proxy). Computes Inventory CF horizons 10..90s.

GOV: WIRE=NO · ENFORCE=0 · AUTO_APPLY=OFF · LIVE=OFF · no new agents.

Gap: production execution_log parquet is absent; provisional execution_id /
candidate_id / run_id are synthesized from timestamp until lake logging lands.
"""
from __future__ import annotations

import json
import math
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
OUT_DIR = ROOT / "data" / "mm_research" / "daily"
TEACHER_DIR = ROOT / "data" / "parquet" / "librarian_teacher_spine"
JST = timezone(timedelta(hours=9))

RUN_BOUNDARY = datetime(2026, 10, 5, 15, 49, 0, tzinfo=JST)
RUN_ID = "run_20261005_1549"
CF_HORIZONS = (10, 20, 30, 45, 60, 90)


def _pearson(xs: List[float], ys: List[float]) -> Optional[float]:
    n = len(xs)
    if n < 10:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx <= 0 or dy <= 0:
        return None
    return num / (dx * dy)


def _spearman(xs: List[float], ys: List[float]) -> Optional[float]:
    def ranks(vals: List[float]) -> List[float]:
        order = sorted(range(len(vals)), key=lambda i: vals[i])
        r = [0.0] * len(vals)
        i = 0
        while i < len(vals):
            j = i
            while j + 1 < len(vals) and vals[order[j + 1]] == vals[order[i]]:
                j += 1
            avg = (i + j) / 2.0 + 1.0
            for k in range(i, j + 1):
                r[order[k]] = avg
            i = j + 1
        return r

    if len(xs) < 10:
        return None
    return _pearson(ranks(xs), ranks(ys))


def build(date: str = "2026-10-05", since_boundary: bool = True) -> Dict[str, Any]:
    import duckdb

    con = duckdb.connect()
    boundary_ms = int(RUN_BOUNDARY.timestamp() * 1000)
    boundary_filter = f"AND timestamp >= {boundary_ms}" if since_boundary else ""

    fusion_g = str(ROOT / f"data/parquet/fusion_log_labeled/date={date}/*.parquet")
    micro_g = str(ROOT / f"data/parquet/orderbook_micro/date={date}/*.parquet")
    fill_g = str(ROOT / f"data/parquet/mm_fill_log/date={date}/*.parquet")

    # Materialize teacher via DuckDB ASOF joins
    sql = f"""
    WITH fusion AS (
      SELECT
        timestamp AS ts_ms,
        lower(action) AS decision,
        action AS candidate,
        realized_pnl AS realized_pnl_bp,
        trend_direction,
        trend_strength,
        regime_tag AS regime,
        pressure_side,
        pressure_score,
        fake_breakout_flag,
        latency_risk_flag,
        final_confidence,
        adverse_warning_flag,
        adverse_risk_score
      FROM read_parquet('{fusion_g}')
      WHERE lower(action) IN ('buy','sell')
        {boundary_filter}
    ),
    micro AS (
      SELECT
        CAST(timestamp AS BIGINT) AS ts_ms,
        mid_price,
        best_bid,
        best_ask,
        CASE WHEN mid_price > 0 THEN ((best_ask - best_bid) / mid_price) * 10000.0 ELSE NULL END AS spread_bp,
        imbalance,
        micro_dev,
        bid_depth_1 AS tip_bid,
        ask_depth_1 AS tip_ask,
        cancel_rate,
        (taker_volume_bid + taker_volume_ask) AS taker_total,
        latency_ms
      FROM read_parquet('{micro_g}')
    ),
    fills AS (
      SELECT
        CAST(ts * 1000 AS BIGINT) AS ts_ms,
        inventory_btc AS inventory_proxy,
        side AS inventory_side,
        realized_pnl_bp AS fill_realized_bp,
        mid AS fill_mid
      FROM read_parquet('{fill_g}')
    ),
    joined AS (
      SELECT
        f.*,
        m.spread_bp,
        m.imbalance,
        m.micro_dev,
        m.tip_bid,
        m.tip_ask,
        m.cancel_rate,
        m.taker_total,
        m.latency_ms,
        m.mid_price AS entry_mid,
        inv.inventory_proxy,
        inv.inventory_side
      FROM fusion f
      ASOF LEFT JOIN micro m ON f.ts_ms >= m.ts_ms
      ASOF LEFT JOIN fills inv ON f.ts_ms >= inv.ts_ms
    )
    SELECT * FROM joined
    ORDER BY ts_ms
    """
    df = con.execute(sql).fetchdf()
    n = len(df)
    if n == 0:
        return {"ok": False, "error": "no fusion decisions", "run_id": RUN_ID}

    # Mid path for CF horizons
    mids = con.execute(
        f"""
        SELECT CAST(timestamp AS BIGINT) AS t, mid_price AS mid
        FROM read_parquet('{micro_g}')
        WHERE mid_price IS NOT NULL
        ORDER BY 1
        """
    ).fetchall()
    ts_arr = [float(t) for t, _ in mids]
    mid_arr = [float(m) for _, m in mids]

    def asof_mid(t_ms: float) -> Optional[float]:
        if not ts_arr:
            return None
        # timestamps in micro are epoch ms
        t = float(t_ms)
        lo, hi = 0, len(ts_arr) - 1
        if t < ts_arr[0]:
            return mid_arr[0]
        if t >= ts_arr[-1]:
            return mid_arr[-1]
        while lo <= hi:
            mid = (lo + hi) // 2
            if ts_arr[mid] <= t:
                lo = mid + 1
            else:
                hi = mid - 1
        return mid_arr[hi]

    def cf_bp(side: str, entry: float, exit_mid: Optional[float]) -> Optional[float]:
        if entry is None or entry <= 0 or exit_mid is None or exit_mid <= 0:
            return None
        if side == "buy":
            return (exit_mid - entry) / entry * 10_000.0
        return (entry - exit_mid) / entry * 10_000.0

    rows: List[Dict[str, Any]] = []
    for i, rec in enumerate(df.to_dict("records")):
        ts_ms = int(rec["ts_ms"])
        side = str(rec["decision"]).lower()
        entry_mid = rec.get("entry_mid")
        actual = float(rec["realized_pnl_bp"] or 0.0)
        cfs: Dict[str, Optional[float]] = {}
        best_h = None
        best_v = None
        for h in CF_HORIZONS:
            mid_h = asof_mid(ts_ms + h * 1000.0)
            v = cf_bp(side, float(entry_mid) if entry_mid else 0.0, mid_h)
            cfs[f"cf_{h}s_bp"] = round(v, 4) if v is not None else None
            if v is not None and (best_v is None or v > best_v):
                best_v = v
                best_h = h
        early = None
        if best_v is not None:
            # early unwind better if some CF horizon beats actual label
            early = bool(best_v > actual + 1e-9)

        # hold ladder candidate (NOT a fixed rule — research label only)
        inv = rec.get("inventory_proxy")
        age_proxy = None
        ladder = None
        if inv is not None:
            ainv = abs(float(inv))
            if ainv < 0.0015:
                ladder = "L0_candidate"
            elif ainv < 0.003:
                ladder = "L1_candidate"
            else:
                ladder = "L2_candidate"

        # trend state: strength 1.0 is NOT probability
        strength = rec.get("trend_strength")
        trend_label = None
        if strength is not None:
            s = float(strength)
            if s >= 0.999:
                trend_label = "CLIPPED_NOT_PROB"
            elif s >= 0.7:
                trend_label = "CONTINUE_candidate"
            elif s >= 0.4:
                trend_label = "WEAKEN_candidate"
            else:
                trend_label = "FLIP_or_noise_candidate"

        exec_id = f"{RUN_ID}:exec:{ts_ms}"
        cand_id = f"{RUN_ID}:cand:{ts_ms}:{side}"
        row = {
            "run_id": RUN_ID,
            "execution_id": exec_id,
            "candidate_id": cand_id,
            "ts_ms": ts_ms,
            "ts_jst": datetime.fromtimestamp(ts_ms / 1000.0, JST).isoformat(timespec="seconds"),
            "candidate": rec.get("candidate"),
            "decision": side,
            "realized_pnl_bp": round(actual, 4),
            "inventory_proxy": float(inv) if inv is not None else None,
            "inventory_side": rec.get("inventory_side"),
            "hold_ladder": ladder,
            "inventory_age_sec": age_proxy,
            **cfs,
            "best_cf_horizon_sec": best_h,
            "best_cf_bp": round(best_v, 4) if best_v is not None else None,
            "early_unwind_better": early,
            "spread_bp": float(rec["spread_bp"]) if rec.get("spread_bp") is not None else None,
            "imbalance": rec.get("imbalance"),
            "micro_dev": rec.get("micro_dev"),
            "tip_bid": rec.get("tip_bid"),
            "tip_ask": rec.get("tip_ask"),
            "cancel_rate": rec.get("cancel_rate"),
            "taker_total": rec.get("taker_total"),
            "latency_ms": rec.get("latency_ms"),
            "regime": rec.get("regime"),
            "fakebo_flag": bool(rec.get("fake_breakout_flag")),
            "veto_effective": bool(rec.get("fake_breakout_flag")),  # provisional until council join
            "veto_value_bp": None,  # needs veto_effective decision CF — NULL not 0
            "council_state": None,
            "raw_trend_move": None,
            "prev_direction": None,
            "current_direction": rec.get("trend_direction"),
            "time_since_flip_sec": None,
            "trend_state_label": trend_label,
            "trend_strength_raw": float(strength) if strength is not None else None,
            "adverse_valid": False,
            "adverse_null": True,
            "key_provenance": "provisional_until_execution_log",
        }
        rows.append(row)

    # Factor IC: spread-only vs spread*inventory_proxy (same-run OOS split by time)
    mid_i = n // 2
    train, test = rows[:mid_i], rows[mid_i:]

    def _ic_block(part: List[Dict[str, Any]], name: str) -> Dict[str, Any]:
        y = [r["realized_pnl_bp"] for r in part if r.get("spread_bp") is not None]
        s = [float(r["spread_bp"]) for r in part if r.get("spread_bp") is not None]
        # align inventory
        y2, s2, sx = [], [], []
        for r in part:
            if r.get("spread_bp") is None or r.get("inventory_proxy") is None:
                continue
            y2.append(r["realized_pnl_bp"])
            s2.append(float(r["spread_bp"]))
            sx.append(float(r["spread_bp"]) * abs(float(r["inventory_proxy"])) * 1000.0)
        # loss separation: mean pnl bottom vs top tercile of factor
        def loss_sep(factor: List[float], pnl: List[float]) -> Optional[float]:
            if len(factor) < 30:
                return None
            paired = sorted(zip(factor, pnl), key=lambda z: z[0])
            k = max(1, len(paired) // 3)
            low = sum(p for _, p in paired[:k]) / k
            high = sum(p for _, p in paired[-k:]) / k
            return round(high - low, 4)

        return {
            "split": name,
            "n": len(part),
            "spread_only": {
                "n": len(s),
                "pearson_ic": round(_pearson(s, y), 4) if _pearson(s, y) is not None else None,
                "rank_ic": round(_spearman(s, y), 4) if _spearman(s, y) is not None else None,
                "loss_separation_bp": loss_sep(s, y),
            },
            "spread_x_inventory": {
                "n": len(sx),
                "pearson_ic": round(_pearson(sx, y2), 4) if _pearson(sx, y2) is not None else None,
                "rank_ic": round(_spearman(sx, y2), 4) if _spearman(sx, y2) is not None else None,
                "loss_separation_bp": loss_sep(sx, y2),
            },
        }

    factor_ic = {
        "method": "time_split_half_OOS · same run_id · not rolling24h mix",
        "train": _ic_block(train, "train_first_half"),
        "oos": _ic_block(test, "oos_second_half"),
    }

    early_n = sum(1 for r in rows if r.get("early_unwind_better") is True)
    early_rate = early_n / n if n else None

    # Write JSONL + Parquet
    TEACHER_DIR.mkdir(parents=True, exist_ok=True)
    day_dir = TEACHER_DIR / f"date={date}"
    day_dir.mkdir(parents=True, exist_ok=True)
    jsonl_path = ROOT / "data" / "mm_research" / f"librarian_teacher_spine_{date}.jsonl"
    with jsonl_path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    # parquet via duckdb
    pq_path = day_dir / "part_csr583.parquet"
    con.execute("CREATE OR REPLACE TABLE teacher AS SELECT * FROM read_json_auto(?)", [str(jsonl_path)])
    con.execute(f"COPY teacher TO '{pq_path}' (FORMAT PARQUET)")

    summary = {
        "csr": 583,
        "event": "librarian_teacher_spine_v1",
        "ts_jst": datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S%z"),
        "run_id": RUN_ID,
        "run_boundary_jst": RUN_BOUNDARY.isoformat(),
        "date": date,
        "governance": {
            "WIRE": "NO",
            "ENFORCE": 0,
            "AUTO_APPLY": "OFF",
            "LIVE": "OFF",
            "new_agents": "NOT_REQUIRED",
        },
        "n_rows": n,
        "decision_counts": {
            "buy": sum(1 for r in rows if r["decision"] == "buy"),
            "sell": sum(1 for r in rows if r["decision"] == "sell"),
        },
        "realized_pnl_sum_bp": round(sum(r["realized_pnl_bp"] for r in rows), 3),
        "inventory_proxy_coverage": round(
            sum(1 for r in rows if r.get("inventory_proxy") is not None) / n, 4
        ),
        "micro_spread_coverage": round(
            sum(1 for r in rows if r.get("spread_bp") is not None) / n, 4
        ),
        "early_unwind_better_rate": round(early_rate, 4) if early_rate is not None else None,
        "early_unwind_better_n": early_n,
        "fakebo_flag_true_n": sum(1 for r in rows if r.get("fakebo_flag")),
        "veto_value_bp_status": "NULL_PENDING_council_join",
        "factor_ic": factor_ic,
        "gaps": [
            "production execution_log parquet missing — keys provisional",
            "council veto_value_bp not joined — kept NULL (not coerced to 0)",
            "inventory_age / time_since_flip / raw_trend_move not yet in lake",
            "hold_ladder labels are candidates only — not fixed rules",
        ],
        "artifacts": {
            "jsonl": str(jsonl_path.relative_to(ROOT)),
            "parquet": str(pq_path.relative_to(ROOT)),
            "sql_schema": "antigravity/quant_pipeline/sql/csr583_librarian_teacher_spine.sql",
        },
        "core": (
            "Teacher spine v1: fusion decisions × micro × inventory proxy + CF10..90. "
            "FactorIC OOS spread vs spread×inventory. No AUTO_APPLY."
        ),
    }
    return summary


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    summary = build(date="2026-10-05", since_boundary=True)
    out = OUT_DIR / "2026-10-05_csr583_librarian_teacher_spine_v1.json"
    out.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n")
    (ROOT / "data" / "LIBRARIAN_TEACHER_SPINE_LATEST.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary.get("n_rows") else 1


if __name__ == "__main__":
    raise SystemExit(main())
