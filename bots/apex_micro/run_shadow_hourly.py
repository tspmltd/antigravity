#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""APEX_MICRO realtime SHADOW hourly observer (read-only vs Unified).

- Does NOT start a competing live/dryrun daemon.
- Rolling 1h window anchored to wall-clock now_jst (not parquet-end cache).
- Prefer live orderbook parquet; fall back to --parquet only if live window empty.
- When entry_enabled=False or N=0 in window → BRAKED (never reuse stale scores).
LIVE stays OFF always.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

import numpy as np
import pandas as pd

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = "OFF"
AUTO_APPLY_LIVE = False
MODE = "SHADOW_HONEST"
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY == "OFF"
assert AUTO_APPLY_LIVE is False
assert MODE == "SHADOW_HONEST"

AG = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(AG))
VENV_SITE = AG / "venv" / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
if VENV_SITE.exists() and str(VENV_SITE) not in sys.path:
    sys.path.insert(0, str(VENV_SITE))

from bots.apex_micro.adapters.live_blocked import assert_live_blocked  # noqa: E402
from scripts.research.optimize_apex_phase8 import (  # noqa: E402
    enrich,
    apply_signal,
    simulate,
)
from scripts.research.discord_reporter import send_live_ready_alert  # noqa: E402

JST = timezone(timedelta(hours=9))
DEFAULT_PARQUET = AG / "data" / "ml_spine" / "research_kickoff" / "round3_raw.parquet"
LIVE_OB_ROOT = AG / "data" / "parquet" / "orderbook_micro"
OUT_DIR = AG / "data" / "mm_research" / "apex_micro"
HOURLY_LOG = OUT_DIR / "shadow_hourly.jsonl"
STATE = OUT_DIR / "shadow_hourly_state.json"
RULES = AG / "bots" / "apex_micro" / "config" / "active_alpha_rules.json"

READY_N = 30
READY_PF = 1.25
READY_NET = 0.0


def _now() -> datetime:
    return datetime.now(JST)


def _load_state() -> Dict[str, Any]:
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {"last_alert_jst": None, "hours": 0}


def _save_state(st: Dict[str, Any]) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")


def _load_rules() -> Dict[str, Any]:
    rules = json.loads(RULES.read_text(encoding="utf-8"))
    assert rules.get("LIVE") == "OFF"
    return rules


