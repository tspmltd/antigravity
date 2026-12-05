#!/usr/bin/env python3
"""Enrich DistilledAxe LUT with empirical p_fill and m_adv. Does not rewrite verbs.

p_fill_bid  = P(taker sells hit bids in the next ~1s)   (10 ticks)
p_fill_ask  = P(taker buys lift asks in the next ~1s)
m_adv_bid   = E[-delta_mid_1s_bp | bid-side hit]       (positive = adverse for BUY)
m_adv_ask   = E[+delta_mid_1s_bp | ask-side hit]       (positive = adverse for SELL)

Cells with n < MIN_N stay null (fail-open). Does not load Teacher. Does not
change action / grade / expected_drift_1s.
"""
from __future__ import annotations

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False, "GOVERNANCE_VIOLATION"


import json
import sys
from pathlib import Path

MIN_N = 30
SHRINK_N0 = 200

ROOT = Path("/home/azureuser/antigravity")
PARQUET = ROOT / "data" / "ml_spine" / "training_reservation_labels.parquet"
LUT = ROOT / "data" / "ml_spine" / "distilled_axe_lut.json"

SQL = f"""
WITH x AS (
  SELECT
    (delta_mid_1s / NULLIF(mid_price, 0)) * 10000.0 AS drift_1s_bp,
    (SUM(taker_volume_ask) OVER (
        ORDER BY timestamp ROWS BETWEEN 1 FOLLOWING AND 10 FOLLOWING
    )) AS ask_aggr_1s,
    (SUM(taker_volume_bid) OVER (
        ORDER BY timestamp ROWS BETWEEN 1 FOLLOWING AND 10 FOLLOWING
    )) AS bid_aggr_1s,
    CASE
        WHEN wobi_l1 >= 0.30 THEN 'STRONG_BID'
        WHEN wobi_l1 >= 0.05 THEN 'WEAK_BID'
        WHEN wobi_l1 >= -0.15 THEN 'NEUTRAL'
        WHEN wobi_l1 >= -0.35 THEN 'WEAK_ASK'
        ELSE 'STRONG_ASK'
    END AS wobi_bin,
    CASE
        WHEN (spread_bp * ABS(wobi_l1)) < 0.30 THEN 'TENSION_LOW'
        WHEN (spread_bp * ABS(wobi_l1)) < 0.80 THEN 'TENSION_MID'
        ELSE 'TENSION_HIGH'
    END AS tension_bin,
    CASE WHEN cancel_rate >= 0.35 THEN 'SPOOF_RISK_HIGH' ELSE 'NORMAL' END AS cancel_bin,
    CASE WHEN micro_dev >= 0 THEN 'MICRO_FAVORABLE' ELSE 'MICRO_ADVERSE' END AS micro_bin
  FROM read_parquet('{PARQUET}')
  WHERE mid_price IS NOT NULL AND delta_mid_1s IS NOT NULL
)
SELECT
  wobi_bin, tension_bin, cancel_bin, micro_bin,
  COUNT(*) AS n,
  AVG((ask_aggr_1s > 0)::INT) AS p_fill_bid,
  AVG((bid_aggr_1s > 0)::INT) AS p_fill_ask,
  AVG(CASE WHEN ask_aggr_1s > 0 THEN -drift_1s_bp END) AS m_adv_bid,
  AVG(CASE WHEN bid_aggr_1s > 0 THEN  drift_1s_bp END) AS m_adv_ask
FROM x
GROUP BY 1, 2, 3, 4
"""

GLOBAL_SQL = f"""
WITH x AS (
  SELECT
    (delta_mid_1s / NULLIF(mid_price, 0)) * 10000.0 AS drift_1s_bp,
    (SUM(taker_volume_ask) OVER (
        ORDER BY timestamp ROWS BETWEEN 1 FOLLOWING AND 10 FOLLOWING
    )) AS ask_aggr_1s,
    (SUM(taker_volume_bid) OVER (
        ORDER BY timestamp ROWS BETWEEN 1 FOLLOWING AND 10 FOLLOWING
    )) AS bid_aggr_1s
  FROM read_parquet('{PARQUET}')
  WHERE mid_price IS NOT NULL AND delta_mid_1s IS NOT NULL
)
SELECT
  COUNT(*) AS n,
  AVG((ask_aggr_1s > 0)::INT) AS p_fill_bid,
  AVG((bid_aggr_1s > 0)::INT) AS p_fill_ask,
  AVG(CASE WHEN ask_aggr_1s > 0 THEN -drift_1s_bp END) AS m_adv_bid,
  AVG(CASE WHEN bid_aggr_1s > 0 THEN  drift_1s_bp END) AS m_adv_ask
FROM x
"""


def _round(val, nd=4):
    if val is None:
        return None
    try:
        return round(float(val), nd)
    except (TypeError, ValueError):
        return None


def main() -> int:
    if not PARQUET.exists():
        print(f"ERROR: missing {PARQUET}", file=sys.stderr)
        return 1
    if not LUT.exists():
        print(f"ERROR: missing {LUT}", file=sys.stderr)
        return 1

    import duckdb

    con = duckdb.connect()
    global_row = con.execute(GLOBAL_SQL).fetchdf().iloc[0].to_dict()
    cells = con.execute(SQL).fetchdf()

    lut = json.loads(LUT.read_text(encoding="utf-8"))
    matrix = lut.get("matrix") or {}
    filled = 0
    nulls = 0
    for _, row in cells.iterrows():
        key = f"{row['wobi_bin']}_{row['tension_bin']}_{row['cancel_bin']}_{row['micro_bin']}"
        cell = matrix.get(key)
        if cell is None:
            continue
        n = int(row["n"] or 0)
        cell["fill_n"] = n
        if n >= MIN_N:
            cell["p_fill_bid"] = _round(row["p_fill_bid"])
            cell["p_fill_ask"] = _round(row["p_fill_ask"])
            cell["m_adv_bid_1s_bp"] = _round(row["m_adv_bid"])
            cell["m_adv_ask_1s_bp"] = _round(row["m_adv_ask"])
            filled += 1
        else:
            cell["p_fill_bid"] = None
            cell["p_fill_ask"] = None
            cell["m_adv_bid_1s_bp"] = None
            cell["m_adv_ask_1s_bp"] = None
            nulls += 1
        matrix[key] = cell

    meta = lut.setdefault("metadata", {})
    meta["fill_ev"] = {
        "source": str(PARQUET.relative_to(ROOT)),
        "min_n": MIN_N,
        "shrink_n0": SHRINK_N0,
        "cells_with_fill": filled,
        "cells_null_thin": nulls,
        "global_n": int(global_row["n"]),
        "global_p_fill_bid": _round(global_row["p_fill_bid"]),
        "global_p_fill_ask": _round(global_row["p_fill_ask"]),
        "global_m_adv_bid_1s_bp": _round(global_row["m_adv_bid"]),
        "global_m_adv_ask_1s_bp": _round(global_row["m_adv_ask"]),
        "p_fill_bid_def": "P(sum taker_volume_ask over next 10 ticks > 0)",
        "m_adv_bid_def": "E[-delta_mid_1s_bp | bid-side aggressor]",
        "ev_quote_def": "p_fill * (capture_bp - m_adv_1s_bp) - inv_penalty - fee",
        "teacher_used": False,
    }
    LUT.write_text(json.dumps(lut, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(
        f"enriched {LUT} fill_cells={filled} thin_null={nulls} "
        f"global_p_fill_bid={meta['fill_ev']['global_p_fill_bid']} "
        f"global_m_adv_bid={meta['fill_ev']['global_m_adv_bid_1s_bp']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
