#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Head of Agent (統括エージェント) — Current SoT Daily / Weekly Reporter
======================================================================
Aggregates live system facts only (no hardcoded KPIs, no frozen legacy snapshots).

Sources (read-only):
  1. GO_WOBIMM_LIVE.flag + trades_telemetry.jsonl + latest_ev_research_report.json
  2. unified_ledger.jsonl (liveparity_v1 only; never *.bak)
  3. data/mm_research/liveparity_tape/
  4. data/audit/experiment_ledger.jsonl
  5. systemd services + data/audit/sentinel_audit_log.jsonl

Governance (report-layer; no LIVE / wire apply):
  WIRE = "NO"
  ENFORCE = 0
  LIVE = "OFF"
  AUTO_APPLY = False
  AUTO_APPLY_LIVE = False
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

BASE_DIR = Path("/home/azureuser/antigravity")
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from antigravity.quant_pipeline.quant_discord_notifier import QuantDiscordNotifier

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

JST = timezone(timedelta(hours=9))
OUT_DIR = BASE_DIR / "data" / "mm_research" / "head_of_agent"

GO_FLAG_PATH = BASE_DIR / "data" / "GO_WOBIMM_LIVE.flag"
TELEM_PATH = Path(
    "/home/azureuser/gapcore-platform/logs/wobimm4x2-prot/trades_telemetry.jsonl"
)
LIVE_EV_REPORT_PATH = (
    BASE_DIR / "data" / "mm_research" / "live_ev_agent" / "latest_ev_research_report.json"
)
UNIFIED_LEDGER_PATH = (
    BASE_DIR / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
)
TAPE_DIR = BASE_DIR / "data" / "mm_research" / "liveparity_tape"
EXPERIMENT_LEDGER_PATH = BASE_DIR / "data" / "audit" / "experiment_ledger.jsonl"
SENTINEL_LOG_PATH = BASE_DIR / "data" / "audit" / "sentinel_audit_log.jsonl"

MONITORED_SERVICES = (
    "agy-unified-dryrun",
    "agy-market-feeder",
    "agy-shadow-sync",
)


def _now_jst() -> datetime:
    return datetime.now(JST)


def _parse_dt(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), JST)
        except (OSError, ValueError, OverflowError):
            return None
    text = str(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=JST)
    return dt.astimezone(JST)


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _iter_jsonl(path: Path) -> Iterable[Dict[str, Any]]:
    if not path.exists() or path.name.endswith(".bak"):
        return
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict):
                yield row


def _count_nonempty_lines(path: Path) -> int:
    if not path.exists():
        return 0
    n = 0
    with path.open("rb") as f:
        for line in f:
            if line.strip():
                n += 1
    return n


