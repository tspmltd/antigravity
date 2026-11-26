#!/usr/bin/env python3
"""Build continuous 1m/5m/1h OHLCV bars from executions + orderbook spreads.

WIRE=NO / ENFORCE=0 / LIVE=OFF / AUTO_APPLY_LIVE=False
Does NOT touch experiment_ledger.jsonl or live services.
"""

from __future__ import annotations

import argparse
import json
import os
import resource
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import duckdb
import numpy as np
import pandas as pd

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

ROOT = Path(__file__).resolve().parents[3]
DEFAULT_EXEC = ROOT / "data" / "market_feeder" / "executions.jsonl"
DEFAULT_OB = ROOT / "data" / "parquet" / "orderbook_micro"
DEFAULT_OUT = ROOT / "data" / "mm_research" / "mid_horizon_lab"
JST = timezone(timedelta(hours=9))
MS_PER_MIN = 60_000
GAP_REPORT_MIN_MS = 5 * MS_PER_MIN  # report gaps >= 5 minutes


def _rss_mb() -> float:
    # Linux: ru_maxrss is KB
    return float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) / 1024.0


def parse_exec_date_ms(s: str) -> Optional[int]:
    """Parse bitFlyer-like exec_date to epoch ms (UTC)."""
    if not s:
        return None
    raw = s.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        if "." in raw:
            left, right = raw.split(".", 1)
            digits = []
            tz = "+00:00"
            for i, ch in enumerate(right):
                if ch.isdigit():
                    digits.append(ch)
                else:
                    tz = right[i:]
                    break
            frac = ("".join(digits) + "000000")[:6]
            raw = f"{left}.{frac}{tz}"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except Exception:
        return None


