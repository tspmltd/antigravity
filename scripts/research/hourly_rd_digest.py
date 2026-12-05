#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/research/hourly_rd_digest.py — CURSOR x AGY Hourly R&D and Operations Digest.

Collects:
  1. CURSOR Experiment Ledger Summary (1h / 24h PASS/FAIL breakdown, latest PASS, backlog tasks)
  2. AGY Services Health & Active Shadow Rules Summary (systemd, active rules, shadow evaluation)
  3. Critic Sentinel & Audit Health Summary (latest status, alerts, SHA256)
  4. Dispatches unified hourly digest embed to Discord webhook (stdlib urllib only)

Governance Lock:
  WIRE = "NO"
  ENFORCE = 0
  LIVE = "OFF"
  AUTO_APPLY_LIVE = False
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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
# CURSOR research / LIVE-waiting strategy alerts (user-designated channel)
CURSOR_WEBHOOK_ID = "1570612187016339536"
SPECIFIED_WEBHOOK = (
    "https://discord.com/api/webhooks/1570612187016339536/"
    "IrcGwpQ_R2VoKK67bKHHngRXFxTIzwr_nifzNU_knydNKMFkQzfhhI7ZBcv4-w5G7DUy"
)

DEFAULT_LEDGER_PATH = ROOT / "data" / "audit" / "experiment_ledger.jsonl"
DEFAULT_BACKLOG_PATH = ROOT / "docs" / "research_backlog.md"
DEFAULT_ACTIVE_RULES_PATH = ROOT / "data" / "config" / "active_shadow_rules.json"
DEFAULT_SENTINEL_LOG_PATH = ROOT / "data" / "audit" / "sentinel_audit_log.jsonl"
DEFAULT_APEX_SHADOW_PATH = ROOT / "data" / "mm_research" / "apex_micro" / "shadow_hourly.jsonl"
DEFAULT_UNIFIED_LEDGER_PATH = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
DEFAULT_APEX_RULES_PATH = ROOT / "bots" / "apex_micro" / "config" / "active_alpha_rules.json"
DEFAULT_DIGEST_HISTORY_PATH = ROOT / "data" / "audit" / "hourly_rd_digest_history.jsonl"
DEFAULT_UNIFIED_HOUR_SNAP_PATH = (
    ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_hourly_boundary.jsonl"
)


def _finite_or_none(v: Any) -> Optional[float]:
    """Return float(v) only when finite; None/NaN/inf/non-numeric → None."""
    if v is None:
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(x):
        return None
    return x


def _fmt_num(v: Any, spec: str, na: str = "N/A") -> str:
    """Safe numeric format for digest strings (None/NaN/inf → na)."""
    x = _finite_or_none(v)
    if x is None:
        return na
    return format(x, spec)


def hour_aligned_bounds(now: Optional[datetime] = None) -> Tuple[datetime, datetime]:
    """Completed clock hour [H-1:00, H:00) in JST — matches Unified :00 report boundary."""
    now = now or datetime.now(JST)
    hour_end = now.replace(minute=0, second=0, microsecond=0)
    hour_start = hour_end - timedelta(hours=1)
    return hour_start, hour_end


def _parse_trade_ts(t: Dict[str, Any]) -> Optional[datetime]:
    t_str = t.get("exit_time") or t.get("time") or t.get("entry_time")
    if not t_str:
        return None
    try:
        dt = datetime.fromisoformat(str(t_str))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=JST)
        return dt.astimezone(JST)
    except Exception:
        return None


def compute_unified_1h_from_ledger(
    unified_ledger_path: Path,
    hour_start: datetime,
    hour_end: datetime,
) -> Dict[str, Any]:
    """Count UNIFIED trades in [hour_start, hour_end) using exit/time stamps."""
    trades = 0
    pnl_jpy = 0.0
    ret_bps: List[float] = []
    if not unified_ledger_path.exists():
        return {
            "trades_count": 0,
            "pnl_jpy": 0.0,
            "mean_ret_bp": 0.0,
            "pnl_bp": 0.0,
            "window_start_jst": hour_start.isoformat(),
            "window_end_jst": hour_end.isoformat(),
        }
    # Scan from end; stop once timestamps fall before hour_start
    try:
        with unified_ledger_path.open("r", encoding="utf-8", errors="replace") as f:
            f.seek(0, 2)
            size = f.tell()
            # Read up to last ~8MB (covers multi-hour high-volume)
            f.seek(max(0, size - 8 * 1024 * 1024))
            if size > 8 * 1024 * 1024:
                f.readline()
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    t = json.loads(line)
                except Exception:
                    continue
                if t.get("sim_model") != "liveparity_v1":
                    continue
                if t.get("sim_model_version") != "live282_v2_strict":
                    continue
                dt = _parse_trade_ts(t)
                if dt is None:
                    continue
                if dt < hour_start:
                    continue
                if dt >= hour_end:
                    continue
                trades += 1
                pnl_jpy += float(t.get("pnl_jpy", 0.0) or 0.0)
                ret_bps.append(float(t.get("ret_bp", 0.0) or 0.0))
    except Exception:
        pass
    mean_ret = (sum(ret_bps) / len(ret_bps)) if ret_bps else 0.0
    pnl_bp = float(sum(ret_bps))
    median_bp = 0.0
    leave_top3 = 0.0
    pf = 0.0
    max_dd = 0.0
    if ret_bps:
        import numpy as np
        from scripts.research.prot_normal_paired import leave_top_k_net_bp

        arr = np.asarray(ret_bps, dtype=float)
        median_bp = float(np.median(arr))
        leave_top3 = float(leave_top_k_net_bp(ret_bps, 3))
        wins = float(arr[arr > 0].sum())
        losses = float((-arr[arr < 0]).sum())
        pf = wins / losses if losses > 0 else (999.0 if wins > 0 else 0.0)
        eq = np.cumsum(arr)
        peak = np.maximum.accumulate(eq)
        max_dd = float((eq - peak).min())
    return {
        "trades_count": trades,
        "pnl_jpy": round(pnl_jpy, 2),
        "mean_ret_bp": round(mean_ret, 4),
        "pnl_bp": round(pnl_bp, 4),
        "median_bp": round(median_bp, 4),
        "leave_top3_net_bp": round(leave_top3, 4),
        "PF": round(pf, 4),
        "maxDD": round(max_dd, 4),
        "window_start_jst": hour_start.isoformat(),
        "window_end_jst": hour_end.isoformat(),
    }


