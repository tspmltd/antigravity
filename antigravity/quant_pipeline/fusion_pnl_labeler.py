"""FusionDecisionLog.realized_pnl 事後紐付け（ロギング修復のみ · WIRE=NO · ENFORCE=0）。

設計:
  - 意思決定時点では realized_pnl=0 のまま fusion_log へ書く（監査トレース維持）
  - buy/sell のみ horizon 後に mid 前方リターンを教師ラベルとして fusion_log_labeled へ書く
  - 執行パラメータ・approved_weights・ΔW は一切触らない

ラベル定義 (action-aligned bp):
  buy  → (mid_H − mid_0) / mid_0 × 10000
  sell → (mid_0 − mid_H) / mid_0 × 10000
"""
from __future__ import annotations

import glob
import json
import os
import time
from dataclasses import asdict, fields
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from .schema import FusionDecisionLog
from .parquet_logger import ParquetBatchLogger

JST = timezone(timedelta(hours=9))
BASE = "/home/azureuser/antigravity"
PARQUET = f"{BASE}/data/parquet"
DEFAULT_HORIZON_SEC = 30.0
LABEL_SOURCE = "mid_fwd_30s"
TABLE_LABELED = "fusion_log_labeled"


def action_aligned_pnl_bp(action: str, mid0: float, mid_h: float) -> Optional[float]:
    if mid0 <= 0 or mid_h <= 0:
        return None
    raw = (mid_h - mid0) / mid0 * 10000.0
    a = str(action).lower()
    if a == "buy":
        return round(raw, 4)
    if a == "sell":
        return round(-raw, 4)
    return None


class FusionPnlLabeler:
    """Online deferred labeler — schedule on buy/sell, resolve on mid ticks."""

    def __init__(
        self,
        logger: Optional[ParquetBatchLogger] = None,
        horizon_sec: float = DEFAULT_HORIZON_SEC,
        max_pending: int = 80,
    ):
        self.logger = logger
        self.horizon_sec = float(horizon_sec)
        self.max_pending = max_pending
        self._pending: List[Dict[str, Any]] = []
        self.stats = {
            "scheduled": 0,
            "resolved": 0,
            "dropped_stale": 0,
            "wire": "NO",
            "enforce": 0,
        }

    def schedule(self, decision: FusionDecisionLog, mid: float) -> None:
        act = str(decision.action).lower()
        if act not in ("buy", "sell"):
            return
        if mid <= 0:
            return
        rec = asdict(decision)
        rec["_entry_mid"] = float(mid)
        rec["_decision_ts_ms"] = int(decision.timestamp)
        rec["_schedule_wall"] = time.time()
        self._pending.append(rec)
        self.stats["scheduled"] += 1
        if len(self._pending) > self.max_pending:
            drop = len(self._pending) - self.max_pending
            self._pending = self._pending[-self.max_pending :]
            self.stats["dropped_stale"] += drop

    def on_mid(self, mid: float, ts_ms: Optional[int] = None) -> int:
        """Resolve matured pending labels. Returns number resolved."""
        if mid <= 0 or not self._pending:
            return 0
        now_wall = time.time()
        now_ms = int(ts_ms) if ts_ms is not None else int(now_wall * 1000)
        still: List[Dict[str, Any]] = []
        n_ok = 0
        for p in self._pending:
            age = now_wall - float(p.get("_schedule_wall") or 0)
            # also allow ts-based maturity if wall clock skew
            age_ms = now_ms - int(p.get("_decision_ts_ms") or 0)
            matured = age >= self.horizon_sec or age_ms >= self.horizon_sec * 1000
            if not matured:
                still.append(p)
                continue
            pnl = action_aligned_pnl_bp(
                str(p.get("action")),
                float(p.get("_entry_mid") or 0),
                float(mid),
            )
            if pnl is None:
                still.append(p)
                continue
            out = {
                k: v
                for k, v in p.items()
                if not str(k).startswith("_")
            }
            out["realized_pnl"] = float(pnl)
            out["label_horizon_sec"] = self.horizon_sec
            out["label_source"] = LABEL_SOURCE
            out["label_ts"] = now_ms
            if self.logger is not None:
                self.logger.log(TABLE_LABELED, out)
            n_ok += 1
            self.stats["resolved"] += 1
        self._pending = still
        return n_ok


def _load_mid_light(
    date: str, max_parts: int = 120, max_rows: int = 12000
) -> Tuple[np.ndarray, np.ndarray]:
    paths = sorted(glob.glob(f"{PARQUET}/orderbook_micro/date={date}/part_*.parquet"))
    if not paths:
        return np.array([]), np.array([])
    if len(paths) > max_parts:
        idx = np.linspace(0, len(paths) - 1, max_parts).astype(int)
        paths = [paths[i] for i in idx]
    frames = []
    for p in paths:
        try:
            frames.append(pd.read_parquet(p, columns=["timestamp", "mid_price"]))
        except Exception:
            pass
    if not frames:
        return np.array([]), np.array([])
    micro = (
        pd.concat(frames, ignore_index=True)
        .sort_values("timestamp")
        .drop_duplicates("timestamp", keep="last")
    )
    ts = micro["timestamp"].astype(np.int64).to_numpy()
    # fusion timestamps are ms; micro may be ms or sec
    if np.nanmedian(ts) < 1e12:
        ts = (ts * 1000).astype(np.int64)
    mid = micro["mid_price"].astype(float).to_numpy()
    if len(ts) > max_rows:
        ii = np.linspace(0, len(ts) - 1, max_rows).astype(int)
        ts, mid = ts[ii], mid[ii]
    return ts, mid


