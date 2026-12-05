"""
MT5 tick Parquet と Fusion 仮想ログの簡易照合（発注なし・観測のみ）

  PYTHONPATH=. ./venv/bin/python3 -m antigravity.multi_asset.adapters.compare_mt5_vs_fusion \\
      --symbol USDJPY --date 2026-09-25
"""

from __future__ import annotations

import argparse
import glob
import json
import os
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

import pandas as pd

_REPO = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)
PARQUET = os.path.join(_REPO, "data", "parquet")
JST = timezone(timedelta(hours=9))


def _load_table(table: str, date: str, *, max_parts: Optional[int] = None) -> pd.DataFrame:
    paths = sorted(glob.glob(os.path.join(PARQUET, table, f"date={date}", "part_*.parquet")))
    if not paths:
        return pd.DataFrame()
    if max_parts is not None and max_parts > 0:
        paths = paths[-max_parts:]
    frames = [pd.read_parquet(p) for p in paths]
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()


def _count_parts(table: str, date: str) -> int:
    return len(glob.glob(os.path.join(PARQUET, table, f"date={date}", "part_*.parquet")))


def compare(symbol: str, date: str) -> Dict[str, Any]:
    # mt5_tick は全読込（小）。fusion_log は巨大なので件数推定 + 末尾サンプルのみ
    ticks = _load_table("mt5_tick", date)
    fusion_parts = _count_parts("fusion_log", date)
    fusion_sample = _load_table("fusion_log", date, max_parts=2) if fusion_parts else pd.DataFrame()
    out: Dict[str, Any] = {
        "date": date,
        "symbol": symbol,
        "mt5_rows": int(len(ticks)),
        "fusion_parts": fusion_parts,
        "fusion_sample_rows": int(len(fusion_sample)),
        "status": "INCOMPLETE",
    }
    if ticks.empty:
        out["note"] = "mt5_tick parquet なし — recorder を先に回す"
        return out

    sym_ticks = ticks
    if "symbol" in ticks.columns:
        base = symbol.replace("_", "").replace("/", "")
        sym_ticks = ticks[
            ticks["symbol"].astype(str).str.replace("_", "").str.contains(base[:6], case=False, na=False)
        ]
    out["mt5_symbol_rows"] = int(len(sym_ticks))
    if not sym_ticks.empty and "mid" in sym_ticks.columns:
        out["mt5_mid"] = {
            "last": float(sym_ticks["mid"].iloc[-1]),
            "min": float(sym_ticks["mid"].min()),
            "max": float(sym_ticks["mid"].max()),
            "mean_spread_pips": float(sym_ticks["spread_pips"].mean()) if "spread_pips" in sym_ticks else None,
        }
        if "timestamp" in sym_ticks.columns:
            out["mt5_ts_range"] = [float(sym_ticks["timestamp"].min()), float(sym_ticks["timestamp"].max())]

    if fusion_parts == 0:
        out["status"] = "MT5_ONLY"
        out["note"] = "fusion_log なし — BTC Fusion とは別資産。照合は将来 FX Fusion 仮想ログと結合"
        return out

    out["status"] = "BOTH_PRESENT"
    out["note"] = (
        "現状 fusion_log は主に BTC ライン。USDJPY 照合は FX DemandSupply/Fusion 仮想出力を "
        "同スキーマで書き始めた時点で本格化。ここでは件数・時刻レンジのみ。"
    )
    if not fusion_sample.empty and "timestamp" in fusion_sample.columns:
        out["fusion_ts_sample"] = [
            float(fusion_sample["timestamp"].min()),
            float(fusion_sample["timestamp"].max()),
        ]
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--symbol", default="USDJPY")
    ap.add_argument("--date", default=datetime.now(timezone.utc).strftime("%Y-%m-%d"))
    args = ap.parse_args()
    rep = compare(args.symbol, args.date)
    print(json.dumps(rep, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