def _p8_params_from_rules(rules: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    rules = rules if rules is not None else _load_rules()
    ex = rules.get("exit") or {}
    return {
        "trail_arm_bp": float(ex.get("trail_arm_bp", 5.5)),
        "trail_drop_bp": float(ex.get("trail_drop_bp", 1.75)),
        "tp_bp": float(ex.get("tp_bp", 12.0)),
        "sl_bp": float(ex.get("sl_bp", -4.5)),
        "max_hold_ms": int(ex.get("max_hold_ms", 200_000)),
    }


def _zero_trade_row(
    *,
    window_start: datetime,
    window_end: datetime,
    reason: str,
    entry_enabled: bool,
    sample_count: int = 0,
    scorecard: Optional[Dict[str, Any]] = None,
    data_source: str = "",
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Honest zero-trade output — never reuse prior PF/Net.

    BRAKED only when entry_enabled=False. When entry is on but N=0 → ZERO_SIGNAL.
    """
    if not entry_enabled:
        status = "BRAKED"
        status_detail = "BRAKED (0 trades in window)"
    else:
        status = "ZERO_SIGNAL"
        status_detail = "ZERO_SIGNAL (0 trades in window; entry_enabled=True)"
    sc = {
        "n": 0,
        "net_bp": 0.0,
        "pf": None,
        "signals": 0,
        "posts": 0,
        "pulls_3s": 0,
        "no_fill": 0,
        "status": status_detail,
    }
    if scorecard:
        for k in ("signals", "posts", "pulls_3s", "no_fill", "tp", "trail", "sl", "timeout"):
            if k in scorecard:
                sc[k] = scorecard[k]
    row: Dict[str, Any] = {
        "ts_jst": _now().isoformat(),
        "mode": MODE,
        "LIVE": LIVE,
        "n": 0,
        "pf": None,
        "net_bp": 0.0,
        "sample_count": int(sample_count),
        "status": status,
        "verdict": status,
        "note": reason,
        "entry_enabled": bool(entry_enabled),
        "window_start_jst": window_start.isoformat(),
        "window_end_jst": window_end.isoformat(),
        "window": {
            "tmin": int(window_start.timestamp() * 1000),
            "tmax": int(window_end.timestamp() * 1000),
            "rows": int(sample_count),
        },
        "scorecard": sc,
        "ready_gate": {"n": READY_N, "pf": READY_PF, "net": READY_NET},
    }
    if data_source:
        row["data_source"] = data_source
    if params is not None:
        row["params"] = params
    return row


def _braked_row(
    *,
    window_start: datetime,
    window_end: datetime,
    reason: str,
    entry_enabled: bool,
) -> Dict[str, Any]:
    """Backward-compatible alias → _zero_trade_row."""
    return _zero_trade_row(
        window_start=window_start,
        window_end=window_end,
        reason=reason,
        entry_enabled=entry_enabled,
    )


def _normalize_book_df(df: pd.DataFrame) -> pd.DataFrame:
    """Ensure phase8 enrich columns exist (derive from live orderbook fields)."""
    out = df.copy()
    if "mid_price" not in out.columns and "best_bid" in out.columns and "best_ask" in out.columns:
        out["mid_price"] = (out["best_bid"].astype(float) + out["best_ask"].astype(float)) / 2.0
    if "spread_bp" not in out.columns:
        mid = out["mid_price"].astype(float).replace(0, np.nan)
        out["spread_bp"] = ((out["best_ask"].astype(float) - out["best_bid"].astype(float)) / mid) * 10000.0
        out["spread_bp"] = out["spread_bp"].fillna(0.0)
    if "wobi_l1" not in out.columns:
        if "imbalance" in out.columns:
            out["wobi_l1"] = out["imbalance"].astype(float)
        else:
            bd = out.get("bid_depth_1", pd.Series(0.0, index=out.index)).astype(float)
            ad = out.get("ask_depth_1", pd.Series(0.0, index=out.index)).astype(float)
            out["wobi_l1"] = (bd - ad) / (bd + ad + 1e-9)
    for col in ("cancel_rate", "taker_aggressiveness", "total_bid_depth", "total_ask_depth"):
        if col not in out.columns:
            out[col] = 0.0
    return out


def _load_live_window(tmin_ms: int, tmax_ms: int) -> Tuple[pd.DataFrame, str]:
    """Load wall-clock 1h window from live orderbook partitions via DuckDB (1 thread)."""
    day = datetime.fromtimestamp(tmax_ms / 1000.0, tz=JST).strftime("%Y-%m-%d")
    prev = (datetime.fromtimestamp(tmax_ms / 1000.0, tz=JST) - timedelta(days=1)).strftime("%Y-%m-%d")
    globs = []
    for d in (prev, day):
        p = LIVE_OB_ROOT / f"date={d}"
        if p.exists():
            globs.append(str(p / "*.parquet"))
    if not globs:
        return pd.DataFrame(), "NO_LIVE_PARQUET"

    try:
        import duckdb
    except ImportError:
        return pd.DataFrame(), "NO_DUCKDB"

    con = duckdb.connect()
    con.execute("SET threads TO 1")
    con.execute("SET memory_limit='1GB'")
    union = ", ".join(f"'{g}'" for g in globs)
    # Prefer columns that exist across partitions
    q = f"""
    SELECT timestamp, best_bid, best_ask, mid_price,
           bid_depth_1, ask_depth_1, total_bid_depth, total_ask_depth,
           cancel_rate, refill_rate, taker_aggressiveness,
           taker_volume_bid, taker_volume_ask, imbalance
    FROM read_parquet([{union}], union_by_name=true)
    WHERE timestamp >= {int(tmin_ms)} AND timestamp < {int(tmax_ms)}
    ORDER BY timestamp
    """
    try:
        df = con.execute(q).df()
    except Exception as e:
        # Minimal column set fallback
        q2 = f"""
        SELECT *
        FROM read_parquet([{union}], union_by_name=true)
        WHERE timestamp >= {int(tmin_ms)} AND timestamp < {int(tmax_ms)}
        ORDER BY timestamp
        """
        try:
            df = con.execute(q2).df()
        except Exception:
            return pd.DataFrame(), f"LIVE_LOAD_FAIL:{e}"
    if df is None or len(df) == 0:
        return pd.DataFrame(), "LIVE_WINDOW_EMPTY"
    return _normalize_book_df(df), f"LIVE_OB:{day}"


def _load_fallback_parquet(parquet: Path, tmin_ms: int, tmax_ms: int) -> Tuple[pd.DataFrame, str]:
    """Fallback: filter --parquet by wall-clock window (not parquet-end trailing)."""
    if not parquet.exists():
        return pd.DataFrame(), "FALLBACK_MISSING"
    try:
        import duckdb

        con = duckdb.connect()
        con.execute("SET threads TO 1")
        con.execute("SET memory_limit='1GB'")
        df = con.execute(
            f"""
            SELECT * FROM read_parquet('{parquet}')
            WHERE timestamp >= {int(tmin_ms)} AND timestamp < {int(tmax_ms)}
            ORDER BY timestamp
            """
        ).df()
    except Exception:
        raw = pd.read_parquet(parquet)
        raw = raw.sort_values("timestamp")
        df = raw[(raw["timestamp"] >= tmin_ms) & (raw["timestamp"] < tmax_ms)].copy()
    if df is None or len(df) == 0:
        return pd.DataFrame(), "FALLBACK_WINDOW_EMPTY"
    return _normalize_book_df(df), f"FALLBACK:{parquet.name}"


def _append_hourly(row: Dict[str, Any]) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    with HOURLY_LOG.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _print_zero(row: Dict[str, Any]) -> None:
    st = row.get("status") or "BRAKED"
    sc = row.get("scorecard") or {}
    print(
        f"[shadow] N=0 | PF=N/A | Net=0.00bp | Status={st} (0 trades in window) "
        f"signals={sc.get('signals', 0)} posts={sc.get('posts', 0)} "
        f"pulls_3s={sc.get('pulls_3s', 0)} no_fill={sc.get('no_fill', 0)} "
        f"entry_enabled={row.get('entry_enabled')} reason={row.get('note')} "
        f"window=[{row.get('window_start_jst')} .. {row.get('window_end_jst')}]",
        flush=True,
    )


def run_hourly(
    parquet: Path,
    *,
    window_ms: int = 3_600_000,
    force_alert: bool = False,
) -> Dict[str, Any]:
    assert_live_blocked(MODE)
    assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

    window_end = _now()
    window_start = window_end - timedelta(milliseconds=int(window_ms))
    tmin_ms = int(window_start.timestamp() * 1000)
    tmax_ms = int(window_end.timestamp() * 1000)

    print(
        f"=== SHADOW HOURLY {window_end.isoformat()} MODE={MODE} LIVE={LIVE} "
        f"window=[{window_start.isoformat()} .. {window_end.isoformat()}] ===",
        flush=True,
    )

    rules = _load_rules()
    entry_enabled = bool(rules.get("entry_enabled", False))
    if not entry_enabled:
        reason = str(rules.get("entry_enabled_reason") or "entry_enabled=False")
        row = _zero_trade_row(
            window_start=window_start,
            window_end=window_end,
            reason=f"entry_enabled=False | {reason}",
            entry_enabled=False,
        )
        _append_hourly(row)
        _print_zero(row)
        st = _load_state()
        st["hours"] = int(st.get("hours", 0)) + 1
        st["last_run_jst"] = window_end.isoformat()
        st["last"] = {"n": 0, "pf": None, "net_bp": 0.0, "verdict": "BRAKED", "status": "BRAKED"}
        _save_state(st)
        print("=== SHADOW HOURLY DONE ===", flush=True)
        return row

    win, src = _load_live_window(tmin_ms, tmax_ms)
    if len(win) == 0:
        win, src = _load_fallback_parquet(parquet, tmin_ms, tmax_ms)

    print(
        f"[shadow] source={src} rows_win={len(win):,} window_ms={window_ms} "
        f"tmin_ms={tmin_ms} tmax_ms={tmax_ms}",
        flush=True,
    )

    if len(win) < 500:
        row = _zero_trade_row(
            window_start=window_start,
            window_end=window_end,
            reason=f"0 trades in window | source={src} rows={len(win)}",
            entry_enabled=True,
            sample_count=int(len(win)),
            data_source=src,
        )
        _append_hourly(row)
        _print_zero(row)
        st = _load_state()
        st["hours"] = int(st.get("hours", 0)) + 1
        st["last_run_jst"] = window_end.isoformat()
        st["last"] = {
            "n": 0,
            "pf": None,
            "net_bp": 0.0,
            "verdict": "ZERO_SIGNAL",
            "status": "ZERO_SIGNAL",
        }
        _save_state(st)
        print("=== SHADOW HOURLY DONE ===", flush=True)
        return row

    ds = enrich(win)
    _, full_te, _ = apply_signal(ds.copy(), ds.copy(), require_h8_top25=False)
    params = _p8_params_from_rules(rules)
    res = simulate(full_te, **params, extra_params={"shadow_hourly": True, "source": src})
    sc = res["scorecard"]
    n, pf, net = int(sc["n"]), float(sc["pf"]), float(sc["net_bp"])

    if n <= 0:
        row = _zero_trade_row(
            window_start=window_start,
            window_end=window_end,
            reason=(
                f"simulate N=0 | source={src} | signals={sc.get('signals', 0)} "
                f"posts={sc.get('posts', 0)} pulls_3s={sc.get('pulls_3s', 0)} "
                f"no_fill={sc.get('no_fill', 0)}"
            ),
            entry_enabled=True,
            sample_count=int(len(win)),
            scorecard=sc,
            data_source=src,
            params=params,
        )
        _append_hourly(row)
        _print_zero(row)
        st = _load_state()
        st["hours"] = int(st.get("hours", 0)) + 1
        st["last_run_jst"] = window_end.isoformat()
        st["last"] = {
            "n": 0,
            "pf": None,
            "net_bp": 0.0,
            "verdict": "ZERO_SIGNAL",
            "status": "ZERO_SIGNAL",
        }
        _save_state(st)
        print("=== SHADOW HOURLY DONE ===", flush=True)
        return row

    ready = n >= READY_N and pf >= READY_PF and net > READY_NET
    verdict = (
        "LIVE_READY"
        if ready
        else ("NEED_MORE_DATA" if n < READY_N else ("OK_SHADOW" if net > 0 else "WEAK"))
    )
    row = {
        "ts_jst": window_end.isoformat(),
        "mode": MODE,
        "LIVE": LIVE,
        "n": n,
        "pf": pf,
        "net_bp": net,
        "sample_count": n,
        "status": "OK",
        "scorecard": sc,
        "params": params,
        "verdict": verdict,
        "entry_enabled": True,
        "data_source": src,
        "ready_gate": {"n": READY_N, "pf": READY_PF, "net": READY_NET},
        "window_start_jst": window_start.isoformat(),
        "window_end_jst": window_end.isoformat(),
        "window": {"tmin": tmin_ms, "tmax": tmax_ms, "rows": int(len(win))},
    }
    _append_hourly(row)
    print(
        f"[shadow] N={n} PF={pf:.4f} Net={net:.4f} verdict={verdict} "
        f"TP/TR/SL/TO={sc['tp']}/{sc['trail']}/{sc['sl']}/{sc['timeout']} "
        f"window=[{window_start.isoformat()} .. {window_end.isoformat()}]",
        flush=True,
    )

    st = _load_state()
    st["hours"] = int(st.get("hours", 0)) + 1
    st["last_run_jst"] = window_end.isoformat()
    st["last"] = {"n": n, "pf": pf, "net_bp": net, "verdict": verdict}

    if ready:
        last_alert = st.get("last_alert_jst")
        cooldown_ok = True
        if last_alert and not force_alert:
            try:
                prev = datetime.fromisoformat(last_alert)
                cooldown_ok = (_now() - prev).total_seconds() >= 6 * 3600
            except Exception:
                cooldown_ok = True
        if cooldown_ok or force_alert:
            status = send_live_ready_alert(
                n=n,
                pf=pf,
                net_bp=net,
                scorecard=sc,
                note="P8_PASS SHADOW hourly gate — LIVE still OFF until explicit GO",
            )
            st["last_alert_jst"] = _now().isoformat()
            st["last_alert_http"] = status
            print(f"[shadow] LIVE-ready Discord HTTP {status}", flush=True)
        else:
            print("[shadow] LIVE-ready gate hit but alert cooldown active", flush=True)

    _save_state(st)
    print("=== SHADOW HOURLY DONE ===", flush=True)
    return row


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description="APEX SHADOW hourly observer")
    ap.add_argument("--parquet", type=str, default=str(DEFAULT_PARQUET))
    ap.add_argument("--window-ms", type=int, default=3_600_000, help="Trailing window (default 1h)")
    ap.add_argument("--force-alert", action="store_true")
    args = ap.parse_args(argv)
    run_hourly(Path(args.parquet), window_ms=args.window_ms, force_alert=args.force_alert)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
