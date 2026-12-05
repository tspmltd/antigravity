#!/usr/bin/env python3
"""Phase 3 — SFV component_pnl daily aggregation (DuckDB).

Builds ANOVA contribution table from 4-lane trades_ledger:

  fbv_bp         = L1 − L0
  sentinel_bp    = L2 − L0
  interaction_bp = L3 − L1 − L2 + L0
  total_bp       = L3 − L0

Outputs:
  data/mm_research/tf2b_sfv_dryrun/component_pnl_daily.jsonl
  data/mm_research/tf2b_sfv_dryrun/component_pnl_daily.parquet
  data/mm_research/tf2b_sfv_dryrun/component_pnl_daily.csv
  data/mm_research/tf2b_sfv_dryrun/sfv_attribution.duckdb  (table component_pnl)

No threshold / wire changes. Observation only.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

JST = timezone(timedelta(hours=9))
OUT = AG / "data" / "mm_research" / "tf2b_sfv_dryrun"
LEDGER = OUT / "trades_ledger.jsonl"
DAILY_JSONL = OUT / "component_pnl_daily.jsonl"
DAILY_PARQUET = OUT / "component_pnl_daily.parquet"
DAILY_CSV = OUT / "component_pnl_daily.csv"
DB_PATH = OUT / "sfv_attribution.duckdb"

LANE_L0 = "TF2B_SFV_CTRL"
LANE_L1 = "TF2B_SFV_L1"
LANE_L2 = "TF2B_SFV_L2"
LANE_L3 = "TF2B_SFV"


def _date_jst(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), JST).strftime("%Y-%m-%d")


def _load_ledger(path: Path = LEDGER) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    rows: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows


def aggregate_daily(
    *,
    ledger_path: Path = LEDGER,
    write_parquet: bool = True,
    date: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """Aggregate lane PnL by JST date and emit component_pnl rows."""
    import duckdb

    rows = _load_ledger(ledger_path)
    payload = []
    for r in rows:
        try:
            ts = float(r.get("ts") or 0)
            lane = str(r.get("lane") or "")
            pnl = float(r.get("pnl_bp") or 0)
        except (TypeError, ValueError):
            continue
        if not lane or ts <= 0:
            continue
        d = _date_jst(ts)
        if date and d != date:
            continue
        payload.append({"ts": ts, "lane": lane, "pnl_bp": pnl, "date": d})

    if not payload:
        return []

    import pandas as pd

    OUT.mkdir(parents=True, exist_ok=True)
    trades_df = pd.DataFrame(payload)
    con = duckdb.connect()
    con.register("trades_raw", trades_df)
    df = con.execute(
        """
        SELECT
          date,
          SUM(CASE WHEN lane = ? THEN pnl_bp ELSE 0 END) AS l0_bp,
          SUM(CASE WHEN lane = ? THEN pnl_bp ELSE 0 END) AS l1_bp,
          SUM(CASE WHEN lane = ? THEN pnl_bp ELSE 0 END) AS l2_bp,
          SUM(CASE WHEN lane = ? THEN pnl_bp ELSE 0 END) AS l3_bp,
          SUM(CASE WHEN lane = ? THEN 1 ELSE 0 END)::INTEGER AS n_l0,
          SUM(CASE WHEN lane = ? THEN 1 ELSE 0 END)::INTEGER AS n_l1,
          SUM(CASE WHEN lane = ? THEN 1 ELSE 0 END)::INTEGER AS n_l2,
          SUM(CASE WHEN lane = ? THEN 1 ELSE 0 END)::INTEGER AS n_l3
        FROM trades_raw
        GROUP BY date
        ORDER BY date
        """,
        [LANE_L0, LANE_L1, LANE_L2, LANE_L3, LANE_L0, LANE_L1, LANE_L2, LANE_L3],
    ).fetchdf()

    out_rows: List[Dict[str, Any]] = []
    for rec in df.to_dict(orient="records"):
        l0 = float(rec["l0_bp"] or 0)
        l1 = float(rec["l1_bp"] or 0)
        l2 = float(rec["l2_bp"] or 0)
        l3 = float(rec["l3_bp"] or 0)
        n1 = int(rec["n_l1"] or 0)
        n2 = int(rec["n_l2"] or 0)
        out_rows.append(
            {
                "date": rec["date"],
                "fbv_bp": round(l1 - l0, 4),
                "sentinel_bp": round(l2 - l0, 4),
                "interaction_bp": round(l3 - l1 - l2 + l0, 4),
                "total_bp": round(l3 - l0, 4),
                "l0_bp": round(l0, 4),
                "l1_bp": round(l1, 4),
                "l2_bp": round(l2, 4),
                "l3_bp": round(l3, 4),
                "n_l0": int(rec["n_l0"] or 0),
                "n_l1": n1,
                "n_l2": n2,
                "n_l3": int(rec["n_l3"] or 0),
                "anova_complete": bool(n1 > 0 or n2 > 0),
                "generated_jst": datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST"),
            }
        )

    with DAILY_JSONL.open("w", encoding="utf-8") as f:
        for row in out_rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    out_df = pd.DataFrame(out_rows)
    con.register("component_pnl", out_df)
    con.execute(f"COPY component_pnl TO '{DAILY_CSV}' (HEADER, DELIMITER ',')")
    if write_parquet:
        con.execute(f"COPY component_pnl TO '{DAILY_PARQUET}' (FORMAT PARQUET)")

    disk = duckdb.connect(str(DB_PATH))
    disk.register("component_pnl_src", out_df)
    disk.execute("CREATE OR REPLACE TABLE component_pnl AS SELECT * FROM component_pnl_src")
    disk.close()
    con.close()
    return out_rows


def main() -> int:
    ap = argparse.ArgumentParser(description="SFV Phase3 component_pnl daily aggregate")
    ap.add_argument("--date", default=None, help="Optional JST date YYYY-MM-DD filter")
    ap.add_argument("--no-parquet", action="store_true")
    args = ap.parse_args()
    rows = aggregate_daily(write_parquet=not args.no_parquet, date=args.date)
    print(json.dumps({"n_days": len(rows), "rows": rows}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