def append_digest_history(record: Dict[str, Any], path: Path = DEFAULT_DIGEST_HISTORY_PATH) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def append_unified_hour_snapshot(
    record: Dict[str, Any], path: Path = DEFAULT_UNIFIED_HOUR_SNAP_PATH
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")

# CURSOR strategy display names (technical id → 通称)
# NOTE: aliases are SHADOW/research labels — not LIVE-promotion status.
STRATEGY_ALIASES: Dict[str, str] = {
    "P8_PASS": "PegTrail",
    "Phase8 P8_PASS": "PegTrail",
    "MakerOffset_TrailTP15": "PegTrail",
    "ML_VACUUM_VETO_20261113_150725": "VacuumGate",
    "ML_VACUUM_VETO": "VacuumGate",
    "ML_FRESH_COMBO_20261113_150725": "FreshCombo",
    "ML_FRESH_COMBO": "FreshCombo",
    "ML_AUTO_TOXIC_20261113_144714": "ToxicDepth",
    "ML_AUTO_TOXIC": "ToxicDepth",
    "ML_INVENTORY_HAZARD": "InventoryHazard",
    "CSR539_ADVERSE_VETO_GATE": "AdverseVeto",
    "CSR539_ADVERSE_HEALTH_20261113_152500": "AdverseHealth",
    "CSR539_ADVERSE_HEALTH_20261113_153439": "AdverseHealth",
}

# Pre-liveparity frozen KPIs must never appear in digest notifications.
_STALE_KPI_MARKERS = (
    "4708",
    "UNIFIED_MAIN_PROT",
    "P8_PASS PASS black-ink",
    "Net=+4708",
    "2026-11-13",
    "2026-11-15",
    "1285",
    "1262",
    "872",
)


def redact_stale_kpi_text(text: str, *, fallback: str = "redacted(pre-liveparity KPI)") -> str:
    """Hide frozen pre-liveparity numbers/reasons from Discord-facing text."""
    s = str(text or "").strip()
    if not s:
        return s
    if any(m in s for m in _STALE_KPI_MARKERS):
        return fallback
    return s


# Backward-compatible aliases (tests / callers); no longer used for display tagging.
STALE_NON_LIVEPARITY_TAG = "[旧基準/非liveparity・LIVE対象外]"
STALE_OOS_ASOF = ""  # removed from notifications (was hardcoded 2026-11-13..15)


def annotate_stale_non_liveparity(text: str) -> str:
    """Deprecated: digest no longer shows offline OOS; redact instead of tagging."""
    return redact_stale_kpi_text(text)


def demote_apex_baseline_reason(reason: str) -> str:
    """Redact PegTrail/APEX reasons that cite pre-liveparity +4708 / UNIFIED_MAIN."""
    return redact_stale_kpi_text(
        reason, fallback="entry reason redacted (pre-liveparity KPI; LIVE=OFF)"
    )

_LAST_SEND_TS: float = 0.0
THROTTLE_INTERVAL_SEC: float = 2.0


def strategy_display_name(rule_id: str) -> str:
    rid = str(rule_id or "")
    if rid in STRATEGY_ALIASES:
        return STRATEGY_ALIASES[rid]
    for k, v in STRATEGY_ALIASES.items():
        if k in rid:
            return v
    return rid


def _throttle() -> None:
    global _LAST_SEND_TS
    now = time.time()
    elapsed = now - _LAST_SEND_TS
    if elapsed < THROTTLE_INTERVAL_SEC:
        time.sleep(THROTTLE_INTERVAL_SEC - elapsed)
    _LAST_SEND_TS = time.time()


def resolve_webhook_url() -> str:
    """Resolve target Discord webhook URL with fallback hierarchy."""
    env_url = os.environ.get("AGY_RESEARCH_DISCORD_WEBHOOK")
    if env_url:
        return env_url
    cfg_p = ROOT / "data" / "config" / "discord_webhooks.json"
    if cfg_p.exists():
        try:
            with cfg_p.open("r", encoding="utf-8") as f:
                data = json.load(f)
                url = (
                    data.get("cursor_research_webhook")
                    or data.get("default_research_webhook")
                )
                if url:
                    return str(url)
        except Exception:
            pass
    return SPECIFIED_WEBHOOK


def collect_live_waiting_summary(
    apex_rules_path: Path = DEFAULT_APEX_RULES_PATH,
    active_rules_path: Path = DEFAULT_ACTIVE_RULES_PATH,
    apex_shadow_path: Path = DEFAULT_APEX_SHADOW_PATH,
    unified_ledger_path: Path = DEFAULT_UNIFIED_LEDGER_PATH,
) -> Dict[str, Any]:
    """Split 1h rolling CF Saved-bp from offline OOS cumulative evidence."""
    from scripts.research.shadow_counterfactual_1h import (
        format_cf_line,
        run_shadow_counterfactual_1h,
    )

    rolling_1h_lines: List[str] = []
    apex_live = "OFF"
    apex_entry = False
    apex_src = "-"
    apex_reason = "-"
    cf_bundle: Dict[str, Any] = {}

    peg_1h: Dict[str, Any] = {}
    if apex_shadow_path.exists():
        try:
            last = ""
            with apex_shadow_path.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.strip():
                        last = line.strip()
            if last:
                peg_1h = json.loads(last)
        except Exception:
            peg_1h = {}

    if apex_rules_path.exists():
        try:
            with apex_rules_path.open("r", encoding="utf-8") as f:
                ar = json.load(f)
            apex_live = str(ar.get("LIVE", "OFF"))
            apex_entry = bool(ar.get("entry_enabled", False))
            apex_src = str(ar.get("source") or ar.get("strategy") or "-")
            apex_reason = demote_apex_baseline_reason(
                str(ar.get("entry_enabled_reason") or "-")
            )
            # Do not surface frozen UNIFIED_MAIN / +4708 / P8_ref OOS in digest.
            alias = strategy_display_name(apex_src)
            status = str(peg_1h.get("status") or peg_1h.get("verdict") or "-")
            n = peg_1h.get("n")
            if n is None:
                n = 0
            n = int(n)
            pf = peg_1h.get("pf")
            net = peg_1h.get("net_bp")
            sc = peg_1h.get("scorecard") if isinstance(peg_1h.get("scorecard"), dict) else {}
            if (not apex_entry) or status == "BRAKED":
                line = (
                    f"**{alias}** (`P8_PASS`) 1h N=0 | PF=N/A | Net=0.00bp | "
                    f"Status=BRAKED (0 trades in window) entry={apex_entry} LIVE=OFF"
                )
            elif n <= 0 or pf is None:
                st = status if status in ("ZERO_SIGNAL", "NO_TRADES") else "ZERO_SIGNAL"
                line = (
                    f"**{alias}** (`P8_PASS`) 1h N=0 | PF=N/A | Net=0.00bp | "
                    f"Status={st} signals={sc.get('signals', '?')} "
                    f"pulls_3s={sc.get('pulls_3s', '?')} no_fill={sc.get('no_fill', '?')} "
                    f"entry={apex_entry} LIVE=OFF"
                )
            else:
                line = (
                    f"**{alias}** (`P8_PASS`) 1h N={n} PF={float(pf):.4f} "
                    f"Net={float(net or 0.0):+.2f}bp Verdict=`{status}` "
                    f"entry={apex_entry} LIVE=OFF"
                )
            rolling_1h_lines.append(line)
        except Exception:
            pass

    shadow_n = 0
    seen_alias: set = set()
    hour_start, hour_end = hour_aligned_bounds()
    try:
        cf_bundle = run_shadow_counterfactual_1h(
            hour_start=hour_start,
            hour_end=hour_end,
            ledger_path=unified_ledger_path,
            rules_path=active_rules_path,
            enrich_book=True,
        )
    except Exception as e:
        cf_bundle = {"results": [], "error": str(e), "unified_trades_n": 0}

    cf_by_id = {str(r.get("rule_id")): r for r in (cf_bundle.get("results") or [])}

    if active_rules_path.exists():
        try:
            with active_rules_path.open("r", encoding="utf-8") as f:
                cfg = json.load(f)
            rules = cfg.get("active_rules") or []
            shadow_n = len(rules)
            for r in rules[:12]:
                rid = str(r.get("rule_id", "?"))
                alias = strategy_display_name(rid)
                if alias in seen_alias and alias == "AdverseHealth":
                    continue
                seen_alias.add(alias)
                # Offline OOS cumulative (asof / 1285 / 1262 / 872 / +4708) is intentionally
                # omitted from digest notifications — only 1h liveparity CF is shown.
                metrics = cf_by_id.get(rid) or {
                    "triggered_count": 0,
                    "saved_bp": 0.0,
                    "remaining_net_bp": 0.0,
                    "bad_skip_count": 0,
                }
                rolling_1h_lines.append(format_cf_line(alias, rid, metrics))
            # PosEV 3-exit + EntryEV first (1024-char Discord field budget)
            eev_lines: List[str] = []
            try:
                from scripts.research.position_ev_cf_1h import (
                    format_digest_lines as _pos_ev_lines,
                    run_cf as _pos_ev_cf,
                )

                _pcf = _pos_ev_cf(hour_start=hour_start, hour_end=hour_end)
                eev_lines.extend(_pos_ev_lines(_pcf))
            except Exception as _pev_exc:
                eev_lines.append(
                    f"**PosEV_Exit1_UnifiedMM** ERROR={type(_pev_exc).__name__}"
                )
            try:
                from scripts.research.entry_ev_counterfactual_1h import (
                    run_cf as _entry_ev_cf,
                    run_cf_v3 as _entry_ev_cf_v3,
                )

                eev3 = _entry_ev_cf_v3(hour_start=hour_start, hour_end=hour_end)
                eev_lines.append(
                    f"**EntryEV_V3** (`Rule_ENTRY_V3_TOXIC_GATE`) "
                    f"Pass_N={eev3.get('Pass_N', 0)} "
                    f"Skip_N={eev3.get('Skip_N', 0)} "
                    f"Net_Delta_bp={float(eev3.get('Net_Delta_bp') or 0.0):+.2f} "
                    f"Remaining_Net_bp={float(eev3.get('Remaining_Net_bp') or 0.0):+.2f} "
                    f"Prime_ZeroMFE={float(eev3.get('Prime_ZeroMFE_pct') or 0.0):.1f} "
                    f"Toxic_ZeroMFE={float(eev3.get('Toxic_ZeroMFE_pct') or 0.0):.1f}"
                )
                eev = _entry_ev_cf(hour_start=hour_start, hour_end=hour_end)
                eev_lines.append(
                    f"**EntryEV_Observer** (`Rule_ENTRY_EV_GATE` V2) "
                    f"Pass_N={eev.get('Pass_N', 0)} "
                    f"Skip_N(Tail)={eev.get('Skip_N', 0)} "
                    f"Watch_N={eev.get('Watch_N', 0)} "
                    f"Net_Delta_bp={float(eev.get('Net_Delta_bp') or 0.0):+.2f} "
                    f"Remaining_Net_bp={float(eev.get('Remaining_Net_bp') or 0.0):+.2f}"
                )
            except Exception as _eev_exc:
                eev_lines.append(
                    f"**EntryEV_V3** (`Rule_ENTRY_V3_TOXIC_GATE`) ERROR={type(_eev_exc).__name__}"
                )
            # Phase B: ContEV OR p vs p-only A/B + Entry-Aware IH on same UNIFIED_CF window
            abv = cf_bundle.get("ab_variants") or {}
            for key in ("Rule_P_ONLY", "Rule_CONTEV_OR_P", "Rule_ENTRY_AWARE_IH"):
                m = abv.get(key)
                if isinstance(m, dict):
                    rolling_1h_lines.append(format_cf_line(key, key, m))
            for _el in reversed(eev_lines):
                rolling_1h_lines.insert(0, _el)
        except Exception:
            pass

    return {
        "rolling_1h_lines": rolling_1h_lines[:12],
        "oos_cumulative_lines": [],  # suppressed: no frozen offline OOS in digest
        "waiting_lines": rolling_1h_lines[:12],
        "score_lines": rolling_1h_lines[:12],
        "waiting_count": len(rolling_1h_lines),
        "shadow_active_n": shadow_n,
        "apex_live": apex_live,
        "apex_entry_enabled": apex_entry,
        "apex_source": apex_src,
        "apex_reason": apex_reason[:200],
        "shadow_cf_1h": cf_bundle,
        "pegtrail_1h": {
            "n": peg_1h.get("n"),
            "pf": peg_1h.get("pf"),
            "net_bp": peg_1h.get("net_bp"),
            "verdict": peg_1h.get("verdict"),
            "status": peg_1h.get("status"),
            "entry_enabled": peg_1h.get("entry_enabled"),
            "scorecard": peg_1h.get("scorecard") or {},
            "ts_jst": peg_1h.get("ts_jst"),
            "window_start_jst": peg_1h.get("window_start_jst"),
            "window_end_jst": peg_1h.get("window_end_jst"),
            "sample_count": peg_1h.get("sample_count"),
        },
    }


def collect_ledger_summary(ledger_path: Path) -> Dict[str, Any]:
    """Aggregate experiment ledger records for 1h, 24h, and latest PASS."""
    total_records = 0
    now_jst = datetime.now(JST)
    t_1h = now_jst - timedelta(hours=1)
    t_24h = now_jst - timedelta(hours=24)

    h1_counts = {"PASS": 0, "FAIL": 0, "NEED_MORE_DATA": 0}
    h24_counts = {"PASS": 0, "FAIL": 0, "NEED_MORE_DATA": 0}
    latest_pass: Optional[Dict[str, Any]] = None
    tf_h24 = {"PASS": 0, "FAIL": 0, "NEED_MORE_DATA": 0, "total": 0}
    latest_tf: Optional[Dict[str, Any]] = None

    if ledger_path.exists():
        with ledger_path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                total_records += 1
                try:
                    r = json.loads(line)
                except Exception:
                    continue

                v = r.get("verdict", "UNKNOWN")
                if v == "PASS":
                    latest_pass = r

                hid = str(r.get("hypothesis_id") or "")
                is_tf = hid.startswith("TF_") or str(r.get("family") or "") == "TAPE_FEATURE_LAB_STAGE2"

                ts_str = r.get("ts_jst") or r.get("timestamp")
                if ts_str:
                    try:
                        ts = datetime.fromisoformat(ts_str)
                        if ts >= t_1h:
                            h1_counts[v] = h1_counts.get(v, 0) + 1
                        if ts >= t_24h:
                            h24_counts[v] = h24_counts.get(v, 0) + 1
                            if is_tf:
                                tf_h24["total"] += 1
                                if v in tf_h24:
                                    tf_h24[v] = int(tf_h24[v]) + 1
                                latest_tf = r
                    except Exception:
                        pass

    return {
        "total_records": total_records,
        "h1_counts": h1_counts,
        "h24_counts": h24_counts,
        "latest_pass": latest_pass,
        "tf_h24": tf_h24,
        "latest_tf": latest_tf,
    }


def collect_backlog_remaining_count(backlog_path: Path) -> int:
    """Parse remaining unverified tasks under ## Next in research backlog."""
    if not backlog_path.exists():
        return 0
    remaining = 0
    in_next_section = False
    try:
        with backlog_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith("## Next"):
                    in_next_section = True
                    continue
                if in_next_section:
                    if line.startswith("## "):
                        break
                    if line and (line[0].isdigit() and "." in line[:3]):
                        remaining += 1
                    elif line.startswith("- [ ]") or line.startswith("- "):
                        remaining += 1
    except Exception:
        remaining = 0
    return remaining


def collect_tape_feature_queue_summary(backlog_path: Path) -> Dict[str, Any]:
    """Summarize ## Queue statuses for Tape Feature Discovery (Phase B)."""
    summary: Dict[str, Any] = {
        "total": 0,
        "by_status": {},
        "sample_ids": [],
    }
    if not backlog_path.exists():
        return summary
    try:
        from scripts.research.tape_feature_lab.queue_io import read_queue, summarize_queue

        counts = summarize_queue(backlog_path)
        summary["by_status"] = {k: v for k, v in counts.items() if k != "total"}
        summary["total"] = int(counts.get("total") or 0)
        items = read_queue(backlog_path)
        summary["sample_ids"] = [q.id for q in items[:8]]
    except Exception as exc:
        summary["error"] = f"{type(exc).__name__}: {exc}"
    return summary


def collect_auto_discovery_summary(
    out_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Phase C: auto_specs / promotions / latest scorecard peak_rss summary."""
    out_dir = out_dir or (ROOT / "data" / "mm_research" / "tape_feature_lab")
    summary: Dict[str, Any] = {
        "active": 0,
        "rejected": 0,
        "tombstone": 0,
        "new": 0,
        "promoted_review": 0,
        "peak_rss_mb": None,
        "n_features": None,
        "discover_skipped_rss": None,
        "latest_scorecard": None,
    }
    try:
        specs_path = out_dir / "auto_specs.jsonl"
        if specs_path.exists():
            by_status: Dict[str, int] = {}
            n_new = 0
            for line in specs_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    doc = json.loads(line)
                except Exception:
                    continue
                st = str(doc.get("status") or "active")
                by_status[st] = by_status.get(st, 0) + 1
                # "new" ≈ created in last 24h by created_run_id prefix date
                rid = str(doc.get("created_run_id") or "")
                if len(rid) >= 8:
                    try:
                        from datetime import datetime as _dt

                        created = _dt.strptime(rid[:8], "%Y%m%d").replace(tzinfo=JST)
                        age_h = (datetime.now(JST) - created).total_seconds() / 3600.0
                        if age_h <= 24.0 and st == "active":
                            n_new += 1
                    except Exception:
                        pass
            summary["active"] = int(by_status.get("active") or 0)
            summary["rejected"] = int(by_status.get("rejected") or 0)
            summary["tombstone"] = int(by_status.get("tombstone") or 0)
            summary["new"] = int(n_new)

        promo_path = out_dir / "promotions_pending.json"
        if promo_path.exists():
            try:
                promo = json.loads(promo_path.read_text(encoding="utf-8"))
                pending = promo.get("pending") if isinstance(promo, dict) else promo
                summary["promoted_review"] = len(pending or [])
            except Exception:
                summary["promoted_review"] = 0

        cards = sorted(out_dir.glob("stage*_scorecard_*.json"))
        if cards:
            latest = max(cards, key=lambda p: p.stat().st_mtime)
            summary["latest_scorecard"] = latest.name
            try:
                doc = json.loads(latest.read_text(encoding="utf-8"))
                summary["peak_rss_mb"] = doc.get("peak_rss_mb")
                summary["n_features"] = doc.get("n_features")
                disc = doc.get("discover") or doc.get("auto_discover") or {}
                if isinstance(disc, dict) and "skipped_rss" in disc:
                    summary["discover_skipped_rss"] = disc.get("skipped_rss")
            except Exception:
                pass
    except Exception as exc:
        summary["error"] = f"{type(exc).__name__}: {exc}"
    return summary


def collect_systemd_services_health() -> Dict[str, str]:
    """Check active/inactive status of essential AGY systemd units."""
    units = [
        "agy-shadow-sync.service",
        "agy-unified-dryrun.service",
        "agy-market-feeder.service",
        "agy-tape-feature-lab.timer",
        "agy-critic-sentinel.timer",
        "agy-hourly-rd-digest.timer",
        # Observed (may be inactive after Phase A stop — not essential):
        "apex-evolution.service",
        "agy-ml-trainer.timer",
        "agy-live-ev-research.timer",
    ]
    status_map = {}
    for u in units:
        try:
            res = subprocess.run(
                ["systemctl", "is-active", u],
                capture_output=True,
                text=True,
                timeout=5,
            )
            status_map[u] = res.stdout.strip() or "inactive"
        except Exception:
            status_map[u] = "unknown"
    return status_map


def collect_active_shadow_rules(active_rules_path: Path) -> Dict[str, Any]:
    """Inspect active shadow rules config and governance lock status."""
    if not active_rules_path.exists():
        return {
            "active_count": 0,
            "rule_ids": [],
            "governance_lock": "MISSING",
        }
    try:
        with active_rules_path.open("r", encoding="utf-8") as f:
            data = json.load(f)
        rules = data.get("active_rules", [])
        rule_ids = [r.get("rule_id", "UNKNOWN") for r in rules]
        glock = data.get("governance_lock", {})
        lock_str = (
            f"WIRE={glock.get('WIRE','?')} / ENFORCE={glock.get('ENFORCE','?')} / "
            f"LIVE={glock.get('LIVE','?')} / AUTO_APPLY_LIVE={glock.get('AUTO_APPLY_LIVE','?')}"
        )
        return {
            "active_count": len(rules),
            "rule_ids": rule_ids,
            "governance_lock": lock_str,
            "target_env": data.get("target_env", "UNKNOWN"),
        }
    except Exception as e:
        return {
            "active_count": 0,
            "rule_ids": [],
            "governance_lock": f"ERROR: {e}",
            "target_env": "ERROR",
        }


def collect_shadow_eval_summary(
    apex_shadow_path: Path,
    unified_ledger_path: Path,
) -> Dict[str, Any]:
    """Collect PegTrail 1h + UNIFIED 1h using hour-aligned [H-1, H) boundary."""
    apex_summary: Dict[str, Any] = {
        "n": 0,
        "pf": None,
        "net_bp": 0.0,
        "status": "NO_DATA",
        "verdict": "-",
    }
    if apex_shadow_path.exists():
        try:
            last_line = ""
            with apex_shadow_path.open("r", encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        last_line = line.strip()
            if last_line:
                d = json.loads(last_line)
                apex_summary = {
                    "ts_jst": d.get("ts_jst", ""),
                    "n": int(d.get("n") or 0),
                    "pf": d.get("pf"),
                    "net_bp": float(d.get("net_bp") or 0.0),
                    "verdict": d.get("verdict", ""),
                    "status": d.get("status") or d.get("verdict") or "OK",
                    "entry_enabled": d.get("entry_enabled"),
                    "scorecard": d.get("scorecard") or {},
                    "window_start_jst": d.get("window_start_jst"),
                    "window_end_jst": d.get("window_end_jst"),
                    "sample_count": d.get("sample_count", d.get("n")),
                }
        except Exception:
            pass

    hour_start, hour_end = hour_aligned_bounds()
    unified_1h = compute_unified_1h_from_ledger(unified_ledger_path, hour_start, hour_end)
    append_unified_hour_snapshot(
        {
            "ts_jst": datetime.now(JST).isoformat(),
            "source": "hourly_rd_digest",
            **unified_1h,
        }
    )

    return {
        "apex_micro_latest": apex_summary,
        "unified_dryrun_1h": unified_1h,
    }


def collect_sentinel_status(sentinel_log_path: Path) -> Dict[str, Any]:
    """Retrieve latest critic sentinel status and SHA256 from log."""
    if not sentinel_log_path.exists():
        return {
            "status": "NO_SENTINEL_LOG",
            "alert_count": 0,
            "stdout_sha256": "NONE",
            "timestamp": "",
        }
    try:
        last_line = ""
        with sentinel_log_path.open("r", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    last_line = line.strip()
        if last_line:
            d = json.loads(last_line)
            sha = hashlib.sha256(last_line.encode("utf-8")).hexdigest()[:8]
            return {
                "status": d.get("status", "UNKNOWN"),
                "alert_count": d.get("alert_count", len(d.get("alerts", []))),
                "stdout_sha256": sha,
                "timestamp": d.get("ts_jst", ""),
            }
    except Exception:
        pass
    return {
        "status": "PARSE_ERROR",
        "alert_count": 0,
        "stdout_sha256": "NONE",
        "timestamp": "",
    }


def build_hourly_digest_payload(
    ledger: Dict[str, Any],
    backlog_count: int,
    services: Dict[str, str],
    active_rules: Dict[str, Any],
    shadow_eval: Dict[str, Any],
    sentinel: Dict[str, Any],
    live_waiting: Optional[Dict[str, Any]] = None,
    queue_summary: Optional[Dict[str, Any]] = None,
    auto_summary: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Construct formatted Discord Embed payload strictly adhering to fact-only rules."""
    now_jst = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")
    live_waiting = live_waiting or {}
    queue_summary = queue_summary or {}
    auto_summary = auto_summary or {}

    # Format 1h & 24h ledger counts
    h1 = ledger["h1_counts"]
    h24 = ledger["h24_counts"]
    tot = ledger["total_records"]
    lp = ledger.get("latest_pass")
    if lp:
        lp_id = lp.get("hypothesis_id", "NONE")
        lp_n = lp.get("n_oos") if lp.get("n_oos") is not None else lp.get("oos_n")
        if lp_n is None:
            lp_n = lp.get("n")
        lp_net = lp.get("net_delta_bp")
        if lp_net is None:
            lp_net = lp.get("net_bp")
        lp_p = lp.get("p_value")
        feats = lp.get("features") or []
        if not isinstance(feats, list):
            feats = []
        lp_features = ", ".join(str(x) for x in feats)
        lp_txt = (
            f"`{lp_id}` (Net={_fmt_num(lp_net, '+.2f')}bp, "
            f"N={_fmt_num(lp_n, '.0f')}, p={_fmt_num(lp_p, '.4e')})\n"
            f"Features: `{lp_features}`"
        )
    else:
        lp_txt = "NONE"

    q_by = queue_summary.get("by_status") or {}
    q_line = (
        f"• Tape Feature Queue: total=**{int(queue_summary.get('total') or 0)}** "
        f"pending={q_by.get('pending', 0)} running={q_by.get('running', 0)} "
        f"pass_s1={q_by.get('pass_stage1', 0)} fail={q_by.get('fail', 0)} "
        f"pass_s2={q_by.get('pass_stage2', 0)} rejected={q_by.get('rejected', 0)}"
    )
    skip_rss = auto_summary.get("discover_skipped_rss")
    skip_txt = "yes" if skip_rss is True else ("no" if skip_rss is False else "n/a")
    peak = auto_summary.get("peak_rss_mb")
    peak_txt = f"{float(peak):.1f}MB" if peak is not None else "n/a"
    nfeat = auto_summary.get("n_features")
    auto_line = (
        f"• Auto discover: active=**{int(auto_summary.get('active') or 0)}** "
        f"rejected={int(auto_summary.get('rejected') or 0)} "
        f"new24h={int(auto_summary.get('new') or 0)} "
        f"promoted_review={int(auto_summary.get('promoted_review') or 0)} "
        f"n_features={nfeat if nfeat is not None else 'n/a'} "
        f"peak_rss={peak_txt} discover_skip_rss={skip_txt}"
    )
    tf24 = ledger.get("tf_h24") or {}
    ltf = ledger.get("latest_tf")
    if ltf:
        tf_line = (
            f"• TF_ ledger 24h: n=**{int(tf24.get('total') or 0)}** "
            f"PASS={tf24.get('PASS', 0)} FAIL={tf24.get('FAIL', 0)} "
            f"NEED={tf24.get('NEED_MORE_DATA', 0)} "
            f"latest=`{ltf.get('hypothesis_id')}` verd={ltf.get('verdict')}"
        )
    else:
        tf_line = (
            f"• TF_ ledger 24h: n=**{int(tf24.get('total') or 0)}** "
            f"PASS={tf24.get('PASS', 0)} FAIL={tf24.get('FAIL', 0)} "
            f"NEED={tf24.get('NEED_MORE_DATA', 0)} (none)"
        )
    ledger_val = (
        f"• 累計実験数: **{tot}件** | 未検証バックログ(Next): **{backlog_count}件**\n"
        f"{q_line}\n"
        f"{auto_line}\n"
        f"{tf_line}\n"
        f"• 直近1時間: PASS=**{h1.get('PASS',0)}** / FAIL=**{h1.get('FAIL',0)}** / NEED_DATA=**{h1.get('NEED_MORE_DATA',0)}**\n"
        f"• 直近24時間: PASS=**{h24.get('PASS',0)}** / FAIL=**{h24.get('FAIL',0)}** / NEED_DATA=**{h24.get('NEED_MORE_DATA',0)}**\n"
        f"• 最新PASS仮説:\n{lp_txt}"
    )

    # Format services status
    srv_lines = []
    for k, v in services.items():
        symbol = "🟢" if v == "active" else "🔴"
        srv_lines.append(f"{symbol} `{k}`: {v}")
    services_val = "\n".join(srv_lines)

    # Format active shadow rules (通称併記)
    r_ids = active_rules.get("rule_ids", [])
    named = [f"**{strategy_display_name(r)}** (`{r}`)" for r in r_ids]
    r_ids_str = ", ".join(named) if named else "(none)"
    active_rules_val = (
        f"• 昇格中ルール数: **{active_rules.get('active_count',0)}件**\n"
        f"• 通称/ID: {r_ids_str}\n"
        f"• ガバナンス: `{active_rules.get('governance_lock')}`\n"
        f"• 対象環境: `{active_rules.get('target_env')}`"
    )

    # Format shadow evaluation (1h rolling only)
    apex = shadow_eval.get("apex_micro_latest", {})
    uni = shadow_eval.get("unified_dryrun_1h", {})
    apex_n = int(apex.get("n") or 0)
    apex_status = str(apex.get("status") or apex.get("verdict") or "-")
    if apex_status == "BRAKED" or (
        apex_n <= 0 and str(apex.get("entry_enabled")).lower() == "false"
    ):
        peg_line = (
            "• **PegTrail** (APEX 1h Rolling / LIVE=OFF): "
            "N=0 | PF=N/A | Net=0.00bp | Status=BRAKED (0 trades in window)"
        )
    elif apex_n <= 0 or apex.get("pf") is None:
        peg_line = (
            "• **PegTrail** (APEX 1h Rolling / LIVE=OFF): "
            "N=0 | PF=N/A | Net=0.00bp | "
            f"Status={apex_status if apex_status not in ('-', 'OK', 'NO_DATA') else 'ZERO_SIGNAL'}"
        )
    else:
        peg_line = (
            "• **PegTrail** (APEX 1h Rolling / LIVE=OFF): "
            f"N={apex_n}, PF={float(apex.get('pf')):.4f}, "
            f"Net={float(apex.get('net_bp') or 0.0):+.2f}bp, Verdict=`{apex_status}`"
        )
    uni_win = (
        f"{uni.get('window_start_jst', '?')} .. {uni.get('window_end_jst', '?')}"
    )
    ab_line = "UNIFIED A/B (LaneB_ML vs LaneA_Base): 1h Δ=+0.00bp | Cum Δ=+0.00bp (N=0, BadSkip=0.0%, LIVE=OFF)"
    try:
        from scripts.research.unified_ab_metrics import hour_aligned_ab

        ab = hour_aligned_ab(DEFAULT_UNIFIED_LEDGER_PATH)
        ab_line = str(ab.get("line") or ab_line)
        shadow_eval["unified_ab"] = ab
    except Exception as _ab_exc:
        ab_line = f"{ab_line} | AB_ERR={type(_ab_exc).__name__}"

    shadow_val = (
        f"{peg_line}\n"
        f"• **UNIFIED Dryrun liveparity_v1 (直近1h / hour-aligned)**: "
        f"N=**{_fmt_num(uni.get('trades_count'), '.0f', na='0')}**, "
        f"med=**{_fmt_num(uni.get('median_bp'), '+.2f')}**, "
        f"L3=**{_fmt_num(uni.get('leave_top3_net_bp'), '+.2f')}**, "
        f"PF=**{_fmt_num(uni.get('PF'), '.2f')}**, "
        f"maxDD=**{_fmt_num(uni.get('maxDD'), '+.2f')}**, "
        f"mean=**{_fmt_num(uni.get('mean_ret_bp'), '+.2f')}bp**, "
        f"sum=**{_fmt_num(uni.get('pnl_bp'), '+.2f')}bp**, "
        f"PnL=**{_fmt_num(uni.get('pnl_jpy'), '+.2f')} JPY**\n"
        f"• window=`{uni_win}`\n"
        f"• {ab_line}"
    )

    # Format sentinel
    sen_stat = sentinel.get("status", "UNKNOWN")
    sen_symbol = "🟢" if "SENTINEL_ALL_CLEAR" in str(sen_stat) else "⚠️"
    sentinel_val = (
        f"{sen_symbol} ステータス: `{sen_stat}` (検知アラート: {sentinel.get('alert_count',0)}件)\n"
        f"• 最新ログSHA256: `{sentinel.get('stdout_sha256','NONE')}`\n"
        f"• 検査時刻: {sentinel.get('timestamp','-')}"
    )

    rolling_lines = (
        live_waiting.get("rolling_1h_lines")
        or live_waiting.get("score_lines")
        or live_waiting.get("waiting_lines")
        or []
    )
    apex_reason_disp = demote_apex_baseline_reason(
        str(live_waiting.get("apex_reason") or "-")
    )
    # Prefer PosEV / EntryEV lines under Discord 1024 budget
    def _is_ev_line(x: Any) -> bool:
        s = str(x)
        return (
            "PosEV_Exit" in s
            or "EntryEV_V3" in s
            or "EntryEV_Observer" in s
        )

    eev_first = [x for x in rolling_lines if _is_ev_line(x)]
    rest_lines = [x for x in rolling_lines if not _is_ev_line(x)]
    ordered_roll = eev_first + rest_lines
    header = (
        f"• SHADOW観測行数: **{live_waiting.get('waiting_count', 0)}** "
        f"(active_rules={live_waiting.get('shadow_active_n', 0)}; "
        f"**not** LIVE-waiting count)\n"
        f"• PegTrail entry_enabled=`{live_waiting.get('apex_entry_enabled', False)}` "
        f"LIVE=`{live_waiting.get('apex_live', 'OFF')}`\n"
        f"• reason: {apex_reason_disp}\n"
        f"• **[1h Rolling UNIFIED_CF / APEX SHADOW · liveparity_v1]**\n"
    )
    body = "\n".join(f"  - {x}" for x in ordered_roll) if ordered_roll else "  - (none)"
    live_wait_val = header + body
    if len(live_wait_val) > 1024:
        # keep header + EntryEV + as many remaining as fit
        kept = []
        acc = header
        for x in ordered_roll:
            cand = acc + (("\n" if kept else "") + f"  - {x}" if not kept else f"\n  - {x}")
            # rebuild properly
            trial = header + "\n".join(f"  - {y}" for y in (kept + [x]))
            if len(trial) > 1024:
                break
            kept.append(x)
            acc = trial
        live_wait_val = header + ("\n".join(f"  - {x}" for x in kept) if kept else "  - (none)")

    embed_color = 0x2ECC71 if ("SENTINEL_ALL_CLEAR" in str(sen_stat) and all(v == "active" for v in services.values())) else 0xE67E22

    embed = {
        "title": "CURSOR 1h 実測観測 (liveparity_v1 / LIVE=OFF)",
        "color": embed_color,
        "fields": [
            {"name": "集計時刻 (JST)", "value": now_jst, "inline": True},
            {
                "name": "安全制約 (Governance Lock)",
                "value": f"WIRE={WIRE} / ENFORCE={ENFORCE} / LIVE={LIVE} / AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
                "inline": False,
            },
            {
                "name": "① 直近1時間実測（1h Rolling SHADOW / UNIFIED_CF）",
                "value": live_wait_val[:1024],
                "inline": False,
            },
            {
                "name": "② PegTrail / UNIFIED liveparity_v1 観測",
                "value": shadow_val[:1024],
                "inline": False,
            },
            {"name": "③ CURSOR 研究・実験台帳サマリー", "value": ledger_val[:1024], "inline": False},
            {"name": "④ 昇格中 SHADOW ルール構成", "value": active_rules_val[:1024], "inline": False},
            {"name": "⑤ AGY システム死活", "value": services_val[:1024], "inline": False},
            {"name": "⑥ Sentinel", "value": sentinel_val[:1024], "inline": False},
        ],
        "footer": {
            "text": (
                f"hourly_rd_digest · webhook={CURSOR_WEBHOOK_ID} · "
                "LIVE=OFF · liveparity_v1 measured only"
            )
        },
    }

    return {"embeds": [embed]}


def send_hourly_digest(
    payload: Dict[str, Any],
    webhook_url: Optional[str] = None,
) -> int:
    """Send single aggregated embed via urllib.request with rate limiting."""
    assert (
        WIRE == "NO"
        and ENFORCE == 0
        and LIVE == "OFF"
        and AUTO_APPLY_LIVE is False
    ), "GOVERNANCE_VIOLATION"

    target_url = webhook_url or resolve_webhook_url()
    _throttle()

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        target_url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "AgyHourlyDigest/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = int(resp.status)
            return status
    except urllib.error.HTTPError as e:
        print(f"[hourly_rd_digest] HTTPError {e.code}: {e.read()[:500]!r}", file=sys.stderr)
        return int(e.code)
    except Exception as e:
        print(f"[hourly_rd_digest] ERROR: {e}", file=sys.stderr)
        return -1


def run_digest_cycle(
    webhook_url: Optional[str] = None,
    dry_run: bool = False,
    ledger_path: Path = DEFAULT_LEDGER_PATH,
    backlog_path: Path = DEFAULT_BACKLOG_PATH,
    active_rules_path: Path = DEFAULT_ACTIVE_RULES_PATH,
    sentinel_log_path: Path = DEFAULT_SENTINEL_LOG_PATH,
    apex_shadow_path: Path = DEFAULT_APEX_SHADOW_PATH,
    unified_ledger_path: Path = DEFAULT_UNIFIED_LEDGER_PATH,
) -> Tuple[int, Dict[str, Any], str]:
    """Execute complete digest collection and dispatch."""
    assert (
        WIRE == "NO"
        and ENFORCE == 0
        and LIVE == "OFF"
        and AUTO_APPLY_LIVE is False
    ), "GOVERNANCE_VIOLATION"

    ledger_summary = collect_ledger_summary(ledger_path)
    backlog_count = collect_backlog_remaining_count(backlog_path)
    queue_summary = collect_tape_feature_queue_summary(backlog_path)
    auto_summary = collect_auto_discovery_summary()
    services_health = collect_systemd_services_health()
    active_rules = collect_active_shadow_rules(active_rules_path)
    shadow_eval = collect_shadow_eval_summary(apex_shadow_path, unified_ledger_path)
    sentinel_stat = collect_sentinel_status(sentinel_log_path)
    live_waiting = collect_live_waiting_summary(
        apex_rules_path=DEFAULT_APEX_RULES_PATH,
        active_rules_path=active_rules_path,
        apex_shadow_path=apex_shadow_path,
        unified_ledger_path=unified_ledger_path,
    )

    payload = build_hourly_digest_payload(
        ledger=ledger_summary,
        backlog_count=backlog_count,
        services=services_health,
        active_rules=active_rules,
        shadow_eval=shadow_eval,
        sentinel=sentinel_stat,
        live_waiting=live_waiting,
        queue_summary=queue_summary,
        auto_summary=auto_summary,
    )

    if dry_run:
        http_status = 204
    else:
        http_status = send_hourly_digest(payload, webhook_url=webhook_url)

    apex = shadow_eval.get("apex_micro_latest") or {}
    uni = shadow_eval.get("unified_dryrun_1h") or {}
    append_digest_history(
        {
            "ts_jst": datetime.now(JST).isoformat(),
            "http_status": http_status,
            "dry_run": bool(dry_run),
            "pegtrail": {
                "n": apex.get("n"),
                "pf": apex.get("pf"),
                "net_bp": apex.get("net_bp"),
                "status": apex.get("status") or apex.get("verdict"),
                "window_start_jst": apex.get("window_start_jst"),
                "window_end_jst": apex.get("window_end_jst"),
            },
            "unified_1h": uni,
        }
    )

    digest_signature = (
        f"{http_status}_{ledger_summary['total_records']}_"
        f"{active_rules.get('active_count')}_{sentinel_stat.get('status')}"
    )
    stdout_sha256 = hashlib.sha256(digest_signature.encode("utf-8")).hexdigest()[:8]

    return http_status, payload, stdout_sha256


def main() -> None:
    parser = argparse.ArgumentParser(description="CURSOR x AGY Hourly R&D and Operations Digest")
    parser.add_argument("--dry-run", action="store_true", help="Collect and print without HTTP POST")
    parser.add_argument("--webhook-url", type=str, default=None, help="Override target webhook URL")
    args = parser.parse_args()

    assert (
        WIRE == "NO"
        and ENFORCE == 0
        and LIVE == "OFF"
        and AUTO_APPLY_LIVE is False
    ), "GOVERNANCE_VIOLATION"

    print(f"[GOVERNANCE] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}")

    dry = bool(args.dry_run) or (os.environ.get("DISABLE_DISCORD_NOTIFY") == "1")
    status, payload, sha256_hash = run_digest_cycle(
        webhook_url=args.webhook_url,
        dry_run=dry,
    )

    embed = payload["embeds"][0]
    fields = {f["name"]: f["value"] for f in embed["fields"]}

    def _f(name: str) -> str:
        return str(fields.get(name) or "").replace("\n", " | ")

    def _f_prefix(prefix: str) -> str:
        for k, v in fields.items():
            if str(k).startswith(prefix):
                return str(v).replace("\n", " | ")
        return ""

    print(f"[DIGEST_STATUS] HTTP_Status={status} SHA256={sha256_hash} dry_run={dry}")
    webhook_target = resolve_webhook_url()
    wh_id = webhook_target.split("webhooks/")[1].split("/")[0] if "webhooks/" in webhook_target else "UNKNOWN"
    print(f"[DIGEST_WEBHOOK] id={wh_id}")
    print(f"[DIGEST_TITLE] {embed.get('title')}")
    print(f"[DIGEST_PAYLOAD]\n{json.dumps(payload, ensure_ascii=False, indent=2)}")
    print(f"[DIGEST_SHADOW_1H] {_f_prefix('① 直近1時間')}")
    print(f"[DIGEST_OOS_REF] suppressed(offline_oos_hidden)")
    print(f"[DIGEST_SHADOW_EVAL] {_f_prefix('② PegTrail / UNIFIED')}")
    print(f"[DIGEST_LEDGER] {_f('③ CURSOR 研究・実験台帳サマリー')}")
    print(f"[DIGEST_ACTIVE_RULES] {_f('④ 昇格中 SHADOW ルール構成')}")
    print(f"[DIGEST_SERVICES] {_f('⑤ AGY システム死活')}")
    print(f"[DIGEST_SENTINEL] {_f('⑥ Sentinel')}")


if __name__ == "__main__":
    main()
