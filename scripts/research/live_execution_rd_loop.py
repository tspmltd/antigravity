#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Bounded Live Auto-R&D — measure / evaluate / whitelist tune / rollback.

Lane-separated from DRYRUN feature/ML. Never writes experiment_ledger.jsonl.
Never changes SIZE_BTC / MARKET / kill hard-locks.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
from collections import Counter
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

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

AG = Path(__file__).resolve().parents[2]
# Ensure `import antigravity.*` works when launched as scripts/research/*.py
# (sys.path[0] is scripts/research, which is NOT the package root).
if str(AG) not in sys.path:
    sys.path.insert(0, str(AG))


def _simple_load_dotenv(path: Path) -> None:
    """Stdlib KEY=VALUE .env loader (no python-dotenv). Does not override env."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key = key.strip()
        if not key or key in os.environ:
            continue
        val = val.strip()
        if (val.startswith('"') and val.endswith('"')) or (
            val.startswith("'") and val.endswith("'")
        ):
            val = val[1:-1]
        os.environ[key] = val


def _ensure_rd_env() -> None:
    """Optional dotenv; fall back to stdlib .env parse for system python3."""
    env_path = AG / ".env"
    try:
        from dotenv import load_dotenv  # type: ignore

        load_dotenv(env_path, override=False)
        load_dotenv(override=False)
    except ImportError:
        if env_path.is_file():
            _simple_load_dotenv(env_path)


def _post_discord_urllib(payload: Dict[str, Any], *, webhook_url: str, timeout: float = 10.0) -> int:
    """Stdlib-only Discord POST (works without dotenv / live_discord import)."""
    import urllib.request

    flag = os.environ.get("DISABLE_DISCORD_NOTIFY", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return 204
    url = (webhook_url or "").strip()
    if not url.startswith("http"):
        raise RuntimeError("LIVE Discord webhook URL missing")
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return int(resp.status)


def _load_post_live_discord():
    """Load live_discord without importing antigravity package __init__.

    antigravity/__init__.py pulls risk_guard.notifier which historically required
    python-dotenv. Isolate the module file so system python3 (no dotenv) works.
    """
    import importlib.util

    _ensure_rd_env()
    path = AG / "antigravity" / "quant_pipeline" / "live_discord.py"
    spec = importlib.util.spec_from_file_location("_agy_live_discord_isolated", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"live_discord spec failed path={path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.post_live_discord


GAPCORE = Path(os.environ.get("GAPCORE_ROOT", "/home/azureuser/gapcore-platform"))
JST = timezone(timedelta(hours=9))
STRATEGY = "WOBIMM4x2_PROT"
LIVE_DISCORD_WEBHOOK_DEFAULT = (
    "https://discord.com/api/webhooks/1571953699109212260/"
    "e0G63Tce1ttRvdTVYpf6OvxQqWyulx6x9oTFPpXqmgjrXubCdI_OnsU46oicK59B11FR"
)
# Go-native telemetry is the primary LIVE trade feed (paired_ledger is legacy fallback).
GO_TELEMETRY = GAPCORE / "logs" / "wobimm4x2-prot" / "trades_telemetry.jsonl"
GO_LIVE_LOG = GAPCORE / "logs" / "wobimm4x2-prot" / "live.log"
LEGACY_PAIRED_LEDGER = (
    AG / "data" / "mm_research" / "wobimm4x2_prot_live" / "paired_ledger.jsonl"
)
LIVE_LEDGER = GO_TELEMETRY  # default watch target for monitors / evaluate
LIVE_STATE = AG / "data" / "wobimm4x2_prot_live_state.json"
DRY_LEDGER = AG / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
EXEC_LEDGER = AG / "data" / "audit" / "live_execution_ledger.jsonl"
EXPERIMENT_LEDGER = AG / "data" / "audit" / "experiment_ledger.jsonl"
PARAMS_PATH = AG / "data" / "live_exec_params.json"
# Prefer project venv for daemon/subprocess launches (has deps). Discord notify
# itself must also work under system /usr/bin/python3 without python-dotenv.
PY = AG / "venv" / "bin" / "python3"
if not PY.is_file():
    PY = Path(sys.executable)
GO_FLAG = AG / "data" / "GO_WOBIMM_LIVE.flag"
STOP_FLAG = AG / "data" / "WOBIMM_LIVE_STOP.flag"
LIVE_PID = AG / "data" / "wobimm4x2_prot_live.pid"
START_SCRIPT = AG / "scripts" / "start-wobimm4x2-prot-live.sh"
MONITOR_SCRIPT = AG / "scripts" / "live" / "monitor_wobimm_exec_rd.sh"
DAEMON_STATE_PATH = AG / "data" / "audit" / "live_exec_rd_daemon_state.json"
DAEMON_LOG = AG / "logs" / "wobimm4x2_prot_exec_rd_daemon.log"
MAX_CONSEC_AUTON_RESTARTS = 3
MAX_CONSEC_WORSEN = 3
CYCLE2_ID = "EXEC_CYCLE_002_INV_LOCK_AND_MIN_HOLD2"
# Review cadence: research → repair → apply → verify → learn
DEFAULT_REVIEW_TRADES = 15
DEFAULT_REVIEW_MINUTES = 180  # 3h
DEFAULT_MIN_N = 15

# Entry features compared win vs loss (Go trades_telemetry.jsonl).
FEATURE_COMPARE_KEYS = (
    "wobi",
    "ofi",
    "spread_bp",
    "mid_mom_1s_bp",
    "mid_mom_4s_bp",
    "tb_200ms",
    "ta_200ms",
    "touch_l1_size",
    "touch_opp_size",
    "cancel_velocity_10s",
    "book_age_ms",
    "mfe_bp",
    "mae_bp",
    "hold_sec",
    "trigger_to_fill_slip_bp",
)

DEFAULT_START = "2026-11-16T16:30:00+09:00"
DEFAULT_END = "2026-11-16T18:15:00+09:00"

WHITELIST_BOUNDS = {
    "min_hold_sec": (0.0, 15.0),
    "use_fixed_tp_resting": (False, True),
    "emergency_cross_ticks": (1, 5),
    "entry_reprice_cooldown_sec": (2.0, 10.0),
    "cancel_velocity_10s_max": (0.0, 5.0),
    # Strategy Factory HIGH_CANCEL_VELOCITY (1s) — Go PULL_CANCEL_VEL_1S.
    "cancel_velocity_1s_max": (0.0, 10.0),
    "touch_opp_min": (-1.0, 0.05),
    "entry_spread_max_bp": (0.5, 5.0),
    "adverse_mom_1s_max_bp": (-1.0, 5.0),  # MOM_ALIGNED (1s)
    "adverse_mom_max_bp": (-1.0, 5.0),  # 4s only
    "chase_mom_1s_max_bp": (-1.0, 5.0),
    "adverse_tape_max": (-1.0, 0.05),
    "entry_max_touch_qty": (0.0, 0.1),
    "entry_confirm_taker_qty": (0.0, 0.05),
    # Asym exit (損小利大): 0 disables; early_cut_bp < 0 enables hard early cut.
    "early_cut_bp": (-3.5, 0.0),
    "trail_arm_mfe_bp": (0.0, 5.0),
    "trail_giveback_bp": (0.0, 3.0),
    "trail_floor_bp": (-1.0, 3.0),
    "favorable_only_min_hold": (False, True),
    # InventoryHazard IH15 — Go IH_HAZARD_EXIT.
    "ih_min_hold_sec": (0.0, 90.0),
    "ih_min_dd_bp": (0.0, 10.0),
    "ih_max_mfe_rec": (0.0, 5.0),
}

_ASYM_EXIT_DEFAULTS = {
    "early_cut_bp": -2.5,  # COMBO_EC25
    "trail_arm_mfe_bp": 1.5,
    "trail_giveback_bp": 0.5,
    "trail_floor_bp": 0.3,
    "favorable_only_min_hold": True,
}

_HC1S_IH_DEFAULTS = {
    "cancel_velocity_1s_max": 1.39576,
    "ih_min_hold_sec": 10.0,  # COMBO_EC25_IH10_TR15
    "ih_min_dd_bp": 1.5,
    "ih_max_mfe_rec": 0.5,  # raw mfe ceiling (research)
}

CYCLE1_PARAMS = {
    "min_hold_sec": 0.0,
    "use_fixed_tp_resting": False,
    "emergency_cross_ticks": 3,
    "entry_reprice_cooldown_sec": 6.0,
    "cancel_velocity_10s_max": 1.60,
    "touch_opp_min": 0.004,
    "entry_spread_max_bp": 2.5,
    "adverse_mom_1s_max_bp": 0.2,
    "adverse_mom_max_bp": 0.5,
    "chase_mom_1s_max_bp": 0.457,
    "adverse_tape_max": 0.008,
    "entry_max_touch_qty": 0.0,
    "entry_confirm_taker_qty": 0.0,
    **_ASYM_EXIT_DEFAULTS,
    **_HC1S_IH_DEFAULTS,
}

CYCLE2_PARAMS = {
    "min_hold_sec": 2.0,
    "use_fixed_tp_resting": False,
    "emergency_cross_ticks": 3,
    "entry_reprice_cooldown_sec": 6.0,
    "cancel_velocity_10s_max": 1.60,
    "touch_opp_min": 0.004,
    "entry_spread_max_bp": 2.5,
    "adverse_mom_1s_max_bp": 0.2,
    "adverse_mom_max_bp": 0.5,
    "chase_mom_1s_max_bp": 0.457,
    "adverse_tape_max": 0.008,
    "entry_max_touch_qty": 0.0,
    "entry_confirm_taker_qty": 0.0,
    **_ASYM_EXIT_DEFAULTS,
    **_HC1S_IH_DEFAULTS,
}

HARD_LOCKS = {
    "SIZE_BTC": 0.001,
    "never_market": True,
    "STOP_CONSEC_LOSS": 8,
    "STOP_PNL_JPY": -300.0,
    "STOP_PNL_BP": -80.0,
    "AUTO_APPLY_LIVE": False,
}


def _sha8(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def _parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _clamp_whitelist(raw: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    mh = float(raw.get("min_hold_sec", 0.0))
    out["min_hold_sec"] = max(0.0, min(15.0, mh))
    out["use_fixed_tp_resting"] = bool(raw.get("use_fixed_tp_resting", False))
    ticks = int(raw.get("emergency_cross_ticks", 3))
    out["emergency_cross_ticks"] = max(1, min(5, ticks))
    cd = float(raw.get("entry_reprice_cooldown_sec", 6.0))
    out["entry_reprice_cooldown_sec"] = max(2.0, min(10.0, cd))
    # Gate-relax defaults (2026-11-18); 0 disables cancel guard; touch_opp_min <0 disables.
    cv = float(raw.get("cancel_velocity_10s_max", 1.60))
    out["cancel_velocity_10s_max"] = max(0.0, min(5.0, cv))
    cv1 = float(raw.get("cancel_velocity_1s_max", 1.39576))
    out["cancel_velocity_1s_max"] = max(0.0, min(10.0, cv1))
    to = float(raw.get("touch_opp_min", 0.004))
    out["touch_opp_min"] = max(-1.0, min(0.05, to))
    sp = float(raw.get("entry_spread_max_bp", 2.5))
    out["entry_spread_max_bp"] = max(0.5, min(5.0, sp))
    am1 = float(raw.get("adverse_mom_1s_max_bp", 0.2))
    out["adverse_mom_1s_max_bp"] = max(-1.0, min(5.0, am1))
    am = float(raw.get("adverse_mom_max_bp", 0.5))
    out["adverse_mom_max_bp"] = max(-1.0, min(5.0, am))
    ch = float(raw.get("chase_mom_1s_max_bp", 0.457))
    out["chase_mom_1s_max_bp"] = max(-1.0, min(5.0, ch))
    at = float(raw.get("adverse_tape_max", 0.008))
    out["adverse_tape_max"] = max(-1.0, min(0.05, at))
    out["entry_max_touch_qty"] = max(0.0, min(0.1, float(raw.get("entry_max_touch_qty", 0.0))))
    out["entry_confirm_taker_qty"] = max(
        0.0, min(0.05, float(raw.get("entry_confirm_taker_qty", 0.0)))
    )
    # Asym exit: early_cut_bp in [-3.5, 0]; 0 = off. trail_arm>0 enables runner.
    ec = float(raw.get("early_cut_bp", -2.5))
    out["early_cut_bp"] = max(-3.5, min(0.0, ec))
    arm = float(raw.get("trail_arm_mfe_bp", 1.5))
    out["trail_arm_mfe_bp"] = max(0.0, min(5.0, arm))
    gb = float(raw.get("trail_giveback_bp", 0.5))
    out["trail_giveback_bp"] = max(0.0, min(3.0, gb))
    fl = float(raw.get("trail_floor_bp", 0.3))
    out["trail_floor_bp"] = max(-1.0, min(3.0, fl))
    out["favorable_only_min_hold"] = bool(raw.get("favorable_only_min_hold", True))
    # InventoryHazard COMBO_EC25_IH10_TR15 (raw mfe ceiling)
    out["ih_min_hold_sec"] = max(0.0, min(90.0, float(raw.get("ih_min_hold_sec", 10.0))))
    out["ih_min_dd_bp"] = max(0.0, min(10.0, float(raw.get("ih_min_dd_bp", 1.5))))
    out["ih_max_mfe_rec"] = max(0.0, min(5.0, float(raw.get("ih_max_mfe_rec", 0.5))))
    return out


def resolve_rd_discord_webhook_url(params: Optional[Dict[str, Any]] = None) -> str:
    """Prefer live_exec_params.json → env → hard-coded LIVE webhook."""
    p = params if params is not None else load_params()
    from_file = str(p.get("discord_webhook_url") or "").strip()
    if from_file.startswith("http"):
        return from_file
    env = (
        os.environ.get("DISCORD_LIVE_WEBHOOK_URL")
        or os.environ.get("DISCORD_TF2B_WOBI3_LIVE_WEBHOOK_URL")
        or ""
    ).strip()
    if env.startswith("http"):
        return env
    return LIVE_DISCORD_WEBHOOK_DEFAULT


def load_params(path: Optional[Path] = None) -> Dict[str, Any]:
    path = path or PARAMS_PATH
    if not path.exists():
        return {
            "cycle_id": "EXEC_CYCLE_001_PARITY_SYNC",
            "updated_jst": datetime.now(JST).isoformat(),
            "hard_locks": dict(HARD_LOCKS),
            "whitelist": dict(CYCLE1_PARAMS),
            "previous": None,
        }
    obj = json.loads(path.read_text(encoding="utf-8"))
    wl = _clamp_whitelist(obj.get("whitelist") or {})
    obj["whitelist"] = wl
    obj["hard_locks"] = dict(HARD_LOCKS)
    return obj


def save_params(obj: Dict[str, Any], path: Optional[Path] = None) -> None:
    path = path or PARAMS_PATH
    obj = deepcopy(obj)
    obj["whitelist"] = _clamp_whitelist(obj.get("whitelist") or {})
    if obj.get("previous") is not None and isinstance(obj.get("previous"), dict):
        obj["previous"] = _clamp_whitelist(obj["previous"])
    obj["hard_locks"] = dict(HARD_LOCKS)
    obj["discord_webhook_url"] = resolve_rd_discord_webhook_url(obj)
    obj["updated_jst"] = datetime.now(JST).isoformat()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def append_ledger(row: Dict[str, Any], path: Optional[Path] = None) -> None:
    path = path or EXEC_LEDGER
    path.parent.mkdir(parents=True, exist_ok=True)
    assert path.resolve() != EXPERIMENT_LEDGER.resolve()
    with path.open("a", encoding="utf-8") as fp:
        fp.write(json.dumps(row, ensure_ascii=False) + "\n")


def resolve_live_trade_path(explicit: Optional[Path] = None) -> Path:
    """Prefer Go trades_telemetry.jsonl; fall back to legacy paired_ledger."""
    if explicit is not None:
        return explicit
    if GO_TELEMETRY.exists() and GO_TELEMETRY.stat().st_size > 0:
        return GO_TELEMETRY
    if LEGACY_PAIRED_LEDGER.exists() and LEGACY_PAIRED_LEDGER.stat().st_size > 0:
        return LEGACY_PAIRED_LEDGER
    return GO_TELEMETRY


def _normalize_trade_row(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Map Go telemetry keys onto the paired_ledger-shaped fields used by metrics."""
    r = dict(raw)
    if "pnl_bp" not in r and "realized_bp" in r:
        r["pnl_bp"] = float(r.get("realized_bp") or 0.0)
    if "pnl_jpy" not in r and "realized_jpy" in r:
        r["pnl_jpy"] = float(r.get("realized_jpy") or 0.0)
    if "is_win" not in r:
        r["is_win"] = float(r.get("pnl_bp") or 0.0) > 0
    if "ts" not in r:
        # Prefer exit_ts_jst; else entry.
        for key in ("exit_ts_jst", "entry_ts_jst"):
            if r.get(key):
                try:
                    r["ts"] = datetime.fromisoformat(str(r[key])).timestamp()
                    break
                except Exception:
                    pass
    if "exit_reason" not in r and r.get("exit_reason") is None:
        r["exit_reason"] = r.get("exit_reason") or ""
    if "px_src" not in r:
        r["px_src"] = "GO_TELEMETRY" if r.get("source") == "go_trades_telemetry" else r.get("px_src")
    if "entry_side" not in r and r.get("side"):
        r["entry_side"] = r.get("side")
    return r


