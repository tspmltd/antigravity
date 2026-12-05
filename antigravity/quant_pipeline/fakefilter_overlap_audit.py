"""CSR-536 P7 — Micro Fake-BO vs PEG FakeLiquidityFilter overlap audit (OBSERVE).

定義差があるため「バグ」断定禁止。overlap率を測るだけ。
  Micro: cancel_rate >= 0.55 AND taker_aggressiveness < 0.15
  PEG:   |imb| > 0.40 AND cancel_rate > 0.30 AND taker_total == 0

WIRE=NO · ENFORCE=0 · 軽量・nice推奨。
"""
from __future__ import annotations

import glob
import json
import os
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

JST = timezone(timedelta(hours=9))
BASE = "/home/azureuser/antigravity"
PARQUET = f"{BASE}/data/parquet/orderbook_micro"
OUT = f"{BASE}/data/mm_research/daily"

MICRO_CXL = 0.55
MICRO_TAKER_AGG = 0.15
PEG_IMB = 0.40
PEG_CXL = 0.30


def _micro_fake(row: pd.Series) -> bool:
    cxl = float(row.get("cancel_rate") or 0)
    ta = float(row.get("taker_aggressiveness") or 0)
    return cxl >= MICRO_CXL and ta < MICRO_TAKER_AGG


def _peg_conditions(row: pd.Series) -> Dict[str, bool]:
    """CSR-537: decompose FakeLiquidity zero-fire — which clause kills."""
    cxl = float(row.get("cancel_rate") or 0)
    imb = abs(float(row.get("imbalance") or 0))
    tt = row.get("taker_total")
    if tt is None or (isinstance(tt, float) and np.isnan(tt)):
        tb = float(row.get("taker_volume_bid") or 0)
        ta = float(row.get("taker_volume_ask") or 0)
        tt = tb + ta
    a = imb > PEG_IMB
    b = cxl > PEG_CXL
    c = float(tt) == 0.0
    return {
        "condition_a_imb": a,
        "condition_b_cancel": b,
        "condition_c_no_taker": c,
        "A_and_B": a and b,
        "A_and_C": a and c,
        "B_and_C": b and c,
        "A_and_B_and_C": a and b and c,
    }


def _peg_fake(row: pd.Series) -> bool:
    return bool(_peg_conditions(row)["A_and_B_and_C"])


def _load_recent(max_files: int = 8) -> Optional[pd.DataFrame]:
    paths = sorted(glob.glob(f"{PARQUET}/date=*/*.parquet"))
    if not paths:
        return None
    frames = []
    for p in paths[-max_files:]:
        try:
            cols = None
            df = pd.read_parquet(p)
            need = {"cancel_rate", "imbalance"}
            if not need.issubset(set(df.columns)):
                continue
            frames.append(df)
        except Exception:
            continue
    if not frames:
        return None
    return pd.concat(frames, ignore_index=True)


def run(max_files: int = 8, max_rows: int = 50_000) -> Dict[str, Any]:
    df = _load_recent(max_files=max_files)
    if df is None or len(df) == 0:
        return {
            "status": "NO_DATA",
            "wire": "NO",
            "enforce": 0,
            "note": "orderbook_micro parquet missing or incomplete",
        }
    if len(df) > max_rows:
        df = df.sample(n=max_rows, random_state=42)

    m = df.apply(_micro_fake, axis=1)
    peg_conds = df.apply(_peg_conditions, axis=1, result_type="expand")
    p = peg_conds["A_and_B_and_C"]
    both = m & p
    n = int(len(df))
    n_m, n_p, n_b = int(m.sum()), int(p.sum()), int(both.sum())
    cond_rates = {
        k: round(float(peg_conds[k].mean()), 4) for k in peg_conds.columns
    }
    cond_counts = {k: int(peg_conds[k].sum()) for k in peg_conds.columns}
    out = {
        "csr": "CSR-537",
        "status": "OBSERVE",
        "updated_at": datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST"),
        "n_ticks": n,
        "micro_fake_rate": round(n_m / n, 4) if n else None,
        "peg_fake_rate": round(n_p / n, 4) if n else None,
        "overlap_rate_of_ticks": round(n_b / n, 4) if n else None,
        "overlap_given_micro": round(n_b / n_m, 4) if n_m else None,
        "overlap_given_peg": round(n_b / n_p, 4) if n_p else None,
        "counts": {"micro": n_m, "peg": n_p, "both": n_b},
        "peg_condition_shadow": {
            "rates": cond_rates,
            "counts": cond_counts,
            "purpose": "diagnose FakeSkip=0 — which of A/B/C never co-fire",
            "param_change": False,
        },
        "defs": {
            "micro": f"cxl>={MICRO_CXL} ∧ taker_agg<{MICRO_TAKER_AGG}",
            "peg": f"|imb|>{PEG_IMB} ∧ cxl>{PEG_CXL} ∧ taker_total==0",
            "peg_A": f"|imb|>{PEG_IMB}",
            "peg_B": f"cxl>{PEG_CXL}",
            "peg_C": "taker_total==0",
        },
        "verdict": "DEFINITIONS_DIFFER — not bug-certified; use overlap + A/B/C shadow only",
        "wire": "NO",
        "enforce": 0,
        "bug_claim": False,
        "threshold_change": False,
    }
    os.makedirs(OUT, exist_ok=True)
    path = f"{OUT}/{datetime.now(JST).strftime('%Y-%m-%d')}_csr537_fakefilter_abc_shadow.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
    out["path"] = path
    return out


if __name__ == "__main__":
    r = run()
    print(json.dumps(r, indent=2, ensure_ascii=False))