def stream_executions_to_1m(path: Path) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """Stream executions.jsonl → 1m OHLCV (+ buy/sell vol). Memory-safe."""
    # keyed by minute epoch ms
    open_: Dict[int, float] = {}
    high: Dict[int, float] = {}
    low: Dict[int, float] = {}
    close: Dict[int, float] = {}
    vol: Dict[int, float] = {}
    buy: Dict[int, float] = {}
    sell: Dict[int, float] = {}
    ntr: Dict[int, int] = {}

    n_batches = 0
    n_trades = 0
    n_bad = 0
    t0 = time.time()

    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                batch = json.loads(line)
            except json.JSONDecodeError:
                n_bad += 1
                continue
            n_batches += 1
            rows = batch.get("rows") or []
            for row in rows:
                ts = parse_exec_date_ms(str(row.get("exec_date") or ""))
                if ts is None:
                    # fallback wall_ms on batch
                    wall = batch.get("wall_ms")
                    if wall is None:
                        n_bad += 1
                        continue
                    ts = int(wall)
                try:
                    px = float(row["price"])
                    sz = float(row.get("size") or 0.0)
                except (KeyError, TypeError, ValueError):
                    n_bad += 1
                    continue
                if not (math_isfinite(px) and px > 0 and sz >= 0):
                    n_bad += 1
                    continue
                side = str(row.get("side") or "").upper()
                mk = (ts // MS_PER_MIN) * MS_PER_MIN
                if mk not in open_:
                    open_[mk] = px
                    high[mk] = px
                    low[mk] = px
                    close[mk] = px
                    vol[mk] = 0.0
                    buy[mk] = 0.0
                    sell[mk] = 0.0
                    ntr[mk] = 0
                if px > high[mk]:
                    high[mk] = px
                if px < low[mk]:
                    low[mk] = px
                close[mk] = px
                vol[mk] += sz
                ntr[mk] += 1
                if side == "BUY":
                    buy[mk] += sz
                elif side == "SELL":
                    sell[mk] += sz
                n_trades += 1
            if n_batches % 200_000 == 0:
                print(
                    f"[build_bars] streamed batches={n_batches} trades={n_trades} "
                    f"minutes={len(open_)} rss_mb={_rss_mb():.1f}",
                    flush=True,
                )

    keys = sorted(open_.keys())
    if not keys:
        raise RuntimeError(f"no trades parsed from {path}")

    buy_a = np.asarray([buy[k] for k in keys], dtype=np.float64)
    sell_a = np.asarray([sell[k] for k in keys], dtype=np.float64)
    denom = buy_a + sell_a
    imb = np.full_like(denom, np.nan, dtype=np.float64)
    np.divide(buy_a - sell_a, denom, out=imb, where=denom > 0)

    df = pd.DataFrame(
        {
            "ts_ms": np.asarray(keys, dtype=np.int64),
            "open": np.asarray([open_[k] for k in keys], dtype=np.float64),
            "high": np.asarray([high[k] for k in keys], dtype=np.float64),
            "low": np.asarray([low[k] for k in keys], dtype=np.float64),
            "close": np.asarray([close[k] for k in keys], dtype=np.float64),
            "volume": np.asarray([vol[k] for k in keys], dtype=np.float64),
            "buy_vol": buy_a,
            "sell_vol": sell_a,
            "taker_imb": imb,
            "n_trades": np.asarray([ntr[k] for k in keys], dtype=np.int64),
        }
    )
    meta = {
        "n_batches": n_batches,
        "n_trades": n_trades,
        "n_bad": n_bad,
        "n_1m_raw": int(len(df)),
        "stream_sec": round(time.time() - t0, 3),
        "peak_rss_mb_after_stream": round(_rss_mb(), 2),
    }
    return df, meta


def math_isfinite(x: float) -> bool:
    return x == x and x not in (float("inf"), float("-inf"))


def _day_utc_ms_range(date_str: str) -> Tuple[int, int]:
    """Partition date=YYYY-MM-DD is JST calendar day → UTC ms [start, end)."""
    y, m, d = map(int, date_str.split("-"))
    start_jst = datetime(y, m, d, 0, 0, 0, tzinfo=JST)
    end_jst = start_jst + timedelta(days=1)
    return int(start_jst.timestamp() * 1000), int(end_jst.timestamp() * 1000)


def aggregate_ob_spreads_1m(ob_root: Path) -> pd.DataFrame:
    """Per-day DuckDB aggregate of spread_bp → 1m mean/median (chunked, ≤1GB)."""
    days = sorted(
        [p for p in ob_root.iterdir() if p.is_dir() and p.name.startswith("date=")]
    )
    frames: List[pd.DataFrame] = []
    con = duckdb.connect()
    con.execute("SET threads=1")
    con.execute("SET memory_limit='1GB'")
    for day in days:
        date_str = day.name.split("=", 1)[-1]
        t0, t1 = _day_utc_ms_range(date_str)
        files = sorted(day.glob("*.parquet"))
        if not files:
            continue
        part = None
        mode = "glob"
        glob = str(day / "*.parquet")
        q_fast = f"""
        SELECT
          (CAST(timestamp AS BIGINT) // {MS_PER_MIN}) * {MS_PER_MIN} AS ts_ms,
          AVG(((best_ask - best_bid) / NULLIF(mid_price, 0)) * 10000.0) AS spread_bp_mean,
          MEDIAN(((best_ask - best_bid) / NULLIF(mid_price, 0)) * 10000.0) AS spread_bp_med
        FROM read_parquet('{glob}', union_by_name=true)
        WHERE mid_price > 0 AND best_ask >= best_bid
          AND CAST(timestamp AS BIGINT) >= {t0}
          AND CAST(timestamp AS BIGINT) < {t1}
        GROUP BY 1
        ORDER BY 1
        """
        try:
            part = con.execute(q_fast).df()
        except Exception:
            mode = "per_file"
            con.execute("DROP TABLE IF EXISTS _sp_ticks")
            con.execute("CREATE TEMP TABLE _sp_ticks (ts_ms BIGINT, sp DOUBLE)")
            n_ok = n_bad = 0
            for f in files:
                q = f"""
                INSERT INTO _sp_ticks
                SELECT
                  (CAST(timestamp AS BIGINT) // {MS_PER_MIN}) * {MS_PER_MIN} AS ts_ms,
                  ((best_ask - best_bid) / NULLIF(mid_price, 0)) * 10000.0 AS sp
                FROM read_parquet('{f}')
                WHERE mid_price > 0 AND best_ask >= best_bid
                  AND CAST(timestamp AS BIGINT) >= {t0}
                  AND CAST(timestamp AS BIGINT) < {t1}
                """
                try:
                    con.execute(q)
                    n_ok += 1
                except Exception:
                    n_bad += 1
            try:
                part = con.execute(
                    """
                    SELECT ts_ms,
                           AVG(sp) AS spread_bp_mean,
                           MEDIAN(sp) AS spread_bp_med
                    FROM _sp_ticks GROUP BY 1 ORDER BY 1
                    """
                ).df()
            except Exception as e:
                print(f"[build_bars] WARN aggregate fail {day.name}: {e}", flush=True)
                part = None
            con.execute("DROP TABLE IF EXISTS _sp_ticks")
            print(
                f"[build_bars] {day.name} fallback per_file ok={n_ok} bad={n_bad}",
                flush=True,
            )
        if part is not None and not part.empty:
            frames.append(part)
            print(
                f"[build_bars] ob spreads {day.name} mode={mode} "
                f"bars={len(part)} rss_mb={_rss_mb():.1f}",
                flush=True,
            )
        else:
            print(f"[build_bars] WARN empty spreads {day.name} mode={mode}", flush=True)
    con.close()
    if not frames:
        return pd.DataFrame(columns=["ts_ms", "spread_bp_mean", "spread_bp_med"])
    out = pd.concat(frames, ignore_index=True)
    out = out.drop_duplicates(subset=["ts_ms"], keep="last").sort_values("ts_ms")
    return out.reset_index(drop=True)


def attach_ts_jst(df: pd.DataFrame) -> pd.DataFrame:
    ts = pd.to_datetime(df["ts_ms"], unit="ms", utc=True).dt.tz_convert(JST)
    df = df.copy()
    df["ts_jst"] = ts.dt.strftime("%Y-%m-%dT%H:%M:%S%z")
    return df


def resample_ohlcv(df_1m: pd.DataFrame, rule_min: int) -> pd.DataFrame:
    """Resample 1m bars to rule_min (causal left-label bucket)."""
    if df_1m.empty:
        return df_1m.copy()
    bucket = (df_1m["ts_ms"].to_numpy(dtype=np.int64) // (rule_min * MS_PER_MIN)) * (
        rule_min * MS_PER_MIN
    )
    g = df_1m.copy()
    g["bucket"] = bucket
    agg = (
        g.groupby("bucket", sort=True)
        .agg(
            open=("open", "first"),
            high=("high", "max"),
            low=("low", "min"),
            close=("close", "last"),
            volume=("volume", "sum"),
            buy_vol=("buy_vol", "sum"),
            sell_vol=("sell_vol", "sum"),
            n_trades=("n_trades", "sum"),
            spread_bp_mean=("spread_bp_mean", "mean"),
            spread_bp_med=("spread_bp_med", "median"),
        )
        .reset_index()
        .rename(columns={"bucket": "ts_ms"})
    )
    denom = agg["buy_vol"] + agg["sell_vol"]
    agg["taker_imb"] = np.where(
        denom > 0, (agg["buy_vol"] - agg["sell_vol"]) / denom, np.nan
    )
    return attach_ts_jst(agg)


def gap_report(ts_ms: np.ndarray, step_ms: int = MS_PER_MIN) -> Dict[str, Any]:
    if len(ts_ms) < 2:
        return {"n_gaps_ge_5m": 0, "gaps": [], "total_gap_minutes": 0.0}
    diffs = np.diff(ts_ms.astype(np.int64))
    gaps = []
    total_gap_min = 0.0
    for i, d in enumerate(diffs):
        if int(d) > step_ms:
            miss_ms = int(d) - step_ms
            total_gap_min += miss_ms / MS_PER_MIN
            if int(d) >= GAP_REPORT_MIN_MS:
                gaps.append(
                    {
                        "after_ts_ms": int(ts_ms[i]),
                        "before_ts_ms": int(ts_ms[i + 1]),
                        "gap_minutes": round(miss_ms / MS_PER_MIN, 2),
                    }
                )
    # keep largest 30 gaps for report size
    gaps_sorted = sorted(gaps, key=lambda x: -x["gap_minutes"])[:30]
    return {
        "n_gaps_ge_5m": len(gaps),
        "gaps_top30": gaps_sorted,
        "total_gap_minutes": round(total_gap_min, 2),
        "max_gap_minutes": gaps_sorted[0]["gap_minutes"] if gaps_sorted else 0.0,
    }


def span_days(ts_ms: np.ndarray) -> float:
    if len(ts_ms) < 2:
        return 0.0
    return float(ts_ms.max() - ts_ms.min()) / (86400_000.0)


def main(argv: Optional[List[str]] = None) -> int:
    os.environ.setdefault("DISABLE_DISCORD_NOTIFY", "1")
    ap = argparse.ArgumentParser(description="Build mid-horizon OHLCV bars")
    ap.add_argument("--executions", type=Path, default=DEFAULT_EXEC)
    ap.add_argument("--orderbook-root", type=Path, default=DEFAULT_OB)
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--reuse-1m", action="store_true", help="Reuse existing bars_1m.parquet if available")
    args = ap.parse_args(argv)

    t_all = time.time()
    print(
        f"[build_bars] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} "
        f"AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )
    args.out_dir.mkdir(parents=True, exist_ok=True)

    p1 = args.out_dir / "bars_1m.parquet"
    if args.reuse_1m and p1.exists():
        print(f"[build_bars] Reusing existing {p1}...", flush=True)
        df_1m = pd.read_parquet(p1)
        meta_exec = {"reused": True, "n_1m_raw": int(len(df_1m))}
    else:
        df_1m, meta_exec = stream_executions_to_1m(args.executions)
        print(
            f"[build_bars] exec 1m bars={len(df_1m)} "
            f"span_days={span_days(df_1m['ts_ms'].to_numpy()):.2f} meta={meta_exec}",
            flush=True,
        )

        spreads = aggregate_ob_spreads_1m(args.orderbook_root)
        print(f"[build_bars] spread 1m rows={len(spreads)}", flush=True)

        df_1m = df_1m.merge(spreads, on="ts_ms", how="left")
        # Explicit NaN for older region without orderbook
        for c in ("spread_bp_mean", "spread_bp_med"):
            if c not in df_1m.columns:
                df_1m[c] = np.nan
        df_1m = attach_ts_jst(df_1m)

    # column order
    cols = [
        "ts_jst",
        "ts_ms",
        "open",
        "high",
        "low",
        "close",
        "volume",
        "buy_vol",
        "sell_vol",
        "taker_imb",
        "n_trades",
        "spread_bp_mean",
        "spread_bp_med",
    ]
    df_1m = df_1m[cols]
    df_5m = resample_ohlcv(df_1m, 5)[cols]
    df_15m = resample_ohlcv(df_1m, 15)[cols]
    df_30m = resample_ohlcv(df_1m, 30)[cols]
    df_1h = resample_ohlcv(df_1m, 60)[cols]
    df_4h = resample_ohlcv(df_1m, 240)[cols]

    p5 = args.out_dir / "bars_5m.parquet"
    p15 = args.out_dir / "bars_15m.parquet"
    p30 = args.out_dir / "bars_30m.parquet"
    pH = args.out_dir / "bars_1h.parquet"
    p4H = args.out_dir / "bars_4h.parquet"

    df_1m.to_parquet(p1, index=False)
    df_5m.to_parquet(p5, index=False)
    df_15m.to_parquet(p15, index=False)
    df_30m.to_parquet(p30, index=False)
    df_1h.to_parquet(pH, index=False)
    df_4h.to_parquet(p4H, index=False)

    ts = df_1m["ts_ms"].to_numpy(dtype=np.int64)
    spread_cov = float(np.isfinite(df_1m["spread_bp_mean"].to_numpy()).mean())
    gaps = gap_report(ts)

    def _iso_jst(ms: int) -> str:
        return datetime.fromtimestamp(ms / 1000.0, tz=JST).isoformat()

    report = {
        "WIRE": WIRE,
        "ENFORCE": ENFORCE,
        "LIVE": LIVE,
        "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        "sources": {
            "executions": str(args.executions),
            "orderbook_micro": str(args.orderbook_root),
        },
        "span": {
            "min_ts_ms": int(ts.min()),
            "max_ts_ms": int(ts.max()),
            "min_ts_jst": _iso_jst(int(ts.min())),
            "max_ts_jst": _iso_jst(int(ts.max())),
            "span_days": round(span_days(ts), 3),
        },
        "counts": {
            "bars_1m": int(len(df_1m)),
            "bars_5m": int(len(df_5m)),
            "bars_15m": int(len(df_15m)),
            "bars_30m": int(len(df_30m)),
            "bars_1h": int(len(df_1h)),
            "bars_4h": int(len(df_4h)),
            "spread_coverage_1m": round(spread_cov, 4),
        },
        "gaps_1m": gaps,
        "exec_meta": meta_exec,
        "outputs": {
            "bars_1m": str(p1),
            "bars_5m": str(p5),
            "bars_15m": str(p15),
            "bars_30m": str(p30),
            "bars_1h": str(pH),
            "bars_4h": str(p4H),
        },
        "elapsed_sec": round(time.time() - t_all, 3),
        "peak_rss_mb": round(_rss_mb(), 2),
    }
    rep_path = args.out_dir / "build_bars_report.json"
    rep_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    print(f"[build_bars] wrote {p1} {p5} {p15} {p30} {pH} {p4H} report={rep_path}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