def _systemctl_is_active(unit: str) -> str:
    try:
        proc = subprocess.run(
            ["systemctl", "is-active", f"{unit}.service"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        status = (proc.stdout or "").strip() or (proc.stderr or "").strip() or "unknown"
        return status
    except Exception as exc:  # noqa: BLE001
        return f"error:{exc}"


def read_go_live_status(flag_path: Path = GO_FLAG_PATH) -> Dict[str, Any]:
    if not flag_path.exists():
        return {"exists": False, "status": "MISSING", "raw_preview": ""}
    raw = flag_path.read_text(encoding="utf-8", errors="replace")
    if "status=ACTIVE" in raw:
        status = "ACTIVE"
    elif "status=STOPPED" in raw:
        status = "STOPPED"
    else:
        status = "UNKNOWN"
    return {
        "exists": True,
        "status": status,
        "raw_preview": " | ".join(raw.strip().splitlines()[:6]),
    }


def gather_live_safety(
    go_flag_path: Path = GO_FLAG_PATH,
    telem_path: Path = TELEM_PATH,
    live_ev_path: Path = LIVE_EV_REPORT_PATH,
) -> Dict[str, Any]:
    go = read_go_live_status(go_flag_path)
    telem_n = _count_nonempty_lines(telem_path)
    telem_mtime = None
    if telem_path.exists():
        telem_mtime = datetime.fromtimestamp(telem_path.stat().st_mtime, JST).isoformat()
    ev = _read_json(live_ev_path) or {}
    return {
        "go_flag_status": go["status"],
        "go_flag_exists": go["exists"],
        "go_flag_preview": go.get("raw_preview", ""),
        "trades_telemetry_n": int(telem_n),
        "trades_telemetry_path": str(telem_path),
        "trades_telemetry_mtime_jst": telem_mtime,
        "live_ev": {
            "exists": bool(ev),
            "ts_jst": ev.get("ts_jst"),
            "verdict": ev.get("verdict"),
            "reason": ev.get("reason"),
            "total_live_trades": ev.get("total_live_trades"),
            "pass_candidates_count": ev.get("pass_candidates_count"),
            "total_combinations_evaluated": ev.get("total_combinations_evaluated"),
            "skipped_search": ev.get("skipped_search"),
            "best_candidate": ev.get("best_candidate"),
        },
    }


def _is_prot_strategy(name: str) -> bool:
    s = str(name or "")
    return ("_PROT" in s) or s.endswith("PROT") or ("PROT_" in s)


def gather_unified_liveparity(
    ledger_path: Path = UNIFIED_LEDGER_PATH,
    now: Optional[datetime] = None,
    window_hours: int = 24,
) -> Dict[str, Any]:
    """Aggregate unified_ledger.jsonl liveparity_v1 rows in the lookback window.

    Honesty rules:
      - CH_* clone rows excluded from representative scoring / totals
      - Rank by median_bp then leave_top3_net_bp (not raw sum)
      - PROT vs Normal = complete pair delta only (via prot_normal_paired)
      - Never reads *.bak sidecars — only the explicit ledger_path
    """
    from scripts.research.prot_normal_paired import (
        compute_paired_prot_normal,
        fill_identity_key,
        is_challenger_clone_name,
        scorecard_from_rets,
    )

    now = now or _now_jst()
    cutoff = now - timedelta(hours=window_hours)
    if ledger_path.name.endswith(".bak"):
        return {
            "error": "REFUSED_BAK_PATH",
            "path": str(ledger_path),
            "n": 0,
            "sum_ret_bp": 0.0,
            "win_rate_pct": 0.0,
        }

    try:
        from antigravity.quant_pipeline.run_unified_dryrun_platform import (
            SIM_MODEL_VERSION as _REQ_VER,
        )

        required_version = str(_REQ_VER)
    except Exception:
        required_version = "live282_v2_strict"

    rows_raw: List[Dict[str, Any]] = []
    skipped_non_liveparity = 0
    skipped_stale_version = 0
    for row in _iter_jsonl(ledger_path):
        if row.get("sim_model") != "liveparity_v1":
            skipped_non_liveparity += 1
            continue
        if row.get("sim_model_version") != required_version:
            skipped_stale_version += 1
            continue
        ts = _parse_dt(row.get("time") or row.get("exit_time") or row.get("entry_time"))
        if ts is None or ts < cutoff:
            continue
        rows_raw.append(row)

    rows = [
        r
        for r in rows_raw
        if not is_challenger_clone_name(str(r.get("strategy") or ""))
    ]
    n_ch_excluded = len(rows_raw) - len(rows)

    by_strat: Dict[str, List[float]] = defaultdict(list)
    for r in rows:
        by_strat[str(r.get("strategy") or "UNKNOWN")].append(_safe_float(r.get("ret_bp")))

    unique_keys = {fill_identity_key(r) for r in rows}
    unique_sum = 0.0
    seen_keys: set = set()
    for r in rows:
        key = fill_identity_key(r)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        unique_sum += _safe_float(r.get("ret_bp"))

    ranked: List[Dict[str, Any]] = []
    for strat, vals in by_strat.items():
        card = scorecard_from_rets(strat, vals)
        card["is_prot"] = _is_prot_strategy(strat)
        card["mean_ret_bp"] = round(sum(vals) / len(vals), 4) if vals else 0.0
        card["win_rate_pct"] = card["win_rate"]
        ranked.append(card)

    ranked_sorted = sorted(
        ranked,
        key=lambda x: (x["median_bp"], x["leave_top3_net_bp"], x["sum_ret_bp"]),
        reverse=True,
    )

    pnls = [_safe_float(r.get("ret_bp")) for r in rows]
    n = len(pnls)
    wins = sum(1 for p in pnls if p > 0)
    sum_bp = round(sum(pnls), 4)
    wr = round(wins / n * 100.0, 2) if n else 0.0
    rep_card = scorecard_from_rets("_REPRESENTATIVE_POOL_", pnls)

    paired = compute_paired_prot_normal(ranked, active_n=len(ranked), pruned_n=0)

    return {
        "path": str(ledger_path),
        "window_hours": window_hours,
        "cutoff_jst": cutoff.isoformat(),
        "asof_jst": now.isoformat(),
        "sim_model_filter": "liveparity_v1",
        "sim_model_version_filter": required_version,
        "skipped_non_liveparity": skipped_non_liveparity,
        "skipped_stale_version": skipped_stale_version,
        "scoring_mode": "representative_excl_CH",
        "n_raw_incl_ch": len(rows_raw),
        "n_ch_excluded": n_ch_excluded,
        "n": n,
        "sum_ret_bp": sum_bp,
        "mean_ret_bp": round(sum_bp / n, 4) if n else 0.0,
        "median_bp": rep_card["median_bp"],
        "leave_top3_net_bp": rep_card["leave_top3_net_bp"],
        "pf": rep_card["pf"],
        "max_dd_bp": rep_card["max_dd_bp"],
        "n_unique_fills": len(unique_keys),
        "unique_fill_sum_bp": round(unique_sum, 4),
        "wins": wins,
        "losses": n - wins,
        "win_rate_pct": wr,
        "prot": {
            "n": paired["prot_trades"],
            "sum_ret_bp": paired["prot_pnl_bp"],
            "paired_n": paired["paired_n"],
        },
        "normal": {
            "n": paired["norm_trades"],
            "sum_ret_bp": paired["norm_pnl_bp"],
            "paired_n": paired["paired_n"],
        },
        # Deprecated unpaired delta — keep key for compat but always paired-only.
        "prot_minus_normal_sum_bp": paired["defence_delta_bp"],
        "paired_prot_normal": paired,
        "top_strategies": ranked_sorted[:5],
        "bottom_strategies": list(reversed(ranked_sorted[-5:])) if ranked_sorted else [],
        "strategy_count": len(ranked),
    }


def gather_tape_stats(
    tape_dir: Path = TAPE_DIR,
    now: Optional[datetime] = None,
    window_hours: int = 24,
) -> Dict[str, Any]:
    now = now or _now_jst()
    cutoff = now - timedelta(hours=window_hours)
    if not tape_dir.exists():
        return {
            "exists": False,
            "total_files": 0,
            "total_lines": 0,
            "total_bytes": 0,
            "lines_last_24h": 0,
            "bytes_last_24h": 0,
        }

    total_files = 0
    total_lines = 0
    total_bytes = 0
    lines_24h = 0
    bytes_24h = 0

    for f in sorted(tape_dir.rglob("*.jsonl")):
        if f.name.endswith(".bak"):
            continue
        total_files += 1
        st = f.stat()
        size = int(st.st_size)
        total_bytes += size
        n_lines = _count_nonempty_lines(f)
        total_lines += n_lines

        # Prefer hive partition date=/hour=; fall back to mtime.
        in_window = False
        try:
            parts = {p.split("=", 1)[0]: p.split("=", 1)[1] for p in f.parts if "=" in p}
            if "date" in parts:
                hour = int(parts.get("hour", "0"))
                day = datetime.strptime(parts["date"], "%Y-%m-%d").replace(
                    hour=hour, tzinfo=JST
                )
                # file covers [hour, hour+1); treat as in-window if overlap with cutoff..now
                if day + timedelta(hours=1) > cutoff and day <= now:
                    in_window = True
        except (ValueError, TypeError):
            in_window = False
        if not in_window:
            in_window = datetime.fromtimestamp(st.st_mtime, JST) >= cutoff
        if in_window:
            lines_24h += n_lines
            bytes_24h += size

    state = _read_json(tape_dir / "tape_writer_state.json") or {}
    return {
        "exists": True,
        "path": str(tape_dir),
        "total_files": total_files,
        "total_lines": total_lines,
        "total_bytes": total_bytes,
        "lines_last_24h": lines_24h,
        "bytes_last_24h": bytes_24h,
        "tape_writer_state": {
            "keys": sorted(state.keys())[:12],
            "preview": {k: state.get(k) for k in list(state.keys())[:8]},
        },
    }


def _normalize_verdict(raw: Any) -> str:
    v = str(raw or "UNKNOWN").upper()
    if v in {"NEED_DATA", "NEED_MORE_DATA"}:
        return "NEED_DATA"
    return v


def gather_experiment_ledger(
    ledger_path: Path = EXPERIMENT_LEDGER_PATH,
    now: Optional[datetime] = None,
    window_hours: int = 24,
) -> Dict[str, Any]:
    now = now or _now_jst()
    cutoff = now - timedelta(hours=window_hours)
    counts: Counter[str] = Counter()
    recent: List[Dict[str, Any]] = []
    total_scanned = 0

    for row in _iter_jsonl(ledger_path):
        total_scanned += 1
        ts = _parse_dt(row.get("ts_jst") or row.get("timestamp"))
        if ts is None or ts < cutoff:
            continue
        verdict = _normalize_verdict(row.get("verdict"))
        counts[verdict] += 1
        recent.append(
            {
                "ts_jst": row.get("ts_jst"),
                "agent_name": row.get("agent_name"),
                "hypothesis_id": row.get("hypothesis_id") or row.get("experiment_id"),
                "verdict": verdict,
                "gate_verdict": row.get("gate_verdict"),
                "oos_n": row.get("oos_n") or row.get("oos_sample_size_n"),
                "oos_net_bp": row.get("oos_net_bp"),
            }
        )

    recent_sorted = sorted(
        recent,
        key=lambda r: str(r.get("ts_jst") or ""),
        reverse=True,
    )
    return {
        "path": str(ledger_path),
        "window_hours": window_hours,
        "total_ledger_rows_scanned": total_scanned,
        "n_last_24h": len(recent),
        "pass_n": int(counts.get("PASS", 0)),
        "fail_n": int(counts.get("FAIL", 0)),
        "need_data_n": int(counts.get("NEED_DATA", 0)),
        "other_counts": {
            k: int(v)
            for k, v in counts.items()
            if k not in {"PASS", "FAIL", "NEED_DATA"}
        },
        "recent_events": recent_sorted[:8],
    }


def gather_system_health(
    services: Tuple[str, ...] = MONITORED_SERVICES,
    sentinel_log_path: Path = SENTINEL_LOG_PATH,
) -> Dict[str, Any]:
    svc = {name: _systemctl_is_active(name) for name in services}
    last = None
    for row in _iter_jsonl(sentinel_log_path):
        last = row
    sentinel: Dict[str, Any]
    if last is None:
        sentinel = {"exists": False, "status": "MISSING_LOG"}
    else:
        sentinel = {
            "exists": True,
            "ts_jst": last.get("ts_jst"),
            "status": last.get("status"),
            "alert_count": last.get("alert_count"),
            "new_alert_count": last.get("new_alert_count"),
            "known_rejected_hits": last.get("known_rejected_hits"),
            "governance_intact": (last.get("system") or {}).get("governance_intact"),
            "fim_unauthorized": len(
                (last.get("fim") or {}).get("unauthorized_changes") or []
            ),
        }
    return {"services": svc, "sentinel": sentinel}


def gather_all_metrics(
    now: Optional[datetime] = None,
    *,
    go_flag_path: Path = GO_FLAG_PATH,
    telem_path: Path = TELEM_PATH,
    live_ev_path: Path = LIVE_EV_REPORT_PATH,
    unified_ledger_path: Path = UNIFIED_LEDGER_PATH,
    tape_dir: Path = TAPE_DIR,
    experiment_ledger_path: Path = EXPERIMENT_LEDGER_PATH,
    sentinel_log_path: Path = SENTINEL_LOG_PATH,
) -> Dict[str, Any]:
    now = now or _now_jst()
    return {
        "ts_jst": now.isoformat(),
        "governance": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY": AUTO_APPLY,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "live_safety": gather_live_safety(go_flag_path, telem_path, live_ev_path),
        "unified_24h": gather_unified_liveparity(unified_ledger_path, now=now, window_hours=24),
        "tape": gather_tape_stats(tape_dir, now=now, window_hours=24),
        "experiment_24h": gather_experiment_ledger(
            experiment_ledger_path, now=now, window_hours=24
        ),
        "system": gather_system_health(sentinel_log_path=sentinel_log_path),
    }


def _fmt_strat_lines(items: List[Dict[str, Any]], limit: int = 3) -> str:
    if not items:
        return "  (none)"
    lines = []
    for i, s in enumerate(items[:limit], 1):
        name = s.get("strategy") or s.get("name") or "?"
        med = _safe_float(s.get("median_bp"))
        l3 = _safe_float(s.get("leave_top3_net_bp"))
        pf = _safe_float(s.get("pf"))
        dd = _safe_float(s.get("max_dd_bp", s.get("max_drawdown_bp")))
        lines.append(
            f"  {i}. `{name}` N={s.get('n', 0)} med={med:+.2f} "
            f"L3={l3:+.2f} PF={pf:.2f} DD={dd:.1f} "
            f"sum={_safe_float(s.get('sum_ret_bp')):+.2f}"
        )
    return "\n".join(lines)


def _fmt_event_lines(events: List[Dict[str, Any]], limit: int = 5) -> str:
    if not events:
        return "  (none in window)"
    lines = []
    for e in events[:limit]:
        hyp = str(e.get("hypothesis_id") or "-")[:48]
        lines.append(
            f"  • {e.get('ts_jst', '?')}: `{e.get('verdict')}` "
            f"agent={e.get('agent_name') or '-'} hyp={hyp}"
        )
    return "\n".join(lines)


class HeadOfAgent:
    """Fact-only Head of Agent reporter (current SoT)."""

    def __init__(self, out_dir: Path = OUT_DIR) -> None:
        self.notifier = QuantDiscordNotifier()
        self.out_dir = Path(out_dir)
        self.out_dir.mkdir(parents=True, exist_ok=True)

    def collect(self, **kwargs: Any) -> Dict[str, Any]:
        return gather_all_metrics(**kwargs)

    def build_daily_embed(self, metrics: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        m = metrics or self.collect()
        live = m["live_safety"]
        ev = live["live_ev"]
        u = m["unified_24h"]
        tape = m["tape"]
        exp = m["experiment_24h"]
        sysinfo = m["system"]
        now_str = _parse_dt(m["ts_jst"])
        now_label = (
            now_str.strftime("%Y-%m-%d %H:%M JST") if now_str else str(m["ts_jst"])
        )

        best = ev.get("best_candidate") or {}
        best_line = "-"
        if isinstance(best, dict) and best:
            best_line = (
                f"{best.get('entry_filter')} x {best.get('exit_config')} "
                f"(oos_net={best.get('oos_net_bp')}bp oos_n={best.get('oos_n')})"
            )

        svc_lines = "\n".join(
            f"  • `{name}`: `{status}`"
            for name, status in (sysinfo.get("services") or {}).items()
        )
        sent = sysinfo.get("sentinel") or {}

        fields = [
            {
                "name": "1. LIVE / safety state",
                "value": (
                    f"• GO_WOBIMM_LIVE.flag: **`{live['go_flag_status']}`**\n"
                    f"• trades_telemetry.jsonl: **`N={live['trades_telemetry_n']}`** "
                    f"(mtime `{live.get('trades_telemetry_mtime_jst')}`)\n"
                    f"• Live EV Agent: verdict=`{ev.get('verdict')}` "
                    f"reason=`{ev.get('reason')}` "
                    f"trades={ev.get('total_live_trades')} "
                    f"pass_candidates={ev.get('pass_candidates_count')} "
                    f"combos={ev.get('total_combinations_evaluated')} "
                    f"skipped_search={ev.get('skipped_search')}\n"
                    f"• Live EV best: {best_line}"
                )[:1024],
                "inline": False,
            },
            {
                "name": "2. Unified DRYRUN liveparity_v1 (last 24h)",
                "value": (
                    f"• filter=`liveparity_v1` scoring=`representative_excl_CH` "
                    f"(raw={u.get('n_raw_incl_ch')} CH_excl={u.get('n_ch_excluded')})\n"
                    f"• N=`{u.get('n')}` med=`{u.get('median_bp'):+.2f}` "
                    f"L3=`{u.get('leave_top3_net_bp'):+.2f}` "
                    f"PF=`{u.get('pf')}` DD=`{u.get('max_dd_bp')}` "
                    f"sum=`{u.get('sum_ret_bp'):+.2f}` "
                    f"unique_fills=`{u.get('n_unique_fills')}` "
                    f"(uniq_sum=`{u.get('unique_fill_sum_bp'):+.2f}`)\n"
                    f"• Paired PROT↔Normal N=`{(u.get('paired_prot_normal') or {}).get('paired_n', 0)}` "
                    f"Δ=`{u.get('prot_minus_normal_sum_bp'):+.2f}bp` "
                    f"(complete pairs only)\n"
                    f"• top by median/L3:\n{_fmt_strat_lines(u.get('top_strategies') or [])}\n"
                    f"• bottom:\n{_fmt_strat_lines(u.get('bottom_strategies') or [])}"
                )[:1024],
                "inline": False,
            },
            {
                "name": "3. 200ms liveparity tape",
                "value": (
                    f"• dir=`{tape.get('path', str(TAPE_DIR))}`\n"
                    f"• files=`{tape.get('total_files')}` "
                    f"total_lines=`{tape.get('total_lines')}` "
                    f"total_bytes=`{tape.get('total_bytes')}`\n"
                    f"• last_24h_lines=`{tape.get('lines_last_24h')}` "
                    f"last_24h_bytes=`{tape.get('bytes_last_24h')}`"
                )[:1024],
                "inline": False,
            },
            {
                "name": "4. experiment_ledger.jsonl (last 24h)",
                "value": (
                    f"• PASS=`{exp.get('pass_n')}` FAIL=`{exp.get('fail_n')}` "
                    f"NEED_DATA=`{exp.get('need_data_n')}` "
                    f"other=`{exp.get('other_counts')}` "
                    f"(rows_in_window=`{exp.get('n_last_24h')}` / "
                    f"scanned=`{exp.get('total_ledger_rows_scanned')}`)\n"
                    f"• recent:\n{_fmt_event_lines(exp.get('recent_events') or [])}"
                )[:1024],
                "inline": False,
            },
            {
                "name": "5. System health",
                "value": (
                    f"{svc_lines}\n"
                    f"• critic_sentinel: status=`{sent.get('status')}` "
                    f"ts=`{sent.get('ts_jst')}` "
                    f"alerts=`{sent.get('alert_count')}` "
                    f"new=`{sent.get('new_alert_count')}` "
                    f"gov_intact=`{sent.get('governance_intact')}` "
                    f"fim_unauthorized=`{sent.get('fim_unauthorized')}`"
                )[:1024],
                "inline": False,
            },
        ]

        return {
            "title": "【Head of Agent · 統括エージェント 日次総括レポート】",
            "description": (
                f"Current SoT fact aggregate (liveparity_v1 / LIVE flag / tape / ledger).\n"
                f"asof: `{now_label}` | WIRE=`{WIRE}` LIVE=`{LIVE}` ENFORCE=`{ENFORCE}`"
            ),
            "color": 0x00D166,
            "fields": fields,
            "footer": {
                "text": "Antigravity Head of Agent · fact-only daily brief (no hardcoded KPIs)"
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    def build_weekly_embed(self, metrics: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        now = _now_jst()
        m24 = metrics or self.collect(now=now)
        u7 = gather_unified_liveparity(UNIFIED_LEDGER_PATH, now=now, window_hours=24 * 7)
        exp7 = gather_experiment_ledger(EXPERIMENT_LEDGER_PATH, now=now, window_hours=24 * 7)
        live = m24["live_safety"]
        now_label = now.strftime("%Y-%m-%d %H:%M JST")
        fields = [
            {
                "name": "LIVE / safety (asof)",
                "value": (
                    f"• GO flag=`{live['go_flag_status']}` | "
                    f"telemetry N=`{live['trades_telemetry_n']}` | "
                    f"LiveEV=`{live['live_ev'].get('verdict')}`"
                ),
                "inline": False,
            },
            {
                "name": "Unified liveparity_v1 (last 7d)",
                "value": (
                    f"• N=`{u7.get('n')}` med=`{u7.get('median_bp'):+.2f}` "
                    f"L3=`{u7.get('leave_top3_net_bp'):+.2f}` "
                    f"PF=`{u7.get('pf')}` DD=`{u7.get('max_dd_bp')}` "
                    f"sum=`{u7.get('sum_ret_bp'):+.2f}` "
                    f"unique=`{u7.get('n_unique_fills')}`\n"
                    f"• Paired Δ=`{u7.get('prot_minus_normal_sum_bp'):+.2f}bp` "
                    f"(pairs={(u7.get('paired_prot_normal') or {}).get('paired_n', 0)})\n"
                    f"• top by median/L3:\n{_fmt_strat_lines(u7.get('top_strategies') or [])}\n"
                    f"• bottom:\n{_fmt_strat_lines(u7.get('bottom_strategies') or [])}"
                )[:1024],
                "inline": False,
            },
            {
                "name": "experiment_ledger (last 7d)",
                "value": (
                    f"• PASS=`{exp7.get('pass_n')}` FAIL=`{exp7.get('fail_n')}` "
                    f"NEED_DATA=`{exp7.get('need_data_n')}` "
                    f"n=`{exp7.get('n_last_24h')}`\n"
                    f"• recent:\n{_fmt_event_lines(exp7.get('recent_events') or [])}"
                )[:1024],
                "inline": False,
            },
        ]
        return {
            "title": "【Head of Agent · 統括エージェント 週次戦略総括レポート】",
            "description": (
                f"7d fact aggregate from current SoT.\n"
                f"asof: `{now_label}` | WIRE=`{WIRE}` LIVE=`{LIVE}`"
            ),
            "color": 0x3498DB,
            "fields": fields,
            "footer": {
                "text": "Antigravity Head of Agent · fact-only weekly brief"
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    def build_improvements_embed(
        self, period: str = "daily", metrics: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        m = metrics or self.collect()
        live = m["live_safety"]
        u = m["unified_24h"]
        exp = m["experiment_24h"]
        sent = (m.get("system") or {}).get("sentinel") or {}
        now_str = _parse_dt(m["ts_jst"])
        now_label = (
            now_str.strftime("%Y-%m-%d %H:%M JST") if now_str else str(m["ts_jst"])
        )

        open_items: List[str] = []
        if live["go_flag_status"] != "ACTIVE":
            open_items.append(
                f"LIVE flag is `{live['go_flag_status']}` "
                f"(telemetry N={live['trades_telemetry_n']})"
            )
        ev_v = (live.get("live_ev") or {}).get("verdict")
        if ev_v and ev_v != "PASS_EV_CANDIDATE":
            open_items.append(f"Live EV verdict=`{ev_v}` (no PASS_EV_CANDIDATE)")
        if (u.get("sum_ret_bp") or 0) < 0:
            open_items.append(
                f"Unified 24h sum_ret=`{u.get('sum_ret_bp'):+.2f}bp` (n={u.get('n')})"
            )
        if (exp.get("fail_n") or 0) > (exp.get("pass_n") or 0):
            open_items.append(
                f"experiment_ledger 24h FAIL={exp.get('fail_n')} > PASS={exp.get('pass_n')}"
            )
        if "ALL_CLEAR" not in str(sent.get("status") or ""):
            open_items.append(f"critic_sentinel status=`{sent.get('status')}`")
        if not open_items:
            open_items.append("No open negative gates in current SoT snapshot.")

        fields = [
            {
                "name": "Observed gaps (fact-only)",
                "value": "\n".join(f"• {x}" for x in open_items)[:1024],
                "inline": False,
            },
            {
                "name": "Measured anchors",
                "value": (
                    f"• GO=`{live['go_flag_status']}` telem_N=`{live['trades_telemetry_n']}`\n"
                    f"• Unified24h N=`{u.get('n')}` med=`{u.get('median_bp'):+.2f}` "
                    f"L3=`{u.get('leave_top3_net_bp'):+.2f}` "
                    f"PairedΔ=`{u.get('prot_minus_normal_sum_bp'):+.2f}bp`\n"
                    f"• Ledger24h PASS/FAIL/NEED_DATA="
                    f"`{exp.get('pass_n')}`/`{exp.get('fail_n')}`/`{exp.get('need_data_n')}`\n"
                    f"• Sentinel=`{sent.get('status')}`"
                )[:1024],
                "inline": False,
            },
        ]
        return {
            "title": "【Head of Agent · Research Governance：観測ギャップ】",
            "description": (
                f"period=`{period}` asof=`{now_label}` | "
                f"derived only from current metrics (no promote/kill templates)"
            ),
            "color": 0x9B59B6,
            "fields": fields,
            "footer": {
                "text": "Antigravity Head of Agent · fact-only gap list"
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    def _save_local(self, filename: str, data: Dict[str, Any]) -> None:
        filepath = self.out_dir / filename
        try:
            filepath.write_text(
                json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        except OSError as e:
            print(f"Warning: Failed to save {filename}: {e}")

    def send_daily_summary(
        self, dry_run: bool = False, metrics: Optional[Dict[str, Any]] = None
    ) -> bool:
        metrics = metrics or self.collect()
        embed = self.build_daily_embed(metrics)
        payload = {"embeds": [embed]}
        self._save_local("latest_daily_metrics.json", metrics)
        self._save_local("latest_daily_report.json", embed)
        if dry_run or os.environ.get("DISABLE_DISCORD_NOTIFY") == "1":
            print(
                "[DRY-RUN] Daily Summary:",
                json.dumps(embed, ensure_ascii=False, indent=2),
            )
            return True
        ok = self.notifier.post_head_daily(payload)
        print(f"[Head of Agent] daily summary send: {'ok' if ok else 'failed'}")
        return ok

    def send_weekly_summary(
        self, dry_run: bool = False, metrics: Optional[Dict[str, Any]] = None
    ) -> bool:
        metrics = metrics or self.collect()
        embed = self.build_weekly_embed(metrics)
        payload = {"embeds": [embed]}
        self._save_local("latest_weekly_report.json", embed)
        if dry_run or os.environ.get("DISABLE_DISCORD_NOTIFY") == "1":
            print(
                "[DRY-RUN] Weekly Summary:",
                json.dumps(embed, ensure_ascii=False, indent=2),
            )
            return True
        ok = self.notifier.post_head_weekly(payload)
        print(f"[Head of Agent] weekly summary send: {'ok' if ok else 'failed'}")
        return ok

    def send_strategic_improvements(
        self,
        period: str = "daily",
        dry_run: bool = False,
        metrics: Optional[Dict[str, Any]] = None,
    ) -> bool:
        metrics = metrics or self.collect()
        embed = self.build_improvements_embed(period=period, metrics=metrics)
        payload = {"embeds": [embed]}
        self._save_local("latest_improvements.json", embed)
        if dry_run or os.environ.get("DISABLE_DISCORD_NOTIFY") == "1":
            print(
                "[DRY-RUN] Strategic Improvements:",
                json.dumps(embed, ensure_ascii=False, indent=2),
            )
            return True
        ok = self.notifier.post_head_improvements(payload)
        print(f"[Head of Agent] improvements send: {'ok' if ok else 'failed'}")
        return ok


def main() -> None:
    parser = argparse.ArgumentParser(description="Head of Agent Scheduled Reporting")
    parser.add_argument("--daily", action="store_true", help="Send Daily Summary")
    parser.add_argument("--weekly", action="store_true", help="Send Weekly Summary")
    parser.add_argument(
        "--improvements", action="store_true", help="Send Strategic Improvements"
    )
    parser.add_argument("--all", action="store_true", help="Send all 3 reports")
    parser.add_argument(
        "--auto",
        action="store_true",
        help="Automatically determine reports by current day (18:00 job)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print payload without sending to Discord",
    )
    args = parser.parse_args()

    agent = HeadOfAgent()

    if args.auto:
        now = _now_jst()
        is_sunday = now.weekday() == 6
        print(
            f"[Head of Agent] Auto mode: "
            f"{'Sunday' if is_sunday else 'Weekday'} ({now.strftime('%Y-%m-%d %H:%M')})"
        )
        agent.send_daily_summary(dry_run=args.dry_run)
        agent.send_strategic_improvements(
            period="weekly" if is_sunday else "daily", dry_run=args.dry_run
        )
        if is_sunday:
            agent.send_weekly_summary(dry_run=args.dry_run)
        return

    if args.all:
        agent.send_daily_summary(dry_run=args.dry_run)
        agent.send_weekly_summary(dry_run=args.dry_run)
        agent.send_strategic_improvements(period="weekly", dry_run=args.dry_run)
        return

    executed = False
    if args.daily:
        agent.send_daily_summary(dry_run=args.dry_run)
        executed = True
    if args.weekly:
        agent.send_weekly_summary(dry_run=args.dry_run)
        executed = True
    if args.improvements:
        agent.send_strategic_improvements(
            period="weekly" if args.weekly else "daily", dry_run=args.dry_run
        )
        executed = True

    if not executed:
        parser.print_help()


if __name__ == "__main__":
    main()