def _live_rows(path: Optional[Path] = None) -> List[Dict[str, Any]]:
    path = resolve_live_trade_path(path)
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(_normalize_trade_row(json.loads(line)))
    return rows


def win_loss_feature_summary(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Compare entry/path features for winning vs losing trades."""
    wins = [r for r in rows if float(r.get("pnl_bp") or 0.0) > 0]
    losses = [r for r in rows if float(r.get("pnl_bp") or 0.0) <= 0]
    exit_counts = Counter(str(r.get("exit_reason") or "").split("(")[0].strip() for r in rows)
    features: Dict[str, Any] = {}
    for key in FEATURE_COMPARE_KEYS:
        wv = [float(r[key]) for r in wins if r.get(key) is not None]
        lv = [float(r[key]) for r in losses if r.get(key) is not None]
        if len(wv) < 1 and len(lv) < 1:
            continue
        w_mean = statistics.mean(wv) if wv else None
        l_mean = statistics.mean(lv) if lv else None
        delta = None
        if w_mean is not None and l_mean is not None:
            delta = round(l_mean - w_mean, 6)
        features[key] = {
            "win_mean": None if w_mean is None else round(w_mean, 6),
            "loss_mean": None if l_mean is None else round(l_mean, 6),
            "loss_minus_win": delta,
            "win_n": len(wv),
            "loss_n": len(lv),
        }
    ranked = sorted(
        (
            (abs(v["loss_minus_win"]), k, v)
            for k, v in features.items()
            if v.get("loss_minus_win") is not None
        ),
        reverse=True,
    )
    return {
        "n": len(rows),
        "wins": len(wins),
        "losses": len(losses),
        "exit_reason_counts": dict(exit_counts),
        "features": features,
        "top_loss_feature_deltas": [
            {"feature": k, **v} for _, k, v in ranked[:8]
        ],
    }


def _dry_rows_in_window(
    start: datetime,
    end: datetime,
    *,
    path: Path = DRY_LEDGER,
    strategy: str = STRATEGY,
    max_tail_bytes: int = 12_000_000,
) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    with path.open("rb") as fp:
        fp.seek(0, 2)
        size = fp.tell()
        fp.seek(max(0, size - max_tail_bytes))
        chunk = fp.read().decode("utf-8", "replace")
    out = []
    for line in chunk.splitlines():
        try:
            r = json.loads(line)
        except Exception:
            continue
        if r.get("strategy") != strategy:
            continue
        et = r.get("exit_time") or r.get("time")
        if not et:
            continue
        t = datetime.fromisoformat(str(et))
        if start <= t <= end:
            out.append(r)
    return out


def _avg_win_loss(pnls: Sequence[float]) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    avg_w = statistics.mean(wins) if wins else None
    avg_l = statistics.mean(losses) if losses else None
    payoff = None
    if avg_w is not None and avg_l is not None and abs(avg_l) > 1e-12:
        payoff = abs(avg_w / avg_l)
    return avg_w, avg_l, payoff


def _tp_cap_loss_bp(live_rows: Sequence[Dict[str, Any]]) -> float:
    loss = 0.0
    for r in live_rows:
        tag = str(r.get("exit_reason") or "")
        pnl = float(r.get("pnl_bp") or 0.0)
        if pnl <= 0:
            continue
        if tag.startswith("TP_RESTING") or (tag.startswith("TP ") and pnl <= 2.1):
            loss += max(0.0, 5.0 - pnl)
    return round(loss, 4)


def _sl_prot_slippage_bp(live_rows: Sequence[Dict[str, Any]]) -> float:
    slips = []
    for r in live_rows:
        tag = str(r.get("exit_reason") or "")
        if not (tag.startswith("SL") or "PROT_CAP" in tag or "PROT_TIMEOUT" in tag):
            continue
        m = re.search(r"ret=([+-]?[0-9.]+)bp", tag)
        if not m:
            continue
        slips.append(float(r.get("pnl_bp") or 0.0) - float(m.group(1)))
    return round(statistics.mean(slips), 4) if slips else 0.0


def _resting_small_loss_rate(live_rows: Sequence[Dict[str, Any]]) -> float:
    n = len(live_rows)
    if n <= 0:
        return 0.0
    bad = sum(
        1
        for r in live_rows
        if str(r.get("exit_reason") or "").startswith("RESTING_EXIT")
        and float(r.get("pnl_bp") or 0.0) < 0
    )
    return round(bad / n, 4)


def asym_exit_cf_summary(
    live_rows: Sequence[Dict[str, Any]],
    *,
    early_cut_bp: float = -1.5,
    trail_arm_mfe_bp: float = 1.5,
    trail_giveback_bp: float = 0.5,
    trail_floor_bp: float = 0.3,
) -> Dict[str, Any]:
    """Endpoint counterfactual for 損小利大 exits (research → repair signal).

    Uses mfe/mae/t_to_* only — not a tick-path BT. Positive lift vs realized
    sum_bp is the ASYM_EXIT bottleneck cue for whitelist step.
    """
    n = len(live_rows)
    if n <= 0:
        return {
            "n": 0,
            "baseline_sum_bp": 0.0,
            "cf_sum_bp": 0.0,
            "lift_bp": 0.0,
            "never_fav_loss_n": 0,
            "never_fav_loss_sum_bp": 0.0,
            "deep_sl_n": 0,
            "early_cut_n": 0,
            "trail_n": 0,
            "false_kill_wins": 0,
        }
    base = 0.0
    cf = 0.0
    never_fav_n = 0
    never_fav_sum = 0.0
    deep_sl_n = 0
    early_n = 0
    trail_n = 0
    false_kill = 0
    for r in live_rows:
        pnl = float(r.get("pnl_bp") or 0.0)
        mfe = float(r.get("mfe_bp") or 0.0)
        mae = float(r.get("mae_bp") or 0.0)
        tm = float(r.get("t_to_mfe_sec") or 1e9)
        ta = float(r.get("t_to_mae_sec") or 1e9)
        tag = str(r.get("exit_reason") or "")
        base += pnl
        if pnl <= 0 and mfe < 0.5:
            never_fav_n += 1
            never_fav_sum += pnl
        if tag.startswith("SL") or "hard_stop" in tag or "PROT_CAP" in tag:
            if pnl <= -3.0:
                deep_sl_n += 1
        out = pnl
        adverse_first = mae <= early_cut_bp and (ta <= tm or mfe < trail_arm_mfe_bp)
        if adverse_first:
            out = early_cut_bp
            early_n += 1
            if pnl > 0:
                false_kill += 1
        elif mfe >= trail_arm_mfe_bp > 0:
            trail = max(trail_floor_bp, mfe - trail_giveback_bp)
            if trail != pnl:
                out = trail
                trail_n += 1
        cf += out
    return {
        "n": n,
        "baseline_sum_bp": round(base, 4),
        "cf_sum_bp": round(cf, 4),
        "lift_bp": round(cf - base, 4),
        "never_fav_loss_n": never_fav_n,
        "never_fav_loss_sum_bp": round(never_fav_sum, 4),
        "deep_sl_n": deep_sl_n,
        "early_cut_n": early_n,
        "trail_n": trail_n,
        "false_kill_wins": false_kill,
        "cf_params": {
            "early_cut_bp": early_cut_bp,
            "trail_arm_mfe_bp": trail_arm_mfe_bp,
            "trail_giveback_bp": trail_giveback_bp,
            "trail_floor_bp": trail_floor_bp,
        },
    }


def _px_src_rate(live_rows: Sequence[Dict[str, Any]]) -> float:
    n = len(live_rows)
    if n <= 0:
        return 0.0
    ok = sum(1 for r in live_rows if str(r.get("px_src") or "") == "GETEXECUTIONS")
    return round(ok / n, 4)


def _cancel_rate(state_path: Path = LIVE_STATE) -> Optional[float]:
    if not state_path.exists():
        return None
    st = json.loads(state_path.read_text(encoding="utf-8"))
    posts = float(st.get("posts") or 0)
    cancels = float(st.get("cancels") or 0)
    if posts <= 0:
        return None
    return round(cancels / posts, 4)


def summarize_side(name: str, pnls: Sequence[float]) -> Dict[str, Any]:
    avg_w, avg_l, payoff = _avg_win_loss(pnls)
    wins = sum(1 for p in pnls if p > 0)
    losses = sum(1 for p in pnls if p < 0)
    flats = sum(1 for p in pnls if p == 0)
    return {
        "name": name,
        "n": len(pnls),
        "wins": wins,
        "losses": losses,
        "flats": flats,
        "win_rate_pct": round(100.0 * wins / len(pnls), 1) if pnls else None,
        "sum_bp": round(sum(pnls), 4) if pnls else 0.0,
        "ev_bp": round(statistics.mean(pnls), 4) if pnls else None,
        "avg_win_bp": None if avg_w is None else round(avg_w, 4),
        "avg_loss_bp": None if avg_l is None else round(avg_l, 4),
        "payoff_ratio": None if payoff is None else round(payoff, 4),
        "mean_bp": round(statistics.mean(pnls), 4) if pnls else None,
    }


def compare_rows(
    live_rows: Sequence[Dict[str, Any]],
    dry_rows: Sequence[Dict[str, Any]],
    *,
    window_start: Optional[str] = None,
    window_end: Optional[str] = None,
) -> Dict[str, Any]:
    live_pnls = [float(r.get("pnl_bp") or 0.0) for r in live_rows]
    dry_pnls = [float(r.get("ret_bp") or r.get("pnl_bp") or 0.0) for r in dry_rows]
    live_s = summarize_side("LIVE", live_pnls)
    dry_s = summarize_side("DRY", dry_pnls)
    slip = _sl_prot_slippage_bp(live_rows)
    return {
        "window_start": window_start,
        "window_end": window_end,
        "live": live_s,
        "dry": dry_s,
        "delta_payoff_ratio": (
            None
            if live_s["payoff_ratio"] is None or dry_s["payoff_ratio"] is None
            else round(float(live_s["payoff_ratio"]) - float(dry_s["payoff_ratio"]), 4)
        ),
        "delta_avg_win_bp": (
            None
            if live_s["avg_win_bp"] is None or dry_s["avg_win_bp"] is None
            else round(float(live_s["avg_win_bp"]) - float(dry_s["avg_win_bp"]), 4)
        ),
        "tp_cap_loss_bp": _tp_cap_loss_bp(live_rows),
        "sl_prot_slippage_bp": slip,
        "fee_and_cross_slip_bp": slip,
        "fee_bp_mean": 0.0,
        "cross_slip_bp_mean": slip,
        "resting_small_loss_rate": _resting_small_loss_rate(live_rows),
        "cancel_rate": _cancel_rate(),
        "px_src_rate": _px_src_rate(live_rows),
        "exit_reason_counts": dict(
            Counter(str(r.get("exit_reason") or "").split("(")[0].strip() for r in live_rows)
        ),
        "win_loss_features": win_loss_feature_summary(live_rows),
        "asym_exit_cf": asym_exit_cf_summary(live_rows),
        "trade_source": str(resolve_live_trade_path()),
    }


def compare_window(*, start: datetime, end: datetime) -> Dict[str, Any]:
    live_f = []
    for r in _live_rows():
        ts = r.get("ts")
        if ts is None:
            live_f.append(r)
            continue
        t = datetime.fromtimestamp(float(ts), tz=JST)
        if start <= t <= end:
            live_f.append(r)
    dry = _dry_rows_in_window(start, end)
    return compare_rows(
        live_f, dry, window_start=start.isoformat(), window_end=end.isoformat()
    )


def evaluate_last_n(n: int = DEFAULT_REVIEW_TRADES) -> Dict[str, Any]:
    live = _live_rows()
    slice_rows = live[-n:] if n > 0 else live
    if not slice_rows:
        return {"ok": False, "reason": "NO_LIVE_TRADES", "metrics": None}
    ts0 = float(slice_rows[0].get("ts") or 0.0)
    ts1 = float(slice_rows[-1].get("ts") or 0.0)
    start = datetime.fromtimestamp(ts0, tz=JST) if ts0 else datetime.now(JST) - timedelta(hours=2)
    end = datetime.fromtimestamp(ts1, tz=JST) if ts1 else datetime.now(JST)
    dry = _dry_rows_in_window(start, end)
    metrics = compare_rows(
        slice_rows, dry, window_start=start.isoformat(), window_end=end.isoformat()
    )
    return {"ok": True, "n": len(slice_rows), "metrics": metrics}


def register_cycle0(*, start: datetime, end: datetime) -> Dict[str, Any]:
    metrics = compare_window(start=start, end=end)
    row = {
        "ts_jst": datetime.now(JST).isoformat(),
        "cycle_id": "EXEC_CYCLE_000_BASELINE",
        "status": "VERIFIED_FAIL",
        "hypothesis": [
            "H_A_TP_CAP_MIN_HOLD",
            "H_B_SL_PROT_EXIT_LATENCY",
            "H_C_ENTRY_REPRICE_CANCEL",
        ],
        "changed_code_paths": [],
        "whitelist": None,
        "metrics": metrics,
        "notes": "Baseline LIVE vs same-window DRY. No code change.",
        "stdout_sha256_8": "",
    }
    row["stdout_sha256_8"] = _sha8(json.dumps(row, sort_keys=True, ensure_ascii=False))
    append_ledger(row)
    return row


def apply_cycle1() -> Dict[str, Any]:
    prev = load_params()
    obj = {
        "cycle_id": "EXEC_CYCLE_001_PARITY_SYNC",
        "hard_locks": dict(HARD_LOCKS),
        "whitelist": dict(CYCLE1_PARAMS),
        "previous": prev.get("whitelist"),
    }
    save_params(obj)
    row = {
        "ts_jst": datetime.now(JST).isoformat(),
        "cycle_id": "EXEC_CYCLE_001_PARITY_SYNC",
        "status": "PROPOSED",
        "hypothesis": [
            "H_A_TP_CAP_MIN_HOLD",
            "H_B_SL_PROT_EXIT_LATENCY",
            "H_C_ENTRY_REPRICE_CANCEL",
        ],
        "whitelist": dict(CYCLE1_PARAMS),
        "changed_code_paths": [
            "run_wobimm4x2_prot_live.load_live_exec_params",
            "decide_wobimm4x2_prot(min_hold/use_fixed_tp_resting)",
            "_deep_cross_limit_px(emergency_cross_ticks)",
            "_post(entry_reprice_cooldown_sec)",
        ],
        "verify_gates": {
            "avg_win_bp_closer_to_dry": "UNVERIFIED_PENDING_LIVE_WINDOW",
            "payoff_ratio_closer_to_dry": "UNVERIFIED_PENDING_LIVE_WINDOW",
            "resting_small_loss_rate": "WATCH",
            "market_orders": "MUST_REMAIN_ZERO",
        },
        "notes": "Cycle1 params active in live_exec_params.json",
        "stdout_sha256_8": "",
    }
    row["stdout_sha256_8"] = _sha8(json.dumps(row, sort_keys=True, ensure_ascii=False))
    append_ledger(row)
    return {"params": load_params(), "ledger_row": row}


def apply_cycle2(
    *,
    previous_metrics: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Activate EXEC_CYCLE_002 with Cycle1 whitelist snapshotted into previous."""
    prev = load_params()
    prev_wl = _clamp_whitelist(prev.get("whitelist") or CYCLE1_PARAMS)
    # Explicit Cycle-1 snapshot (noop-rollback prevention)
    cycle1_snap = dict(CYCLE1_PARAMS)
    obj = {
        "cycle_id": CYCLE2_ID,
        "hard_locks": dict(HARD_LOCKS),
        "whitelist": dict(CYCLE2_PARAMS),
        "previous": cycle1_snap,
        "previous_metrics": previous_metrics
        or prev.get("previous_metrics")
        or {
            "payoff_ratio": 0.5377,
            "ev_bp": -0.9134,
            "resting_small_loss_rate": 0.2727,
            "n": 77,
            "source": "AUTO_EXEC_ROLLBACK_20261117032907",
        },
        "discord_webhook_url": prev.get("discord_webhook_url")
        or (
            "https://discord.com/api/webhooks/1571953699109212260/"
            "e0G63Tce1ttRvdTVYpf6OvxQqWyulx6x9oTFPpXqmgjrXubCdI_OnsU46oicK59B11FR"
        ),
    }
    save_params(obj)
    row = {
        "ts_jst": datetime.now(JST).isoformat(),
        "cycle_id": CYCLE2_ID,
        "status": "PROPOSED",
        "hypothesis": [
            "H_RESTING_MIN_HOLD",
            "H_INV_LOCK_STRICT",
            "H_B_SL_PROT_EXIT_LATENCY",
        ],
        "whitelist": dict(CYCLE2_PARAMS),
        "previous": cycle1_snap,
        "previous_metrics": obj["previous_metrics"],
        "changed_code_paths": [
            "run_wobimm4x2_prot_live._entry_gate_ok",
            "run_wobimm4x2_prot_live._protect_inventory",
            "decide_wobimm4x2_prot(min_hold RESTING suppress)",
            "live_execution_rd_loop.auto_tune_bounded(previous_metrics)",
            "live_execution_rd_loop.daemon_auto_restart",
        ],
        "notes": "Cycle2 INV_LOCK + min_hold_sec=2.0; Cycle1 snapshotted to previous",
        "stdout_sha256_8": "",
    }
    row["stdout_sha256_8"] = _sha8(json.dumps(row, sort_keys=True, ensure_ascii=False))
    append_ledger(row)
    return {"params": load_params(), "ledger_row": row, "previous_whitelist": prev_wl}


def _baselines_from_previous_metrics(
    params: Dict[str, Any],
    *,
    baseline_payoff: Optional[float],
    baseline_ev: Optional[float],
    baseline_resting: Optional[float],
) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    """Prefer previous_metrics (prior cycle measured) over CLI Cycle0 defaults."""
    pm = params.get("previous_metrics") or {}
    payoff = pm.get("payoff_ratio")
    ev = pm.get("ev_bp")
    resting = pm.get("resting_small_loss_rate")
    out_p = float(payoff) if payoff is not None else baseline_payoff
    out_e = float(ev) if ev is not None else baseline_ev
    out_r = float(resting) if resting is not None else baseline_resting
    return out_p, out_e, out_r


def _run_scoped_tests() -> Tuple[int, str]:
    cmd = [
        str(PY),
        "-m",
        "unittest",
        "tests/test_live_execution_rd_loop.py",
        "tests/test_wobimm4x2_prot_live_exec_sync.py",
        "tests/test_wobimm4x2_prot_live_exit_rate.py",
    ]
    proc = subprocess.run(
        cmd,
        cwd=str(AG),
        capture_output=True,
        text=True,
        env={**dict(**{k: v for k, v in __import__("os").environ.items()}), "PYTHONPATH": str(AG)},
    )
    out = (proc.stdout or "") + (proc.stderr or "")
    return int(proc.returncode), out


def _bottleneck(metrics: Dict[str, Any]) -> str:
    live = metrics.get("live") or {}
    dry = metrics.get("dry") or {}
    tp_cap = float(metrics.get("tp_cap_loss_bp") or 0.0)
    slip = float(metrics.get("sl_prot_slippage_bp") or 0.0)
    cancel = float(metrics.get("cancel_rate") or 0.0)
    rest = float(metrics.get("resting_small_loss_rate") or 0.0)
    asym = metrics.get("asym_exit_cf") or {}
    lift = float(asym.get("lift_bp") or 0.0)
    never_fav = int(asym.get("never_fav_loss_n") or 0)
    n = int(live.get("n") or asym.get("n") or 0)
    scores = {
        "TP_CAP": tp_cap,
        "SL_DELAY": abs(min(0.0, slip)) * 10.0,
        "REPRICE": max(0.0, cancel - 0.5) * 20.0,
        "RESTING_SMALL_LOSS": rest * 20.0,
        # 損小利大: CF lift + share of never-favorable losses
        "ASYM_EXIT": max(0.0, lift) + (20.0 * never_fav / n if n > 0 else 0.0),
    }
    # if avg_win far below dry, bias TP_CAP
    aw_l = live.get("avg_win_bp")
    aw_d = dry.get("avg_win_bp")
    if aw_l is not None and aw_d is not None and float(aw_d) - float(aw_l) > 2.0:
        scores["TP_CAP"] += float(aw_d) - float(aw_l)
    return max(scores.items(), key=lambda kv: kv[1])[0]


def _step_tune(wl: Dict[str, Any], bottleneck: str) -> Dict[str, Any]:
    nxt = dict(wl)
    if bottleneck == "TP_CAP":
        nxt["use_fixed_tp_resting"] = False
        nxt["min_hold_sec"] = max(0.0, float(nxt.get("min_hold_sec") or 0.0) - 2.0)
        # Letting winners run: arm trail if still off
        if float(nxt.get("trail_arm_mfe_bp") or 0.0) <= 0:
            nxt["trail_arm_mfe_bp"] = 1.5
            nxt["trail_giveback_bp"] = 0.5
            nxt["trail_floor_bp"] = 0.3
    elif bottleneck == "SL_DELAY":
        ticks = int(nxt.get("emergency_cross_ticks") or 3)
        nxt["emergency_cross_ticks"] = min(5, ticks + 1)
    elif bottleneck == "REPRICE":
        cd = float(nxt.get("entry_reprice_cooldown_sec") or 6.0)
        nxt["entry_reprice_cooldown_sec"] = min(10.0, cd + 1.0)
    elif bottleneck == "RESTING_SMALL_LOSS":
        # Cycle2 path: soft-only style — raise min_hold slightly without fixed TP
        nxt["use_fixed_tp_resting"] = False
        mh = float(nxt.get("min_hold_sec") or 0.0)
        nxt["min_hold_sec"] = min(15.0, mh + 2.0 if mh > 0 else 2.0)
    elif bottleneck == "ASYM_EXIT":
        # Enable / tighten 損小利大: early cut + trail-only extension
        nxt["favorable_only_min_hold"] = True
        nxt["use_fixed_tp_resting"] = False
        ec = float(nxt.get("early_cut_bp") or 0.0)
        if ec >= 0:
            nxt["early_cut_bp"] = -1.5
        else:
            # Already on → tighten toward -1.0 (smaller loss)
            nxt["early_cut_bp"] = max(-3.5, min(0.0, ec + 0.25))
        if float(nxt.get("trail_arm_mfe_bp") or 0.0) <= 0:
            nxt["trail_arm_mfe_bp"] = 1.5
            nxt["trail_giveback_bp"] = 0.5
            nxt["trail_floor_bp"] = 0.3
        mh = float(nxt.get("min_hold_sec") or 0.0)
        if mh > 5.0:
            nxt["min_hold_sec"] = 5.0
    return _clamp_whitelist(nxt)


def _session_pnl_jpy_from_rows(rows: Sequence[Dict[str, Any]]) -> float:
    return float(sum(float(r.get("pnl_jpy") or r.get("realized_jpy") or 0.0) for r in rows))


def maybe_safety_stop(
    *,
    consec_worsen: int,
    session_pnl_jpy: float,
    reason_extra: str = "",
) -> Optional[Dict[str, Any]]:
    """Write GO=STOPPED on 3 consecutive worsen cycles or daily −300 JPY."""
    if int(consec_worsen) >= int(MAX_CONSEC_WORSEN):
        reason = f"AUTO_STOP_CONSEC_WORSEN_{consec_worsen}{reason_extra}"
        write_go_flag(status="STOPPED", reason=reason, operator="exec_rd_loop")
        return {"stopped": True, "reason": reason}
    if float(session_pnl_jpy) <= float(HARD_LOCKS["STOP_PNL_JPY"]):
        reason = f"AUTO_STOP_PNL_JPY_{session_pnl_jpy:.2f}{reason_extra}"
        write_go_flag(status="STOPPED", reason=reason, operator="exec_rd_loop")
        return {"stopped": True, "reason": reason}
    return None


def auto_tune_bounded(
    *,
    n: int = DEFAULT_REVIEW_TRADES,
    min_n: int = DEFAULT_MIN_N,
    baseline_payoff: Optional[float] = None,
    baseline_ev: Optional[float] = None,
    baseline_resting: Optional[float] = None,
) -> Dict[str, Any]:
    ev = evaluate_last_n(n)
    if not ev.get("ok"):
        return {"action": "SKIP", "reason": ev.get("reason"), "evaluate": ev}
    metrics = ev["metrics"]
    live = metrics["live"]
    nn = int(live.get("n") or 0)
    if nn < min_n:
        row = {
            "ts_jst": datetime.now(JST).isoformat(),
            "cycle_id": load_params().get("cycle_id"),
            "status": "NEED_MORE_DATA",
            "metrics": metrics,
            "n": nn,
            "min_n": min_n,
            "win_loss_features": metrics.get("win_loss_features"),
        }
        append_ledger(row)
        return {"action": "NEED_MORE_DATA", "evaluate": ev, "ledger": row}

    payoff = live.get("payoff_ratio")
    ev_bp = live.get("ev_bp")
    resting = float(metrics.get("resting_small_loss_rate") or 0.0)
    params = load_params()
    consec_worsen = int(params.get("consec_worsen_cycles") or 0)
    bl_payoff, bl_ev, bl_resting = _baselines_from_previous_metrics(
        params,
        baseline_payoff=baseline_payoff,
        baseline_ev=baseline_ev,
        baseline_resting=baseline_resting,
    )
    worsened = False
    if bl_payoff is not None and payoff is not None and float(payoff) < float(bl_payoff) - 0.05:
        worsened = True
    if bl_ev is not None and ev_bp is not None and float(ev_bp) < float(bl_ev) - 0.3:
        worsened = True
    if bl_resting is not None and resting > float(bl_resting) + 0.10:
        worsened = True

    slice_rows = _live_rows()[-n:] if n > 0 else _live_rows()
    session_pnl_jpy = _session_pnl_jpy_from_rows(slice_rows)
    stop = maybe_safety_stop(consec_worsen=consec_worsen, session_pnl_jpy=session_pnl_jpy)
    if stop and stop.get("stopped") and consec_worsen >= MAX_CONSEC_WORSEN:
        row = {
            "ts_jst": datetime.now(JST).isoformat(),
            "cycle_id": params.get("cycle_id"),
            "status": "AUTO_STOP_CONSEC_WORSEN",
            "metrics": metrics,
            "consec_worsen_cycles": consec_worsen,
            "win_loss_features": metrics.get("win_loss_features"),
            "notes": stop.get("reason"),
        }
        append_ledger(row)
        return {"action": "AUTO_STOP_CONSEC_WORSEN", "evaluate": ev, "ledger": row, "stop": stop}
    if session_pnl_jpy <= float(HARD_LOCKS["STOP_PNL_JPY"]):
        stop = maybe_safety_stop(consec_worsen=0, session_pnl_jpy=session_pnl_jpy)
        row = {
            "ts_jst": datetime.now(JST).isoformat(),
            "cycle_id": params.get("cycle_id"),
            "status": "AUTO_STOP_PNL_JPY",
            "metrics": metrics,
            "session_pnl_jpy": session_pnl_jpy,
            "win_loss_features": metrics.get("win_loss_features"),
            "notes": (stop or {}).get("reason"),
        }
        append_ledger(row)
        return {"action": "AUTO_STOP_PNL_JPY", "evaluate": ev, "ledger": row, "stop": stop}

    # Also fail if LIVE payoff still far below DRY and worse than 0.5
    dry_pay = (metrics.get("dry") or {}).get("payoff_ratio")
    status = "VERIFIED_PASS"
    if payoff is not None and dry_pay is not None and float(payoff) + 0.3 < float(dry_pay):
        # not close enough — fail unless improved vs baseline
        if bl_payoff is None or float(payoff) <= float(bl_payoff) + 0.05:
            status = "VERIFIED_FAIL"

    if worsened and params.get("previous") is not None:
        cur_wl = _clamp_whitelist(params.get("whitelist") or {})
        prev_wl = _clamp_whitelist(params.get("previous") or {})
        noop = cur_wl == prev_wl
        rolled = dict(params)
        rolled["whitelist"] = prev_wl
        rolled["previous"] = cur_wl
        rolled["consec_worsen_cycles"] = consec_worsen + 1
        rolled["previous_metrics"] = {
            "payoff_ratio": payoff,
            "ev_bp": ev_bp,
            "resting_small_loss_rate": resting,
            "n": nn,
        }
        rolled["cycle_id"] = f"AUTO_EXEC_ROLLBACK_{datetime.now(JST).strftime('%Y%m%d%H%M%S')}"
        save_params(rolled)
        stop2 = maybe_safety_stop(
            consec_worsen=int(rolled["consec_worsen_cycles"]),
            session_pnl_jpy=session_pnl_jpy,
        )
        row = {
            "ts_jst": datetime.now(JST).isoformat(),
            "cycle_id": rolled["cycle_id"],
            "status": "AUTO_EXEC_ROLLBACK",
            "metrics": metrics,
            "whitelist": rolled["whitelist"],
            "noop": bool(noop),
            "consec_worsen_cycles": rolled["consec_worsen_cycles"],
            "win_loss_features": metrics.get("win_loss_features"),
            "baseline_source": "previous_metrics"
            if params.get("previous_metrics")
            else "cli_baseline",
            "notes": (
                "Payoff/EV/resting worsened vs previous cycle → rollback previous whitelist"
                + ("; noop=true (previous==current)" if noop else "")
            ),
            "safety_stop": stop2,
        }
        append_ledger(row)
        return {
            "action": "AUTO_EXEC_ROLLBACK",
            "noop": bool(noop),
            "params": load_params(),
            "ledger": row,
            "evaluate": ev,
            "stop": stop2,
        }

    if status == "VERIFIED_PASS":
        cur = dict(params)
        cur["consec_worsen_cycles"] = 0
        save_params(cur)
        row = {
            "ts_jst": datetime.now(JST).isoformat(),
            "cycle_id": params.get("cycle_id"),
            "status": "VERIFIED_PASS",
            "metrics": metrics,
            "whitelist": params.get("whitelist"),
            "win_loss_features": metrics.get("win_loss_features"),
        }
        append_ledger(row)
        return {"action": "VERIFIED_PASS", "ledger": row, "evaluate": ev}

    # Propose one whitelist step after tests
    bn = _bottleneck(metrics)
    nxt_wl = _step_tune(params.get("whitelist") or CYCLE1_PARAMS, bn)
    # write temp, run tests against code (params file)
    trial = dict(params)
    trial["previous"] = params.get("whitelist")
    trial["whitelist"] = nxt_wl
    trial["consec_worsen_cycles"] = 0
    trial["cycle_id"] = f"AUTO_EXEC_TUNE_{bn}_{datetime.now(JST).strftime('%H%M%S')}"
    save_params(trial)
    rc, tout = _run_scoped_tests()
    if rc != 0:
        # revert
        revert = dict(params)
        save_params(revert)
        row = {
            "ts_jst": datetime.now(JST).isoformat(),
            "cycle_id": trial["cycle_id"],
            "status": "VERIFIED_FAIL",
            "metrics": metrics,
            "notes": "unittest failed after tune; params reverted",
            "unittest_sha8": _sha8(tout),
        }
        append_ledger(row)
        return {"action": "TUNE_TEST_FAIL", "evaluate": ev, "ledger": row, "unittest_rc": rc}

    row = {
        "ts_jst": datetime.now(JST).isoformat(),
        "cycle_id": trial["cycle_id"],
        "status": "PROPOSED",
        "bottleneck": bn,
        "whitelist": nxt_wl,
        "metrics": metrics,
        "win_loss_features": metrics.get("win_loss_features"),
        "unittest_sha8": _sha8(tout),
        "notes": "Whitelist stepped within bounds; Go hot-reloads live_exec_params.json (no process restart)",
    }
    append_ledger(row)
    return {
        "action": "TUNE_APPLIED",
        "bottleneck": bn,
        "params": load_params(),
        "ledger": row,
        "evaluate": ev,
        "unittest_rc": 0,
    }


def _daemon_log(msg: str) -> None:
    line = f"[{datetime.now(JST).strftime('%Y-%m-%dT%H:%M:%S%z')}] {msg}"
    print(line, flush=True)
    try:
        DAEMON_LOG.parent.mkdir(parents=True, exist_ok=True)
        with DAEMON_LOG.open("a", encoding="utf-8") as fp:
            fp.write(line + "\n")
    except Exception:
        pass


def load_daemon_state(path: Optional[Path] = None) -> Dict[str, Any]:
    path = path or DAEMON_STATE_PATH
    if not path.exists():
        return {
            "consec_auton_restarts": 0,
            "total_cycles": 0,
            "last_stop_reason": "",
            "halted": False,
            "halt_reason": "",
        }
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {
            "consec_auton_restarts": 0,
            "total_cycles": 0,
            "last_stop_reason": "",
            "halted": False,
            "halt_reason": "",
        }


def save_daemon_state(obj: Dict[str, Any], path: Optional[Path] = None) -> None:
    path = path or DAEMON_STATE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    obj = dict(obj)
    obj["updated_jst"] = datetime.now(JST).isoformat()
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def read_go_stop_reason(go_path: Optional[Path] = None, stop_path: Optional[Path] = None) -> str:
    go_path = go_path or GO_FLAG
    stop_path = stop_path or STOP_FLAG
    if go_path.exists():
        for line in go_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("reason="):
                return line.split("=", 1)[1].strip()
    if stop_path.exists():
        return stop_path.read_text(encoding="utf-8").strip()
    return ""


def read_live_state_pnl(path: Optional[Path] = None) -> Tuple[float, float]:
    path = path or LIVE_STATE
    if not path.exists():
        return 0.0, 0.0
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
        return float(obj.get("pnl_jpy") or 0.0), float(obj.get("pnl_bp") or 0.0)
    except Exception:
        return 0.0, 0.0


def is_hard_pnl_stop(
    *,
    stop_reason: str,
    pnl_jpy: float,
    pnl_bp: float,
) -> bool:
    r = str(stop_reason or "")
    if "STOP_PNL_JPY" in r or "STOP_PNL_BP" in r:
        return True
    if float(pnl_jpy) <= float(HARD_LOCKS["STOP_PNL_JPY"]):
        return True
    if float(pnl_bp) <= float(HARD_LOCKS["STOP_PNL_BP"]):
        return True
    return False


def decide_auton_restart(
    *,
    stop_reason: str,
    consec_auton_restarts: int,
    tests_ok: bool,
    hard_pnl: bool,
    max_consec: int = MAX_CONSEC_AUTON_RESTARTS,
) -> Dict[str, Any]:
    """Decide whether daemon may auto-restart LIVE.

    STOP_CONSEC_LOSS restarts capped at max_consec consecutive cycles.
    Hard PnL / test fail → permanent halt.
    Clean TARGET_TRADES / MAX_MINUTES → restart and reset consec counter.
    """
    if hard_pnl:
        return {
            "restart": False,
            "halt": True,
            "consec_auton_restarts": int(consec_auton_restarts),
            "reason": "HARD_PNL_STOP",
        }
    if not tests_ok:
        return {
            "restart": False,
            "halt": True,
            "consec_auton_restarts": int(consec_auton_restarts),
            "reason": "TESTS_OR_AUDIT_FAIL",
        }
    reason = str(stop_reason or "")
    if "STOP_CONSEC_LOSS" in reason:
        if int(consec_auton_restarts) >= int(max_consec):
            return {
                "restart": False,
                "halt": True,
                "consec_auton_restarts": int(consec_auton_restarts),
                "reason": f"MAX_CONSEC_AUTON_RESTARTS {consec_auton_restarts}>={max_consec}",
            }
        return {
            "restart": True,
            "halt": False,
            "consec_auton_restarts": int(consec_auton_restarts) + 1,
            "reason": "RESTART_AFTER_CONSEC_LOSS",
        }
    # Clean window end (TARGET_TRADES / MAX_MINUTES / PROCESS_GONE without hard pnl)
    return {
        "restart": True,
        "halt": False,
        "consec_auton_restarts": 0,
        "reason": "RESTART_CLEAN_WINDOW",
    }


def list_go_live_prot_pids() -> List[int]:
    """PIDs for bin/wobimm4x2-prot running in LIVE mode (never PAPER)."""
    pids: List[int] = []
    try:
        proc = subprocess.run(
            ["pgrep", "-af", r"bin/wobimm4x2-prot"],
            capture_output=True,
            text=True,
        )
    except Exception:
        return pids
    for line in (proc.stdout or "").splitlines():
        if "bin/wobimm4x2-prot" not in line and "wobimm4x2-prot" not in line:
            continue
        if "PAPER" in line:
            continue
        # Require explicit LIVE mode token in argv.
        if "-mode LIVE" not in line and "-mode=LIVE" not in line:
            continue
        parts = line.split(None, 1)
        if not parts:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid > 1:
            pids.append(pid)
    return sorted(set(pids))


def sigterm_go_live_prot(*, reason: str = "") -> Dict[str, Any]:
    """Send SIGTERM to running wobimm4x2-prot LIVE processes after GO=STOPPED."""
    import signal as _signal

    pids = list_go_live_prot_pids()
    sent: List[int] = []
    errors: List[str] = []
    for pid in pids:
        try:
            os.kill(pid, _signal.SIGTERM)
            sent.append(pid)
            _daemon_log(f"SIGTERM_GO_LIVE pid={pid} reason={reason}")
        except ProcessLookupError:
            errors.append(f"gone:{pid}")
        except PermissionError as e:
            errors.append(f"perm:{pid}:{e}")
        except Exception as e:
            errors.append(f"err:{pid}:{e}")
    return {"pids": pids, "sent": sent, "errors": errors, "reason": reason}


def write_go_flag(*, status: str, reason: str, operator: str = "exec_rd_daemon") -> None:
    body = (
        f"GO WOBIMM LIVE\n"
        f"status={status}\n"
        f"set={'1' if status == 'ACTIVE' else '0'}\n"
        f"operator={operator}\n"
        f"reason={reason}\n"
        f"strategy={STRATEGY}\n"
        f"size=0.001\n"
        f"wire=YES\n"
        f"maker=LIMIT\n"
        f"{'activated' if status == 'ACTIVE' else 'stopped'}_jst="
        f"{datetime.now(JST).strftime('%Y-%m-%dT%H:%M:%S%z')}\n"
    )
    GO_FLAG.write_text(body, encoding="utf-8")
    if status == "STOPPED":
        # Dual-path stop: flag poll inside Go + SIGTERM backup.
        try:
            sigterm_go_live_prot(reason=reason)
        except Exception as e:
            _daemon_log(f"SIGTERM_GO_LIVE_FAIL err={e}")


def clear_stop_flag() -> None:
    if STOP_FLAG.exists():
        STOP_FLAG.unlink()


def live_process_alive() -> bool:
    """True when Go-native wobimm4x2-prot LIVE is running (never the old Python runner)."""
    if LIVE_PID.exists():
        try:
            pid = int(LIVE_PID.read_text(encoding="utf-8").strip() or "0")
            if pid > 0 and Path(f"/proc/{pid}").exists():
                return True
        except Exception:
            pass
    try:
        proc = subprocess.run(
            ["pgrep", "-af", r"bin/wobimm4x2-prot.*-mode LIVE"],
            capture_output=True,
            text=True,
        )
        return proc.returncode == 0 and bool((proc.stdout or "").strip())
    except Exception:
        return False


def start_live_real() -> Dict[str, Any]:
    """REFUSE auto LIVE start — operator starts Go LIVE explicitly after analysis.

    Never invokes the legacy Python run_wobimm4x2_prot_live runner.
    """
    msg = (
        "REFUSE_AUTO_LIVE_START: Go LIVE must be started by operator after analysis; "
        "R&D loop only hot-reloads live_exec_params.json / writes GO=STOPPED"
    )
    _daemon_log(msg)
    return {
        "ok": False,
        "rc": 2,
        "stdout": msg,
        "alive": live_process_alive(),
        "pid": "",
        "refused": True,
    }


def run_monitor_once(
    *,
    target_trades: int = 30,
    max_minutes: int = 60,
    notify_discord: bool = True,
) -> Dict[str, Any]:
    """Block until monitor exits (TARGET / STOP / PROCESS_GONE / MAX_MINUTES)."""
    base_n = 0
    if LIVE_LEDGER.exists():
        base_n = sum(1 for _ in LIVE_LEDGER.open("r", encoding="utf-8") if _.strip())
    env = {
        **dict(os.environ),
        "ANTIGRAVITY_ROOT": str(AG),
        "TARGET_TRADES": str(int(target_trades)),
        "MAX_MINUTES": str(int(max_minutes)),
        "BASE_N": str(int(base_n)),
        "NOTIFY_DISCORD": "0",
        "SKIP_EVALUATE": "1",  # daemon owns full-session evaluate/tune
    }
    _daemon_log(f"MONITOR_START base_n={base_n} target={target_trades} max_min={max_minutes}")
    proc = subprocess.run(
        ["nice", "-n", "19", "ionice", "-c", "3", "bash", str(MONITOR_SCRIPT)],
        cwd=str(AG),
        env=env,
        text=True,
    )
    cur_n = base_n
    if LIVE_LEDGER.exists():
        cur_n = sum(1 for _ in LIVE_LEDGER.open("r", encoding="utf-8") if _.strip())
    session_n = max(1, cur_n - base_n)
    return {
        "rc": int(proc.returncode),
        "base_n": base_n,
        "cur_n": cur_n,
        "session_n": session_n,
    }


def run_session_evaluate_and_tune(
    *,
    session_n: int,
    notify_why: str,
    notify_discord: bool = True,
) -> Dict[str, Any]:
    result = auto_tune_bounded(n=max(1, int(session_n)), min_n=DEFAULT_MIN_N)
    out = {"ok": True, "auto_tune": result}
    text = json.dumps(out, ensure_ascii=False, indent=2)
    sha = _sha8(text)
    print(text, flush=True)
    print(f"STDOUT_SHA256_8={sha}", flush=True)
    discord = None
    if notify_discord:
        discord = notify_discord_result(why=notify_why, result=out, stdout_sha8=sha)
    # Persist measured metrics as previous_metrics for next cycle compare
    params = load_params()
    metrics = ((result.get("evaluate") or {}).get("metrics") or {})
    live = metrics.get("live") or {}
    if live.get("n"):
        params["previous_metrics"] = {
            "payoff_ratio": live.get("payoff_ratio"),
            "ev_bp": live.get("ev_bp"),
            "resting_small_loss_rate": metrics.get("resting_small_loss_rate"),
            "n": live.get("n"),
            "source": params.get("cycle_id"),
        }
        # Keep whitelist as-is after auto_tune (already saved inside)
        cur = load_params()
        cur["previous_metrics"] = params["previous_metrics"]
        save_params(cur)
    return {"result": result, "stdout_sha8": sha, "discord": discord, "session_n": session_n}


def run_gate_tests_and_audit() -> Dict[str, Any]:
    """Scoped unittest + governance audits. Returns ok bool."""
    env = {
        **dict(os.environ),
        "PYTHONPATH": str(AG),
        "DISABLE_DISCORD_NOTIFY": "1",
        "ANTIGRAVITY_ROOT": str(AG),
    }
    unit = subprocess.run(
        [
            "nice",
            "-n",
            "19",
            "ionice",
            "-c",
            "3",
            str(PY),
            "-m",
            "unittest",
            "tests/test_live_execution_rd_loop.py",
            "tests/test_wobimm4x2_prot_live_exec_sync.py",
            "tests/test_wobimm4x2_prot_live_exit_rate.py",
            "tests/test_wobimm_live_guards.py",
        ],
        cwd=str(AG),
        capture_output=True,
        text=True,
        env=env,
    )
    audit = subprocess.run(
        ["nice", "-n", "19", "ionice", "-c", "3", str(PY), "scripts/research/audit_agent_work.py"],
        cwd=str(AG),
        capture_output=True,
        text=True,
        env=env,
    )
    critic = subprocess.run(
        [
            "nice",
            "-n",
            "19",
            "ionice",
            "-c",
            "3",
            str(PY),
            "scripts/research/unified_critic_sentinel.py",
        ],
        cwd=str(AG),
        capture_output=True,
        text=True,
        env=env,
    )
    ok = unit.returncode == 0 and audit.returncode == 0 and critic.returncode == 0
    return {
        "ok": ok,
        "unittest_rc": int(unit.returncode),
        "audit_rc": int(audit.returncode),
        "critic_rc": int(critic.returncode),
        "unittest_sha8": _sha8((unit.stdout or "") + (unit.stderr or "")),
        "audit_sha8": _sha8((audit.stdout or "") + (audit.stderr or "")),
        "critic_sha8": _sha8((critic.stdout or "") + (critic.stderr or "")),
    }


def notify_daemon_event(title: str, description: str, *, color: int = 0x3498DB) -> Dict[str, Any]:
    payload = {
        "username": "WOBIMM4x2_PROT_EXEC_RD",
        "embeds": [
            {
                "title": title,
                "description": description,
                "color": color,
                "footer": {
                    "text": f"Antigravity · daemon · {datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S JST')}"
                },
            }
        ],
    }
    try:
        _ensure_rd_env()
        url = resolve_rd_discord_webhook_url()
        try:
            post_live_discord = _load_post_live_discord()
            status = post_live_discord(payload, webhook_url=url)
        except Exception as import_exc:
            # Never fail solely because dotenv / package __init__ is missing.
            status = _post_discord_urllib(payload, webhook_url=url)
            print(
                f"DISCORD_NOTIFY_FALLBACK import={import_exc} status={status}",
                flush=True,
            )
        line = f"DISCORD_NOTIFY status={status} title={title!r}"
        print(line, flush=True)
        _daemon_log(line)
        return {"ok": True, "http_status": status, "webhook": url[:48]}
    except Exception as exc:
        msg = f"DISCORD_NOTIFY_ERR {exc}"
        print(msg, flush=True)
        _daemon_log(msg)
        return {"ok": False, "error": str(exc)}


def daemon_auto_restart(
    *,
    target_trades: int = DEFAULT_REVIEW_TRADES,
    max_minutes: int = DEFAULT_REVIEW_MINUTES,
    max_loops: int = 0,
    notify_discord: bool = True,
) -> int:
    """Bounded Live Auto-R&D daemon: monitor → evaluate/tune → gate → restart.

    Default review: every 15 trades or 3h. max_loops=0 means unbounded until hard halt.
    """
    st = load_daemon_state()
    if st.get("halted"):
        _daemon_log(f"DAEMON_ALREADY_HALTED reason={st.get('halt_reason')}")
        return 2

    # Ensure Cycle2 params present
    params = load_params()
    if params.get("cycle_id") != CYCLE2_ID or float(
        (params.get("whitelist") or {}).get("min_hold_sec") or 0.0
    ) != 2.0:
        apply_cycle2()

    loop_i = 0
    while True:
        loop_i += 1
        if max_loops > 0 and loop_i > max_loops:
            _daemon_log(f"DAEMON_MAX_LOOPS {max_loops}")
            return 0

        if not live_process_alive():
            started = start_live_real()
            if not started.get("ok"):
                write_go_flag(status="STOPPED", reason="LIVE_START_FAIL")
                st["halted"] = True
                st["halt_reason"] = "LIVE_START_FAIL"
                save_daemon_state(st)
                if notify_discord:
                    notify_daemon_event(
                        "Daemon HALT · LIVE_START_FAIL",
                        f"```{started.get('stdout','')[-800:]}```",
                        color=0xE74C3C,
                    )
                return 1
            if notify_discord:
                notify_daemon_event(
                    "Daemon · LIVE START",
                    f"pid=`{started.get('pid')}` cycle=`{load_params().get('cycle_id')}` "
                    f"consec_restarts=`{st.get('consec_auton_restarts', 0)}`",
                    color=0x2ECC71,
                )

        mon = run_monitor_once(
            target_trades=target_trades,
            max_minutes=max_minutes,
            notify_discord=notify_discord,
        )
        session_n = int(mon.get("session_n") or 1)
        stop_reason = read_go_stop_reason()
        pnl_j, pnl_bp = read_live_state_pnl()
        _daemon_log(
            f"SESSION_END session_n={session_n} stop_reason={stop_reason!r} "
            f"pnl_jpy={pnl_j} pnl_bp={pnl_bp}"
        )

        # Full-session evaluate + auto-tune (monitor may already have run evaluate;
        # re-run with exact session_n for ledger consistency)
        ev = run_session_evaluate_and_tune(
            session_n=session_n,
            notify_why=f"daemon_session_{session_n}",
            notify_discord=notify_discord,
        )

        gates = run_gate_tests_and_audit()
        hard_pnl = is_hard_pnl_stop(
            stop_reason=stop_reason, pnl_jpy=pnl_j, pnl_bp=pnl_bp
        )
        decision = decide_auton_restart(
            stop_reason=stop_reason,
            consec_auton_restarts=int(st.get("consec_auton_restarts") or 0),
            tests_ok=bool(gates.get("ok")),
            hard_pnl=hard_pnl,
        )
        st["total_cycles"] = int(st.get("total_cycles") or 0) + 1
        st["last_stop_reason"] = stop_reason
        st["last_decision"] = decision
        st["last_gates"] = {
            "ok": gates.get("ok"),
            "unittest_rc": gates.get("unittest_rc"),
            "audit_rc": gates.get("audit_rc"),
            "critic_rc": gates.get("critic_rc"),
        }
        st["consec_auton_restarts"] = int(decision.get("consec_auton_restarts") or 0)

        row = {
            "ts_jst": datetime.now(JST).isoformat(),
            "cycle_id": load_params().get("cycle_id"),
            "status": "DAEMON_CYCLE",
            "session_n": session_n,
            "stop_reason": stop_reason,
            "decision": decision,
            "gates_ok": gates.get("ok"),
            "auto_tune_action": (ev.get("result") or {}).get("action"),
            "pnl_jpy": pnl_j,
            "pnl_bp": pnl_bp,
        }
        append_ledger(row)

        if decision.get("halt") or not decision.get("restart"):
            write_go_flag(
                status="STOPPED",
                reason=str(decision.get("reason") or stop_reason or "DAEMON_HALT"),
            )
            st["halted"] = True
            st["halt_reason"] = decision.get("reason")
            save_daemon_state(st)
            if notify_discord:
                notify_daemon_event(
                    f"Daemon HALT · {decision.get('reason')}",
                    f"stop=`{stop_reason}` session_n=`{session_n}` "
                    f"pnl=`{pnl_bp}bp`/`{pnl_j}JPY` gates_ok=`{gates.get('ok')}` "
                    f"consec=`{st.get('consec_auton_restarts')}`",
                    color=0xE74C3C,
                )
            _daemon_log(f"DAEMON_HALT {decision}")
            return 0

        save_daemon_state(st)
        # Restart path
        if live_process_alive():
            # Should be dead after monitor PROCESS_GONE/STOP; if still up, leave it.
            _daemon_log("LIVE_STILL_ALIVE skip_start")
        else:
            started = start_live_real()
            if not started.get("ok"):
                write_go_flag(status="STOPPED", reason="LIVE_RESTART_FAIL")
                st["halted"] = True
                st["halt_reason"] = "LIVE_RESTART_FAIL"
                save_daemon_state(st)
                if notify_discord:
                    notify_daemon_event(
                        "Daemon HALT · LIVE_RESTART_FAIL",
                        f"```{(started.get('stdout') or '')[-800:]}```",
                        color=0xE74C3C,
                    )
                return 1
        if notify_discord:
            wl = (load_params().get("whitelist") or {})
            notify_daemon_event(
                "Daemon · CYCLE TRANSITION RESTART",
                f"reason=`{decision.get('reason')}` session_n=`{session_n}` "
                f"action=`{(ev.get('result') or {}).get('action')}` "
                f"min_hold=`{wl.get('min_hold_sec')}` cross=`{wl.get('emergency_cross_ticks')}` "
                f"entry_cd=`{wl.get('entry_reprice_cooldown_sec')}` "
                f"consec_restarts=`{st.get('consec_auton_restarts')}` "
                f"pid=`{(LIVE_PID.read_text().strip() if LIVE_PID.exists() else '')}`",
                color=0x3498DB,
            )
        # continue loop → next monitor window


def notify_discord_result(
    *,
    why: str,
    result: Dict[str, Any],
    stdout_sha8: str = "",
) -> Dict[str, Any]:
    """Post Cycle eval / auto-tune result to LIVE Discord webhook."""
    _ensure_rd_env()
    post_live_discord = None
    import_err: Optional[BaseException] = None
    try:
        post_live_discord = _load_post_live_discord()
    except Exception as exc:
        import_err = exc

    action = str(
        (result.get("auto_tune") or {}).get("action")
        or (result.get("evaluate") and "EVALUATE")
        or "RESULT"
    )
    metrics = None
    if isinstance(result.get("auto_tune"), dict):
        metrics = ((result["auto_tune"].get("evaluate") or {}).get("metrics"))
    if metrics is None and isinstance(result.get("evaluate"), dict):
        metrics = (result["evaluate"] or {}).get("metrics")
    live = (metrics or {}).get("live") or {}
    dry = (metrics or {}).get("dry") or {}
    params = load_params()
    wl = params.get("whitelist") or {}
    color = {
        "VERIFIED_PASS": 0x2ECC71,
        "VERIFIED_FAIL": 0xE67E22,
        "AUTO_EXEC_ROLLBACK": 0xE74C3C,
        "TUNE_APPLIED": 0x3498DB,
        "TUNE_TEST_FAIL": 0xE74C3C,
        "NEED_MORE_DATA": 0x95A5A6,
        "EVALUATE": 0x3498DB,
    }.get(action, 0x95A5A6)
    wlf = (metrics or {}).get("win_loss_features") or {}
    top = wlf.get("top_loss_feature_deltas") or []
    top_txt = ", ".join(
        f"{t.get('feature')} Δ={t.get('loss_minus_win')}" for t in top[:5]
    ) or "n/a"
    desc = (
        f"**why**=`{why}` · **action**=`{action}`\n"
        f"source=`{(metrics or {}).get('trade_source')}`\n"
        f"LIVE n={live.get('n')} sum={live.get('sum_bp')}bp "
        f"avg_win={live.get('avg_win_bp')} avg_loss={live.get('avg_loss_bp')} "
        f"payoff={live.get('payoff_ratio')} ev={live.get('ev_bp')}\n"
        f"DRY n={dry.get('n')} sum={dry.get('sum_bp')}bp "
        f"payoff={dry.get('payoff_ratio')} ev={dry.get('ev_bp')}\n"
        f"cancel={ (metrics or {}).get('cancel_rate') } "
        f"resting_small_loss={ (metrics or {}).get('resting_small_loss_rate') } "
        f"sl_slip={ (metrics or {}).get('sl_prot_slippage_bp') }\n"
        f"exit_reasons=`{(metrics or {}).get('exit_reason_counts')}`\n"
        f"loss_features_top=`{top_txt}`\n"
        f"params min_hold={wl.get('min_hold_sec')} "
        f"fixed_tp={wl.get('use_fixed_tp_resting')} "
        f"cross_ticks={wl.get('emergency_cross_ticks')} "
        f"entry_cd={wl.get('entry_reprice_cooldown_sec')} "
        f"cancel_v10_max={wl.get('cancel_velocity_10s_max')} "
        f"touch_opp_min={wl.get('touch_opp_min')} "
        f"spread_max_bp={wl.get('entry_spread_max_bp')} "
        f"early_cut={wl.get('early_cut_bp')} "
        f"trail_arm={wl.get('trail_arm_mfe_bp')}/"
        f"{wl.get('trail_giveback_bp')}/fl{wl.get('trail_floor_bp')} "
        f"fav_hold={wl.get('favorable_only_min_hold')}\n"
        f"asym_cf=`{(metrics or {}).get('asym_exit_cf')}`\n"
        f"review=`{DEFAULT_REVIEW_TRADES}trades|{DEFAULT_REVIEW_MINUTES}min` "
        f"cycle=`{params.get('cycle_id')}` sha8=`{stdout_sha8}`"
    )
    payload = {
        "username": "WOBIMM4x2_PROT_EXEC_RD",
        "embeds": [
            {
                "title": f"Bounded Live Auto-R&D · {action}",
                "description": desc,
                "color": color,
                "footer": {
                    "text": f"Antigravity · LIVE exec RD · {datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S JST')}"
                },
            }
        ],
    }
    try:
        url = resolve_rd_discord_webhook_url(params)
        if post_live_discord is not None:
            status = post_live_discord(payload, webhook_url=url)
        else:
            status = _post_discord_urllib(payload, webhook_url=url)
            print(
                f"DISCORD_NOTIFY_FALLBACK import={import_err} status={status}",
                flush=True,
            )
        line = f"DISCORD_NOTIFY status={status} action={action}"
        print(line, flush=True)
        _daemon_log(line)
        return {"ok": True, "http_status": status, "action": action, "webhook": url[:48]}
    except Exception as exc:
        msg = f"DISCORD_NOTIFY_ERR {exc}"
        print(msg, flush=True)
        _daemon_log(msg)
        return {"ok": False, "error": str(exc)}


def daemon_watch_go(
    *,
    target_trades: int = DEFAULT_REVIEW_TRADES,
    max_minutes: int = DEFAULT_REVIEW_MINUTES,
    poll_sec: int = 20,
    notify_discord: bool = True,
) -> int:
    """Watch Go trades_telemetry.jsonl; evaluate/tune every N trades or max_minutes.

    Default: 15 trades OR 3 hours (研究→修繕→適用→検証→学習).
    Never starts LIVE (operator owns bin/wobimm4x2-prot). Never touches Python
    runners / UDS bridge / experiment_ledger.jsonl.
    """
    import time as _time

    st = load_daemon_state()
    st["halted"] = False
    st["halt_reason"] = ""
    st["mode"] = "daemon_watch_go"
    st["base_n"] = len(_live_rows())
    st["window_start_epoch"] = _time.time()
    # Never carry prior-session consec_worsen (false Daemon HALT on first ROLLBACK).
    st["consec_worsen"] = 0
    save_daemon_state(st)
    DAEMON_PID_PATH = AG / "data" / "wobimm4x2_prot_rd_daemon.pid"
    DAEMON_PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    _daemon_log(
        f"DAEMON_WATCH_GO_START base_n={st['base_n']} target={target_trades} "
        f"max_min={max_minutes} telemetry={resolve_live_trade_path()}"
    )
    if notify_discord:
        notify_daemon_event(
            "[START] Go LIVE Auto-R&D watch",
            f"telemetry=`{resolve_live_trade_path()}` target=`{target_trades}` "
            f"max_min=`{max_minutes}` cycle=`{load_params().get('cycle_id')}`",
            color=0x2ECC71,
        )

    while True:
        go_txt = GO_FLAG.read_text(encoding="utf-8") if GO_FLAG.exists() else ""
        if "status=STOPPED" in go_txt:
            new = max(1, len(_live_rows()) - int(st.get("base_n") or 0))
            _daemon_log(f"GO_STOPPED → final evaluate n={new}")
            run_session_evaluate_and_tune(
                session_n=new,
                notify_why=f"GO_STOPPED:{read_go_stop_reason()}",
                notify_discord=notify_discord,
            )
            st["halted"] = True
            st["halt_reason"] = read_go_stop_reason() or "GO_STOPPED"
            save_daemon_state(st)
            return 0

        if not live_process_alive():
            # Do not auto-restart; evaluate and halt for operator.
            new = max(1, len(_live_rows()) - int(st.get("base_n") or 0))
            _daemon_log(f"GO_LIVE_GONE → evaluate n={new}")
            run_session_evaluate_and_tune(
                session_n=new,
                notify_why="GO_LIVE_GONE",
                notify_discord=notify_discord,
            )
            write_go_flag(status="STOPPED", reason="go_live_process_gone", operator="exec_rd_watch")
            st["halted"] = True
            st["halt_reason"] = "GO_LIVE_GONE"
            save_daemon_state(st)
            return 1

        cur = len(_live_rows())
        new = cur - int(st.get("base_n") or 0)
        elapsed_min = (_time.time() - float(st.get("window_start_epoch") or _time.time())) / 60.0
        _daemon_log(f"TICK new={new}/{target_trades} elap_min={elapsed_min:.1f} ledger_n={cur}")

        if new >= target_trades or elapsed_min >= max_minutes:
            why = "TARGET_TRADES" if new >= target_trades else "MAX_MINUTES"
            n = target_trades if new >= target_trades else max(1, new)
            ev = run_session_evaluate_and_tune(
                session_n=n, notify_why=why, notify_discord=notify_discord
            )
            action = str((ev.get("result") or {}).get("action") or "")
            st["total_cycles"] = int(st.get("total_cycles") or 0) + 1
            if action in ("AUTO_EXEC_ROLLBACK", "AUTO_STOP_CONSEC_WORSEN", "AUTO_STOP_PNL_JPY"):
                st["consec_worsen"] = int(st.get("consec_worsen") or 0) + 1
            elif action in ("TUNE_APPLIED", "VERIFIED_PASS"):
                st["consec_worsen"] = 0

            # Safety may write GO=STOPPED inside auto_tune; detect and exit.
            # Halt reason must be the action / consec counter — never the LIVE start reason.
            go_txt2 = GO_FLAG.read_text(encoding="utf-8") if GO_FLAG.exists() else ""
            consec_now = int(st.get("consec_worsen") or 0)
            if "status=STOPPED" in go_txt2 or consec_now >= MAX_CONSEC_WORSEN:
                existing = read_go_stop_reason()
                if existing.startswith("AUTO_") or existing.startswith("consec_worsen"):
                    reason = existing
                elif action:
                    reason = str(action)
                else:
                    reason = f"consec_worsen_{consec_now}"
                if "status=ACTIVE" in go_txt2 or "status=STOPPED" not in go_txt2:
                    write_go_flag(status="STOPPED", reason=reason, operator="exec_rd_watch")
                elif list_go_live_prot_pids():
                    # Flag already STOPPED but Go still alive → SIGTERM backup.
                    sigterm_go_live_prot(reason=reason)
                st["halted"] = True
                st["halt_reason"] = reason
                save_daemon_state(st)
                if notify_discord:
                    notify_daemon_event(
                        f"Daemon HALT · {reason}",
                        f"action=`{action}` consec_worsen=`{consec_now}`",
                        color=0xE74C3C,
                    )
                return 0

            st["base_n"] = len(_live_rows())
            st["window_start_epoch"] = _time.time()
            save_daemon_state(st)
            _daemon_log(
                f"WINDOW_CONTINUE base_n={st['base_n']} action={action} "
                f"consec_worsen={st.get('consec_worsen')}"
            )

        _time.sleep(max(5, int(poll_sec)))


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Bounded Live Auto-R&D")
    ap.add_argument("--start", default=DEFAULT_START)
    ap.add_argument("--end", default=DEFAULT_END)
    ap.add_argument("--register-cycle0", action="store_true")
    ap.add_argument("--apply-cycle1", action="store_true")
    ap.add_argument("--apply-cycle2", action="store_true")
    ap.add_argument("--evaluate", action="store_true")
    ap.add_argument("--auto-tune-bounded", action="store_true")
    ap.add_argument("--last-n", type=int, default=DEFAULT_REVIEW_TRADES)
    ap.add_argument("--min-n", type=int, default=DEFAULT_MIN_N)
    ap.add_argument(
        "--telemetry",
        default="",
        help="Override Go trades_telemetry.jsonl path for evaluate/tune",
    )
    ap.add_argument("--baseline-payoff", type=float, default=0.2681)
    ap.add_argument("--baseline-ev", type=float, default=-2.0317)
    ap.add_argument("--baseline-resting", type=float, default=0.1667)
    ap.add_argument("--compare-only", action="store_true")
    ap.add_argument(
        "--notify-discord",
        action="store_true",
        help="Post evaluate/auto-tune result to LIVE Discord webhook",
    )
    ap.add_argument("--notify-why", default="manual", help="reason tag for Discord")
    ap.add_argument(
        "--daemon-auto-restart",
        action="store_true",
        help="Run bounded LIVE auto-R&D daemon (monitor→tune→restart)",
    )
    ap.add_argument(
        "--daemon-watch",
        action="store_true",
        help="Watch Go trades_telemetry; evaluate/tune; never auto-start LIVE",
    )
    ap.add_argument(
        "--daemon-target-trades",
        type=int,
        default=DEFAULT_REVIEW_TRADES,
        help="Review every N new LIVE trades (default 15)",
    )
    ap.add_argument(
        "--daemon-max-minutes",
        type=int,
        default=DEFAULT_REVIEW_MINUTES,
        help="Or review every M minutes (default 180 = 3h)",
    )
    ap.add_argument(
        "--daemon-max-loops",
        type=int,
        default=0,
        help="0=unbounded until hard halt",
    )
    ap.add_argument("--daemon-poll-sec", type=int, default=20)
    args = ap.parse_args(list(argv) if argv is not None else None)

    telem_override = Path(args.telemetry) if str(args.telemetry or "").strip() else None
    if telem_override is not None:
        global GO_TELEMETRY, LIVE_LEDGER
        GO_TELEMETRY = telem_override
        LIVE_LEDGER = telem_override

    if args.daemon_watch:
        return daemon_watch_go(
            target_trades=int(args.daemon_target_trades),
            max_minutes=int(args.daemon_max_minutes),
            poll_sec=int(args.daemon_poll_sec),
            notify_discord=True,
        )

    if args.daemon_auto_restart:
        return daemon_auto_restart(
            target_trades=int(args.daemon_target_trades),
            max_minutes=int(args.daemon_max_minutes),
            max_loops=int(args.daemon_max_loops),
            notify_discord=True,
        )

    start = _parse_iso(args.start)
    end = _parse_iso(args.end)
    out: Dict[str, Any] = {"ok": True}

    if args.register_cycle0:
        out["cycle0"] = register_cycle0(start=start, end=end)
    if args.apply_cycle1:
        out["cycle1"] = apply_cycle1()
    if args.apply_cycle2:
        out["cycle2"] = apply_cycle2()
    if args.compare_only:
        out["compare"] = compare_window(start=start, end=end)
    if args.evaluate and not args.auto_tune_bounded:
        out["evaluate"] = evaluate_last_n(args.last_n)
        # record evaluate row
        ev = out["evaluate"]
        row = {
            "ts_jst": datetime.now(JST).isoformat(),
            "cycle_id": load_params().get("cycle_id"),
            "status": "EVALUATE",
            "metrics": (ev or {}).get("metrics"),
            "n": (ev or {}).get("n"),
            "win_loss_features": ((ev or {}).get("metrics") or {}).get("win_loss_features"),
            "trade_source": str(resolve_live_trade_path()),
        }
        append_ledger(row)
        out["ledger"] = row
    if args.auto_tune_bounded:
        out["auto_tune"] = auto_tune_bounded(
            n=args.last_n,
            min_n=args.min_n,
            baseline_payoff=args.baseline_payoff,
            baseline_ev=args.baseline_ev,
            baseline_resting=args.baseline_resting,
        )

    if not any(
        [
            args.register_cycle0,
            args.apply_cycle1,
            args.apply_cycle2,
            args.evaluate,
            args.auto_tune_bounded,
            args.compare_only,
        ]
    ):
        out["compare"] = compare_window(start=start, end=end)
        out["params"] = load_params()

    text = json.dumps(out, ensure_ascii=False, indent=2)
    print(text)
    sha = _sha8(text)
    print(f"STDOUT_SHA256_8={sha}")
    print(f"PARAMS={PARAMS_PATH}")
    print(f"GO_TELEMETRY={resolve_live_trade_path()}")
    print(f"GO_LIVE_LOG={GO_LIVE_LOG}")
    print(f"EXEC_LEDGER={EXEC_LEDGER}")
    print(f"EXPERIMENT_LEDGER_UNTOUCHED=True")

    if args.notify_discord and (args.evaluate or args.auto_tune_bounded):
        out["discord"] = notify_discord_result(
            why=str(args.notify_why),
            result=out,
            stdout_sha8=sha,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
