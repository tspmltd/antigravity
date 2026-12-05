#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Daily InventoryHazard separation report (danger p>=0.65 vs safe).

Governance: WIRE=NO / ENFORCE=0 / LIVE=OFF / AUTO_APPLY_LIVE=False
DuckDB: threads=1, memory_limit=1GB
Append-only: data/audit/daily_ih_separation.jsonl
"""
from __future__ import annotations

import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

JST = timezone(timedelta(hours=9))
LEDGER = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
LUT_PATH = ROOT / "data" / "config" / "distilled_policy_lut.json"
OUT_PATH = ROOT / "data" / "audit" / "daily_ih_separation.jsonl"
EXIT_P = 0.65


def _is_hardstop(exit_tag: str) -> int:
    t = str(exit_tag or "")
    if t.startswith("SL "):
        return 1
    if "PROT_CAP" in t or "HARD_STOP" in t.upper():
        return 1
    return 0


def _load_rows(cut: datetime) -> List[Dict[str, Any]]:
    from antigravity.quant_pipeline.distilled_policy import (
        DistilledPolicyLUT,
        continuation_ev_bp,
    )

    lut = DistilledPolicyLUT(LUT_PATH)
    assert lut.hazard_valid, f"LUT_INVALID:{lut._load_error}"
    rows: List[Dict[str, Any]] = []
    if not LEDGER.exists():
        return rows
    for line in LEDGER.open(encoding="utf-8"):
        if not line.strip():
            continue
        r = json.loads(line)
        t = r.get("exit_time") or r.get("time")
        try:
            dt = datetime.fromisoformat(str(t))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=JST)
            else:
                dt = dt.astimezone(JST)
        except Exception:
            continue
        if dt < cut:
            continue
        hold = float(r.get("hold_s") or r.get("hold_sec") or 0.0)
        mae = float(r.get("mae_bp") or 0.0)
        mfe = float(r.get("mfe_bp") or 0.0)
        ret = float(r.get("ret_bp") or 0.0)
        ev = lut.evaluate_inventory_hazard(hold, mae, mfe)
        p = float(ev["p_hardstop"])
        cev = continuation_ev_bp(p, expected_recovery_bp=max(0.0, mfe))
        rows.append(
            {
                "hold_s": hold,
                "ret_bp": ret,
                "is_hardstop": _is_hardstop(str(r.get("exit_tag") or "")),
                "p_hardstop": p,
                "continuation_ev_bp": cev,
            }
        )
    return rows


def _sep_table(rows: List[Dict[str, Any]], where_hold_ge10: bool) -> List[Dict[str, Any]]:
    import duckdb

    if not rows:
        return []
    tmp = ROOT / "data" / "audit" / ".ih_sep_tmp.jsonl"
    tmp.parent.mkdir(parents=True, exist_ok=True)
    with tmp.open("w", encoding="utf-8") as f:
        for x in rows:
            f.write(json.dumps(x) + "\n")
    con = duckdb.connect()
    con.execute("SET threads TO 1")
    con.execute("SET memory_limit='1GB'")
    con.execute(f"CREATE TABLE t AS SELECT * FROM read_json_auto('{tmp}')")
    wh = "hold_s >= 10.0" if where_hold_ge10 else "1=1"
    q = f"""
    SELECT
      CASE WHEN p_hardstop >= {EXIT_P} THEN 'danger_ge_0.65' ELSE 'safe_lt_0.65' END AS grp,
      count(*)::BIGINT AS n,
      avg(is_hardstop)::DOUBLE AS hardstop_rate,
      sum(is_hardstop)::BIGINT AS hardstop_n,
      avg(ret_bp)::DOUBLE AS mean_pnl_bp,
      sum(ret_bp)::DOUBLE AS sum_pnl_bp,
      avg(p_hardstop)::DOUBLE AS mean_p,
      avg(continuation_ev_bp)::DOUBLE AS mean_cont_ev_bp
    FROM t
    WHERE {wh}
    GROUP BY 1
    ORDER BY 1
    """
    df = con.execute(q).fetchdf()
    out = []
    for _, row in df.iterrows():
        out.append({k: (None if row[k] != row[k] else row[k]) for k in df.columns})
    try:
        tmp.unlink()
    except Exception:
        pass
    return out


def run_report(*, now: Optional[datetime] = None) -> Dict[str, Any]:
    assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False
    now_jst = now or datetime.now(JST)
    rows_24 = _load_rows(now_jst - timedelta(hours=24))
    rows_7d = _load_rows(now_jst - timedelta(days=7))
    doc = {
        "ts_jst": now_jst.isoformat(),
        "exit_p_threshold": EXIT_P,
        "hs_def": 'exit_tag startswith "SL " OR contains PROT_CAP OR HARD_STOP',
        "lut_path": str(LUT_PATH),
        "ledger_path": str(LEDGER),
        "window_24h": {
            "n_all": len(rows_24),
            "n_hold_ge10": sum(1 for x in rows_24 if x["hold_s"] >= 10.0),
            "sep_all": _sep_table(rows_24, False),
            "sep_hold_ge10": _sep_table(rows_24, True),
        },
        "window_7d": {
            "n_all": len(rows_7d),
            "n_hold_ge10": sum(1 for x in rows_7d if x["hold_s"] >= 10.0),
            "sep_all": _sep_table(rows_7d, False),
            "sep_hold_ge10": _sep_table(rows_7d, True),
        },
        "governance_lock": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with OUT_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(doc, ensure_ascii=False) + "\n")
    return doc


def main() -> int:
    doc = run_report()
    raw = json.dumps(doc, ensure_ascii=False, sort_keys=True)
    sha = hashlib.sha256(raw.encode()).hexdigest()[:8]
    print(f"[IH_SEP] ts={doc['ts_jst']}")
    print(f"[IH_SEP] 24h n_all={doc['window_24h']['n_all']} n_hold_ge10={doc['window_24h']['n_hold_ge10']}")
    print(f"[IH_SEP] 24h_hold_ge10 {json.dumps(doc['window_24h']['sep_hold_ge10'], ensure_ascii=False)}")
    print(f"[IH_SEP] 7d n_all={doc['window_7d']['n_all']} n_hold_ge10={doc['window_7d']['n_hold_ge10']}")
    print(f"[IH_SEP] 7d_hold_ge10 {json.dumps(doc['window_7d']['sep_hold_ge10'], ensure_ascii=False)}")
    print(f"[IH_SEP] OUT={OUT_PATH} SHA8={sha}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
