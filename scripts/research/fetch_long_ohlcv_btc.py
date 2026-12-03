#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fetch 1–2y BTC OHLCV (15m/30m) via public REST (no auth keys).

Primary: GMO Coin public klines BTC (JPY).
Secondary reference: Binance BTCUSDT (for optional basis note).
Overlap correlation vs local mid_horizon_lab bars_15m.parquet.

READ-ONLY research. Writes only under data/mm_research/long_horizon_ohlcv/.
"""
from __future__ import annotations

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
), "GOVERNANCE_VIOLATION"

import json
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

OUT_DIR = ROOT / "data" / "mm_research" / "long_horizon_ohlcv"
LOCAL_15M = ROOT / "data" / "mm_research" / "mid_horizon_lab" / "bars_15m.parquet"
META_JSON = OUT_DIR / "fetch_meta.json"

JST = timezone(timedelta(hours=9))
UA = "agy-research-readonly/1.0"
DAYS = 730
SLEEP_S = 0.08
MAX_RETRIES = 4


def _get_json(url: str) -> Dict[str, Any]:
    last: Optional[Exception] = None
    for attempt in range(MAX_RETRIES):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=45) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"GET failed {url}: {last}")


def fetch_gmo_day(symbol: str, interval: str, yyyymmdd: str) -> List[Dict[str, Any]]:
    url = (
        "https://api.coin.z.com/public/v1/klines"
        f"?symbol={symbol}&interval={interval}&date={yyyymmdd}"
    )
    doc = _get_json(url)
    if int(doc.get("status", -1)) != 0:
        return []
    return list(doc.get("data") or [])


def fetch_binance_chunk(
    symbol: str, interval: str, start_ms: int, limit: int = 1000
) -> List[list]:
    url = (
        "https://api.binance.com/api/v3/klines"
        f"?symbol={symbol}&interval={interval}&startTime={start_ms}&limit={limit}"
    )
    doc = _get_json(url)
    assert isinstance(doc, list)
    return doc


def gmo_rows_to_arrays(rows: List[Dict[str, Any]]) -> Dict[str, np.ndarray]:
    # dedupe by openTime
    by_t: Dict[int, Dict[str, Any]] = {}
    for r in rows:
        t = int(r["openTime"])
        by_t[t] = r
    times = sorted(by_t.keys())
    n = len(times)
    ts_ms = np.asarray(times, dtype=np.int64)
    open_ = np.zeros(n)
    high = np.zeros(n)
    low = np.zeros(n)
    close = np.zeros(n)
    vol = np.zeros(n)
    for i, t in enumerate(times):
        r = by_t[t]
        open_[i] = float(r["open"])
        high[i] = float(r["high"])
        low[i] = float(r["low"])
        close[i] = float(r["close"])
        vol[i] = float(r["volume"])
    ts_jst = np.asarray(
        [
            datetime.fromtimestamp(t / 1000.0, tz=JST).isoformat()
            for t in times
        ],
        dtype=object,
    )
    return {
        "ts_ms": ts_ms,
        "ts_jst": ts_jst,
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": vol,
    }


def continuity_report(ts_ms: np.ndarray, expect_ms: int) -> Dict[str, Any]:
    if len(ts_ms) < 2:
        return {"n": int(len(ts_ms)), "n_dup": 0, "n_gaps": 0, "max_gap_bars": 0}
    d = np.diff(ts_ms.astype(np.int64))
    n_dup = int((d == 0).sum())
    # gaps: dt > 1.5 * expected
    gap_mask = d > int(1.5 * expect_ms)
    n_gaps = int(gap_mask.sum())
    max_gap_bars = int(d.max() // expect_ms) if len(d) else 0
    return {
        "n": int(len(ts_ms)),
        "n_dup": n_dup,
        "n_gaps": n_gaps,
        "max_gap_bars": int(max_gap_bars),
        "median_dt_ms": float(np.median(d)),
        "expect_dt_ms": expect_ms,
    }


def write_parquet(path: Path, arrays: Dict[str, np.ndarray], meta: Dict[str, Any]) -> None:
    import pyarrow as pa
    import pyarrow.parquet as pq

    table = pa.table(
        {
            "ts_ms": arrays["ts_ms"],
            "ts_jst": arrays["ts_jst"].astype(str),
            "open": arrays["open"],
            "high": arrays["high"],
            "low": arrays["low"],
            "close": arrays["close"],
            "volume": arrays["volume"],
        }
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, path, compression="zstd")
    meta["path"] = str(path)
    meta["bytes"] = int(path.stat().st_size)


def overlap_corr_vs_local(gmo_15: Dict[str, np.ndarray]) -> Dict[str, Any]:
    """Pearson corr of log-returns on overlapping timestamps vs local bitFlyer-derived 15m."""
    import duckdb

    if not LOCAL_15M.exists():
        return {"ok": False, "reason": "local_15m_missing"}
    con = duckdb.connect(":memory:")
    con.execute("SET threads TO 1; SET memory_limit='1GB';")
    loc = con.execute(
        f"SELECT ts_ms, close FROM '{LOCAL_15M.resolve()}' ORDER BY ts_ms"
    ).fetchdf()
    con.close()
    loc_t = loc["ts_ms"].to_numpy(dtype=np.int64)
    loc_c = loc["close"].to_numpy(dtype=np.float64)
    g_t = gmo_15["ts_ms"]
    g_c = gmo_15["close"]
    # intersect
    common = np.intersect1d(loc_t, g_t)
    if len(common) < 50:
        return {"ok": False, "reason": "overlap_lt_50", "n_overlap": int(len(common))}
    # map to indices
    loc_map = {int(t): i for i, t in enumerate(loc_t)}
    g_map = {int(t): i for i, t in enumerate(g_t)}
    lc = np.asarray([loc_c[loc_map[int(t)]] for t in common], dtype=np.float64)
    gc = np.asarray([g_c[g_map[int(t)]] for t in common], dtype=np.float64)
    lr = np.diff(np.log(np.maximum(lc, 1e-12)))
    gr = np.diff(np.log(np.maximum(gc, 1e-12)))
    if len(lr) < 30:
        return {"ok": False, "reason": "ret_lt_30", "n_overlap": int(len(common))}
    corr = float(np.corrcoef(lr, gr)[0, 1])
    # price ratio basis
    ratio = gc / np.maximum(lc, 1e-12)
    return {
        "ok": True,
        "n_overlap_bars": int(len(common)),
        "ts_min_ms": int(common[0]),
        "ts_max_ms": int(common[-1]),
        "ret_pearson_corr": round(corr, 6),
        "price_ratio_median": round(float(np.median(ratio)), 6),
        "price_ratio_mean": round(float(np.mean(ratio)), 6),
        "local_path": str(LOCAL_15M),
        "note": "local mid_horizon_lab is bitFlyer-derived BTC/JPY; GMO BTC/JPY public klines",
    }


def fetch_gmo_interval(interval: str, days: int) -> Tuple[Dict[str, np.ndarray], Dict[str, Any]]:
    end = datetime.now(JST).date()
    start = end - timedelta(days=days - 1)
    print(f"[fetch] GMO BTC {interval} {start}→{end} ({days}d)", flush=True)
    rows: List[Dict[str, Any]] = []
    day = start
    n_days = 0
    n_empty = 0
    while day <= end:
        ymd = day.strftime("%Y%m%d")
        try:
            chunk = fetch_gmo_day("BTC", interval, ymd)
        except Exception as exc:  # noqa: BLE001
            print(f"  WARN {ymd}: {exc}", flush=True)
            chunk = []
        if not chunk:
            n_empty += 1
        else:
            rows.extend(chunk)
        n_days += 1
        if n_days % 60 == 0:
            print(f"  progress days={n_days} rows={len(rows)}", flush=True)
        day += timedelta(days=1)
        time.sleep(SLEEP_S)
    arr = gmo_rows_to_arrays(rows)
    expect = 15 * 60 * 1000 if interval == "15min" else 30 * 60 * 1000
    cont = continuity_report(arr["ts_ms"], expect)
    meta = {
        "source": "GMO_Coin_public_v1_klines",
        "symbol": "BTC",
        "quote": "JPY",
        "pair": "BTC/JPY",
        "interval": interval,
        "days_requested": days,
        "days_iterated": n_days,
        "days_empty": n_empty,
        "ts_min_jst": str(arr["ts_jst"][0]) if len(arr["ts_jst"]) else None,
        "ts_max_jst": str(arr["ts_jst"][-1]) if len(arr["ts_jst"]) else None,
        "continuity": cont,
        "fetched_at_jst": datetime.now(JST).isoformat(),
        "governance_lock": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY": AUTO_APPLY,
        },
    }
    return arr, meta


def fetch_binance_interval(interval: str, days: int) -> Tuple[Dict[str, np.ndarray], Dict[str, Any]]:
    """Optional USDT reference series (not primary)."""
    end_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    start_ms = end_ms - days * 86400 * 1000
    print(f"[fetch] Binance BTCUSDT {interval} days={days}", flush=True)
    all_rows: List[list] = []
    cur = start_ms
    step = 15 * 60 * 1000 if interval == "15m" else 30 * 60 * 1000
    while cur < end_ms:
        chunk = fetch_binance_chunk("BTCUSDT", interval, cur, 1000)
        if not chunk:
            break
        all_rows.extend(chunk)
        last_open = int(chunk[-1][0])
        nxt = last_open + step
        if nxt <= cur:
            break
        cur = nxt
        time.sleep(SLEEP_S)
        if len(all_rows) % 10000 < 1000:
            print(f"  binance rows={len(all_rows)}", flush=True)
    # dedupe
    by_t = {int(r[0]): r for r in all_rows}
    times = sorted(by_t.keys())
    n = len(times)
    ts_ms = np.asarray(times, dtype=np.int64)
    open_ = np.asarray([float(by_t[t][1]) for t in times])
    high = np.asarray([float(by_t[t][2]) for t in times])
    low = np.asarray([float(by_t[t][3]) for t in times])
    close = np.asarray([float(by_t[t][4]) for t in times])
    vol = np.asarray([float(by_t[t][5]) for t in times])
    ts_jst = np.asarray(
        [datetime.fromtimestamp(t / 1000.0, tz=JST).isoformat() for t in times],
        dtype=object,
    )
    arr = {
        "ts_ms": ts_ms,
        "ts_jst": ts_jst,
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": vol,
    }
    expect = step
    cont = continuity_report(ts_ms, expect)
    meta = {
        "source": "Binance_public_api_v3_klines",
        "symbol": "BTCUSDT",
        "quote": "USDT",
        "pair": "BTC/USDT",
        "interval": interval,
        "days_requested": days,
        "ts_min_jst": str(ts_jst[0]) if n else None,
        "ts_max_jst": str(ts_jst[-1]) if n else None,
        "continuity": cont,
        "fetched_at_jst": datetime.now(JST).isoformat(),
    }
    return arr, meta


def main() -> None:
    assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    meta_all: Dict[str, Any] = {"files": {}, "overlap": None}

    # Primary: GMO BTC/JPY
    for interval, fname, label in (
        ("15min", "btc_jpy_15m_gmo.parquet", "15m"),
        ("30min", "btc_jpy_30m_gmo.parquet", "30m"),
    ):
        arr, meta = fetch_gmo_interval(interval, DAYS)
        path = OUT_DIR / fname
        write_parquet(path, arr, meta)
        meta_all["files"][label] = meta
        print(
            f"[fetch] wrote {path} n={meta['continuity']['n']} "
            f"gaps={meta['continuity']['n_gaps']} bytes={meta['bytes']}",
            flush=True,
        )
        if label == "15m":
            ov = overlap_corr_vs_local(arr)
            meta_all["overlap"] = ov
            print(f"[fetch] overlap_vs_local: {ov}", flush=True)

    # Secondary USDT reference (Binance) — shorter write for basis documentation
    try:
        arr_u, meta_u = fetch_binance_interval("15m", DAYS)
        path_u = OUT_DIR / "btc_usdt_15m_binance.parquet"
        write_parquet(path_u, arr_u, meta_u)
        meta_all["files"]["15m_usdt_ref"] = meta_u
        print(
            f"[fetch] wrote USDT ref {path_u} n={meta_u['continuity']['n']} "
            f"gaps={meta_u['continuity']['n_gaps']}",
            flush=True,
        )
    except Exception as exc:  # noqa: BLE001
        meta_all["usdt_ref_error"] = str(exc)
        print(f"[fetch] USDT ref skipped: {exc}", flush=True)

    meta_all["elapsed_s"] = round(time.time() - t0, 1)
    META_JSON.write_text(json.dumps(meta_all, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"[fetch] DONE elapsed={meta_all['elapsed_s']}s meta={META_JSON}", flush=True)


if __name__ == "__main__":
    main()