def _mid_at(ts_ms: np.ndarray, mid: np.ndarray, t_ms: float) -> Optional[float]:
    if len(ts_ms) == 0:
        return None
    j = np.searchsorted(ts_ms, t_ms, side="right") - 1
    if j < 0:
        return None
    return float(mid[j])


def _load_fusion_actions_light(
    date: str, max_parts: int = 150
) -> pd.DataFrame:
    paths = sorted(glob.glob(f"{PARQUET}/fusion_log/date={date}/part_*.parquet"))
    if not paths:
        return pd.DataFrame()
    if len(paths) > max_parts:
        idx = np.linspace(0, len(paths) - 1, max_parts).astype(int)
        paths = [paths[i] for i in idx]
    frames = []
    cols = [f.name for f in fields(FusionDecisionLog)]
    for p in paths:
        try:
            df = pd.read_parquet(p)
            keep = [c for c in cols if c in df.columns]
            frames.append(df[keep])
        except Exception:
            pass
    if not frames:
        return pd.DataFrame()
    df = pd.concat(frames, ignore_index=True)
    df = df.loc[df["action"].astype(str).str.lower().isin(["buy", "sell"])].copy()
    return df


def backfill_day(
    date: str,
    horizon_sec: float = DEFAULT_HORIZON_SEC,
    max_fusion_parts: int = 150,
    max_micro_parts: int = 120,
) -> Dict[str, Any]:
    """Offline light repair → writes one parquet under fusion_log_labeled/date=.

    Does NOT rewrite original fusion_log parts. ENFORCE/weights untouched.
    """
    fus = _load_fusion_actions_light(date, max_parts=max_fusion_parts)
    ts_ms, mid = _load_mid_light(date, max_parts=max_micro_parts)
    out: Dict[str, Any] = {
        "date": date,
        "csr": "CSR-529",
        "horizon_sec": horizon_sec,
        "label_source": LABEL_SOURCE,
        "n_actions_sampled": int(len(fus)),
        "mid_n": int(len(ts_ms)),
        "labeled_n": 0,
        "wire": "NO",
        "enforce": 0,
        "auto_apply": False,
    }
    if fus.empty or len(ts_ms) == 0:
        out["note"] = "no fusion actions or mid series"
        return out

    labeled_rows = []
    for r in fus.itertuples(index=False):
        t0 = int(getattr(r, "timestamp"))
        # normalize to ms
        if t0 < 1e12:
            t0 = int(t0 * 1000)
        m0 = _mid_at(ts_ms, mid, t0)
        mh = _mid_at(ts_ms, mid, t0 + horizon_sec * 1000)
        if m0 is None or mh is None:
            continue
        pnl = action_aligned_pnl_bp(str(getattr(r, "action")), m0, mh)
        if pnl is None:
            continue
        row = {f.name: getattr(r, f.name) for f in fields(FusionDecisionLog)}
        row["realized_pnl"] = float(pnl)
        row["label_horizon_sec"] = horizon_sec
        row["label_source"] = LABEL_SOURCE
        row["label_ts"] = int(t0 + horizon_sec * 1000)
        labeled_rows.append(row)

    out["labeled_n"] = len(labeled_rows)
    if not labeled_rows:
        out["note"] = "mid join produced 0 labels"
        return out

    out_dir = f"{PARQUET}/{TABLE_LABELED}/date={date}"
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"backfill_{int(time.time() * 1000)}.parquet")
    pdf = pd.DataFrame(labeled_rows)
    pdf.to_parquet(path, index=False, compression="snappy")
    out["path"] = path
    out["label_rate_vs_sampled"] = round(len(labeled_rows) / max(1, len(fus)), 4)
    # nonzero rate (librarian definition)
    nz = int((pdf["realized_pnl"].fillna(0) != 0).sum())
    out["nonzero_n"] = nz
    out["nonzero_rate"] = round(nz / len(pdf), 4)
    return out


def main() -> None:
    import argparse

    ap = argparse.ArgumentParser(description="Fusion realized_pnl backfill (logging only)")
    ap.add_argument("--date", type=str, default=None)
    ap.add_argument("--days", type=int, default=2, help="backfill last N calendar days if --date omitted")
    ap.add_argument("--horizon", type=float, default=DEFAULT_HORIZON_SEC)
    args = ap.parse_args()
    now = datetime.now(JST)
    dates = []
    if args.date:
        dates = [args.date]
    else:
        for k in range(args.days):
            dates.append((now - timedelta(days=k)).strftime("%Y-%m-%d"))

    results = []
    for d in dates:
        r = backfill_day(d, horizon_sec=args.horizon)
        results.append(r)
        print(json.dumps(r, ensure_ascii=False))

    out_dir = f"{BASE}/data/mm_research/daily"
    os.makedirs(out_dir, exist_ok=True)
    summary = {
        "csr": "CSR-529",
        "as_of": now.strftime("%Y-%m-%d %H:%M:%S JST"),
        "results": results,
        "wire": "NO",
        "enforce": 0,
        "note": "logging repair only · ΔW/approved_weights untouched",
    }
    path = f"{out_dir}/{now.strftime('%Y-%m-%d')}_csr529_fusion_pnl_backfill.json"
    with open(path, "w") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)
    print("summary", path)


if __name__ == "__main__":
    main()
