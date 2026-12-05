#!/usr/bin/env python3
"""CSR-541 — UMM PnL Attribution (light, Champion-preserving).

Uses dryrun state trade buffer. Exit reason is not yet persisted on trades;
classify by pnl/hold heuristics + optional log sample. ENFORCE=0 · no param change.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / "data" / "dryrun_umm_tf2bp_state.json"
ARENA = ROOT / "data" / "dryrun_approved_arena_state.json"
LOG = ROOT / "logs" / "dryrun_umm_tf2bp_24h.log"
OUT = ROOT / "data" / "mm_research" / "daily"
JST = timezone(timedelta(hours=9))

# Heuristic thresholds aligned to Champion exit policy
TP_BP = 2.4
HS_BP = -4.8


def _classify(t: Dict[str, Any]) -> str:
    # Prefer explicit reason if present (future-proof)
    reason = str(t.get("exit_reason") or t.get("reason") or "")
    if "HARD_STOP" in reason:
        return "Hard_Stop"
    if "TAKE_PROFIT" in reason:
        return "Normal_Exit_TP"
    if "TIMEOUT" in reason:
        return "Normal_Exit_Timeout"
    if "MAKER_CLOSE" in reason or "MM_MAKER" in reason:
        return "Spread_Capture_MakerClose"
    bp = float(t.get("pnl_bp") or 0.0)
    hold = float(t.get("hold_sec") or 0.0)
    if bp <= HS_BP:
        return "Hard_Stop"
    if bp >= TP_BP:
        return "Normal_Exit_TP"
    if hold >= 1700:
        return "Normal_Exit_Timeout"
    if bp > 0:
        return "Spread_Capture_Likely"
    return "Adverse_or_Friction_Likely"


def _sum_bucket(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    buckets: Dict[str, Dict[str, float]] = defaultdict(lambda: {"n": 0, "pnl_bp": 0.0, "pnl_jpy": 0.0})
    by_side: Dict[str, Dict[str, float]] = defaultdict(lambda: {"n": 0, "pnl_bp": 0.0})
    hold_buckets = {
        "0_10s": {"n": 0, "pnl_bp": 0.0},
        "10_30s": {"n": 0, "pnl_bp": 0.0},
        "30_120s": {"n": 0, "pnl_bp": 0.0},
        "120s_plus": {"n": 0, "pnl_bp": 0.0},
    }
    for t in trades:
        cls = _classify(t)
        buckets[cls]["n"] += 1
        buckets[cls]["pnl_bp"] += float(t.get("pnl_bp") or 0)
        buckets[cls]["pnl_jpy"] += float(t.get("pnl_jpy") or 0)
        side = str(t.get("side") or "?")
        by_side[side]["n"] += 1
        by_side[side]["pnl_bp"] += float(t.get("pnl_bp") or 0)
        h = float(t.get("hold_sec") or 0)
        key = "0_10s" if h < 10 else "10_30s" if h < 30 else "30_120s" if h < 120 else "120s_plus"
        hold_buckets[key]["n"] += 1
        hold_buckets[key]["pnl_bp"] += float(t.get("pnl_bp") or 0)

    def round_map(m):
        out = {}
        for k, v in m.items():
            out[k] = {
                "n": int(v["n"]),
                "pnl_bp": round(float(v["pnl_bp"]), 2),
                "pnl_jpy": round(float(v.get("pnl_jpy", 0)), 1) if "pnl_jpy" in v else None,
            }
        return out

    return {
        "by_exit_class": round_map(buckets),
        "by_side": {k: {"n": int(v["n"]), "pnl_bp": round(v["pnl_bp"], 2)} for k, v in by_side.items()},
        "by_hold": {k: {"n": int(v["n"]), "pnl_bp": round(v["pnl_bp"], 2)} for k, v in hold_buckets.items()},
    }


def _log_exit_sample(max_lines: int = 8000) -> Dict[str, Any]:
    """Light tail parse of dryrun log for explicit exit reasons (last ~N matching lines)."""
    if not LOG.exists():
        return {"available": False}
    pat = re.compile(
        r"\[UMM\].*PnL:\s*([+-]?[\d.]+)円\s*\(([+-]?[\d.]+)bp\).*?\((HARD_STOP|TAKE_PROFIT|TIMEOUT|MAKER_CLOSE)[^)]*\)"
    )
    # Read only last ~2MB to stay light on 2vCPU
    size = LOG.stat().st_size
    with LOG.open("rb") as f:
        f.seek(max(0, size - 2_000_000))
        chunk = f.read().decode("utf-8", errors="replace")
    counts: Dict[str, Dict[str, float]] = defaultdict(lambda: {"n": 0, "pnl_bp": 0.0})
    matched = 0
    for line in chunk.splitlines():
        m = pat.search(line)
        if not m:
            continue
        matched += 1
        bp = float(m.group(2))
        kind = m.group(3)
        key = {
            "HARD_STOP": "Hard_Stop",
            "TAKE_PROFIT": "Normal_Exit_TP",
            "TIMEOUT": "Normal_Exit_Timeout",
            "MAKER_CLOSE": "Spread_Capture_MakerClose",
        }.get(kind, kind)
        counts[key]["n"] += 1
        counts[key]["pnl_bp"] += bp
        if matched >= max_lines:
            break
    return {
        "available": True,
        "matched_lines": matched,
        "by_exit_reason": {
            k: {"n": int(v["n"]), "pnl_bp": round(v["pnl_bp"], 2)} for k, v in counts.items()
        },
        "note": "tail~2MB sample · not full-session truth",
    }


def _arena_mm_components() -> Dict[str, Any]:
    if not ARENA.exists():
        return {}
    st = json.loads(ARENA.read_text(encoding="utf-8"))
    ranking = st.get("ranking") or []
    mm_names = ("SpreadCaptureMM", "MicroSpreadMM", "InventorySkewMM", "GridMM")
    rows = []
    for r in ranking:
        name = r.get("name", "")
        if name not in mm_names:
            continue
        s24 = r.get("stats_24h") or {}
        rows.append({
            "name": name,
            "pnl_bp_24h": s24.get("pnl_bp"),
            "trades_24h": s24.get("total_trades"),
            "win_rate_pct_24h": s24.get("win_rate_pct"),
            "total_pnl_bp_lifetime": r.get("total_pnl_bp"),
        })
    rows.sort(key=lambda x: -(x.get("pnl_bp_24h") or 0))
    return {
        "mm_components_24h": rows,
        "hypothesis": "UMM edge may be SpreadCapture + InventorySkew + MicrostructureSelection composite",
        "auto_promotion": False,
    }


def build_report() -> Dict[str, Any]:
    st = json.loads(STATE.read_text(encoding="utf-8"))
    umm = st.get("umm") or {}
    trades = list(umm.get("trades") or [])
    # Prefer last 24h window if ts available
    now = float(st.get("timestamp") or time_now())
    cutoff = now - 24 * 3600
    t24 = [t for t in trades if float(t.get("ts") or 0) >= cutoff]
    if not t24:
        t24 = trades
    attr = _sum_bucket(t24)
    net = sum(float(t.get("pnl_bp") or 0) for t in t24)
    report = {
        "csr": 541,
        "ts_jst": datetime.now(JST).strftime("%Y-%m-%dT%H:%M:%S%z"),
        "champion": "UMM_v1_CSR504_CHAMPION_CANDIDATE",
        "params_changed": False,
        "enforce": 0,
        "net_pnl_bp_buffer": round(net, 2),
        "n_trades_buffer": len(t24),
        "buffer_note": "state trades buffer (≤2000) · rolling · not identical to Discord 22:00 primary",
        "stats_1h_state": umm.get("stats_1h"),
        "stats_24h_state": umm.get("stats_24h"),
        "attribution": attr,
        "tree": {
            "UMM_NET_PNL_bp": round(net, 2),
            "Spread_Capture": (attr["by_exit_class"].get("Spread_Capture_Likely") or {}).get("pnl_bp"),
            "Spread_Capture_MakerClose": (attr["by_exit_class"].get("Spread_Capture_MakerClose") or {}).get("pnl_bp"),
            "Normal_Exit_TP": (attr["by_exit_class"].get("Normal_Exit_TP") or {}).get("pnl_bp"),
            "Hard_Stop": (attr["by_exit_class"].get("Hard_Stop") or {}).get("pnl_bp"),
            "Adverse_or_Friction_Likely": (attr["by_exit_class"].get("Adverse_or_Friction_Likely") or {}).get("pnl_bp"),
            "Long_Inventory": (attr["by_side"].get("buy") or {}).get("pnl_bp"),
            "Short_Inventory": (attr["by_side"].get("sell") or {}).get("pnl_bp"),
            "Inventory_Skew": "NEED_QUOTE_LEVEL_JOIN",
            "Adverse_Selection": "NEED_FUSION_PARQUET_JOIN",
        },
        "log_exit_sample": _log_exit_sample(),
        "arena_corroboration": _arena_mm_components(),
        "next_cf": [
            "L3_only_unwind",
            "L4_only_unwind",
            "L3L4_plus_MAE",
            "L3L4_plus_Adverse_Micro",
        ],
        "forbidden": ["ALL_EXIT_30S", "PARAM_TUNE", "LIVE"],
    }
    return report


def time_now() -> float:
    import time
    return time.time()


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    report = build_report()
    path = OUT / "2026-09-27_csr541_umm_pnl_attribution.json"
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "ok": True,
        "path": str(path),
        "net_pnl_bp_buffer": report["net_pnl_bp_buffer"],
        "n": report["n_trades_buffer"],
        "tree": report["tree"],
        "hard_stop_bp": (report["attribution"]["by_exit_class"].get("Hard_Stop") or {}),
        "tp_bp": (report["attribution"]["by_exit_class"].get("Normal_Exit_TP") or {}),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
