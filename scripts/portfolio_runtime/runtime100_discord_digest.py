# -*- coding: utf-8 -*-
"""Hourly Discord digests for runtime100 — split LIVE vs Shadow channels.

Webhooks resolved from env / data/config/discord_webhooks.json (never hardcoded):
  LIVE:    DISCORD_LIVE_WEBHOOK_URL (alias DISCORD_TF2B_WOBI3_LIVE_WEBHOOK_URL)
  Shadow:  AGY_RESEARCH_DISCORD_WEBHOOK / RUNTIME100_DISCORD_WEBHOOK /
           hourly_rd_digest_webhook in discord_webhooks.json

Usage:
  python -u scripts/portfolio_runtime/runtime100_discord_digest.py --channel all --dry-run
  python -u scripts/portfolio_runtime/runtime100_discord_digest.py --channel live
  python -u scripts/portfolio_runtime/runtime100_discord_digest.py --channel shadow
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

JST = timezone(timedelta(hours=9))
SHADOW_DIR = ROOT / "data" / "live" / "unified_shadow"
LIVE_DIR = ROOT / "data" / "live" / "runtime100_live"
TF_BRAIN_DIR = ROOT / "data" / "live" / "tf_runtime100_brain"
GAPCORE_ROOT = Path(os.environ.get("GAPCORE_ROOT", "/home/azureuser/gapcore-platform"))
# Go GAPCORE authoritative paths (LIVE digest only)
GO_STATE_PATH = Path(
    os.environ.get("GAPCORE_TF_STATE", "/tmp/gapcore_tf_runtime100_state.json")
)
GO_STATE_DIR = Path(
    os.environ.get(
        "GAPCORE_TF_STATE_DIR",
        "/tmp/gapcore-tf-runtime100-live",
    )
)
GO_DAILY_PNL_PATH = GO_STATE_DIR / "live-daily-pnl-TF_RUNTIME100.json"
GO_EXEC_LEDGER = Path(
    os.environ.get(
        "GAPCORE_TF_EXEC_LEDGER",
        str(GAPCORE_ROOT / "logs" / "tf-runtime100-live" / "execution-ledger.jsonl"),
    )
)
GO_PAIRED_LEDGER = Path(
    os.environ.get(
        "GAPCORE_TF_PAIRED_LEDGER",
        str(ROOT / "data" / "mm_research" / "tf_runtime100_gapcore_live" / "paired_ledger.jsonl"),
    )
)
# Paper-bridge fallback for dry-run when LIVE files absent
PAPER_STATE_DIR = Path(
    os.environ.get(
        "GAPCORE_TF_PAPER_STATE_DIR",
        "/tmp/gapcore-tf-runtime100-paper",
    )
)
PAPER_DAILY_PNL_PATH = PAPER_STATE_DIR / "live-daily-pnl-TF_RUNTIME100.json"
WEBHOOK_CFG = ROOT / "data" / "config" / "discord_webhooks.json"
ENV_FILE = ROOT / ".env"
DISCORD_CONTENT_MAX = 1900
DAILY_LOSS_CAP_JPY = -500.0
DAILY_LIMIT_JPY = 500.0
FIX_CUTOFF = datetime(2026, 12, 2, 19, 43, 0, tzinfo=JST)
LIVE_WARMUP_CUTOFF = datetime(2026, 12, 2, 22, 15, 0, tzinfo=JST)

# Alert thresholds (Shadow digest)
CYCLE_CPU_MS_WARN = 50.0
LOAD_PER_CPU_WARN = 1.5
MEM_AVAIL_PCT_WARN = 10.0
DISK_USED_PCT_WARN = 85.0
HB_STALE_SEC_WARN = 120.0

SIDS = (
    "TF_OVERHEAT_STALL_900",
    "TF_BREAKOUT_FLOW_EV_900",
    "TF_TAKER_TREND_VR20_IMB85_120",
)
LANE_B_SIDS = ("P1_MS1_CSR521", "P2_VR1_3STATE", "MS1x2_PROT_MODEL_D")
MM_INTENT_SIDS = ("MS1x2_PROT_MODEL_D",)
ALPHA_PORTFOLIO_SIDS = (
    "TF_OVERHEAT_STALL_900",
    "TF_BREAKOUT_FLOW_EV_900",
    "TF_TAKER_TREND_VR20_IMB85_120",
    "P1_MS1_CSR521",
    "P2_VR1_3STATE",
    "MS1x2_PROT_MODEL_D",
)
ALPHA_OUT = Path(
    os.environ.get(
        "ALPHA_SHADOW_OUT",
        "/home/azureuser/gapcore-platform-alpha/logs/shadow/resident",
    )
)
ALPHA_EVENTS = ALPHA_OUT / "events.jsonl"
ALPHA_PID = ALPHA_OUT / "alpha-shadow.pid"
_PNL_RE = re.compile(r"pnl=([+-]?\d+(?:\.\d+)?)bp", re.I)

def _assert_observation_lock() -> None:
    """Fail closed: digest must never arm LIVE trading."""
    wire = os.environ.get("WIRE", "NO")
    live = os.environ.get("LIVE", "OFF")
    ert = os.environ.get("ENABLE_REAL_TRADING", "false").lower()
    aal = str(os.environ.get("AUTO_APPLY_LIVE", "False")).lower()
    assert wire == "NO" and live == "OFF", f"LIVE/WIRE lock violated: LIVE={live} WIRE={wire}"
    assert ert in ("0", "false", "no", "off", ""), f"ENABLE_REAL_TRADING={ert}"
    assert aal in ("0", "false", "no", "off", ""), f"AUTO_APPLY_LIVE={aal}"


def _load_dotenv(path: Path = ENV_FILE) -> None:
    """Load KEY=VALUE from .env into os.environ if not already set (no overwrite)."""
    if not path.exists():
        return
    try:
        for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip("'").strip('"')
            if k and k not in os.environ:
                os.environ[k] = v
    except Exception:
        pass


def _now_jst() -> datetime:
    return datetime.now(JST)


def _read_json(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _parse_ts(ts_s: Any) -> Optional[datetime]:
    if ts_s is None or ts_s == "":
        return None
    try:
        if isinstance(ts_s, (int, float)):
            return datetime.fromtimestamp(float(ts_s), tz=JST)
        dt = datetime.fromisoformat(str(ts_s).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=JST)
        else:
            dt = dt.astimezone(JST)
        return dt
    except Exception:
        return None


def _systemctl_is_active(unit: str) -> str:
    try:
        r = subprocess.run(
            ["systemctl", "is-active", unit],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return (r.stdout or r.stderr or "unknown").strip() or "unknown"
    except Exception as exc:
        return f"error:{exc}"


def _systemctl_env(unit: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        r = subprocess.run(
            ["systemctl", "show", unit, "-p", "Environment", "--value"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        raw = (r.stdout or "").strip()
        for tok in raw.split():
            if "=" not in tok:
                continue
            k, v = tok.split("=", 1)
            out[k] = v
    except Exception:
        pass
    return out


def _mask_webhook(url: str) -> str:
    if not url:
        return "(unset)"
    return re.sub(
        r"(https://discord(?:app)?\.com/api/webhooks/\d+/)[A-Za-z0-9_-]+",
        r"\1***MASKED***",
        url,
    )


def resolve_live_webhook_url() -> Optional[str]:
    for key in (
        "RUNTIME100_LIVE_DISCORD_WEBHOOK",
        "DISCORD_LIVE_WEBHOOK_URL",
        "DISCORD_TF2B_WOBI3_LIVE_WEBHOOK_URL",
    ):
        v = os.environ.get(key, "").strip()
        if v:
            return v
    return None


# 運用成績_1時間 (SHADOW/DRYRUN hourly digest). Never RESEARCH/WATCH/PROMOTE/LIVE.
ALLOWED_HOURLY_OPS_WEBHOOK_ID = "1570667394093809694"


def resolve_shadow_webhook_url() -> Optional[str]:
    """Resolve HOURLY ops digest webhook only (not agent RESEARCH)."""
    for key in (
        "RUNTIME100_DISCORD_WEBHOOK",
        "AGY_RUNTIME100_DISCORD_WEBHOOK",
        "DISCORD_WEBHOOK_HOURLY",
        "AGY_HOURLY_OPS_DISCORD_WEBHOOK",
    ):
        v = os.environ.get(key, "").strip()
        if v:
            return v
    if WEBHOOK_CFG.exists():
        try:
            cfg = json.loads(WEBHOOK_CFG.read_text(encoding="utf-8"))
            ch = cfg.get("channels") if isinstance(cfg.get("channels"), dict) else {}
            for k in (
                "hourly_ops",
                "hourly_ops_webhook",
                "shadow_hourly_webhook",
                "unified_hourly_ops_webhook",
            ):
                v = str(ch.get(k) or cfg.get(k) or "").strip()
                if v:
                    return v
            # legacy fallback only if id matches HOURLY ops channel
            for k in ("default_research_webhook", "agy_research_webhook"):
                v = str(cfg.get(k) or "").strip()
                if v and _webhook_id(v) == ALLOWED_HOURLY_OPS_WEBHOOK_ID:
                    return v
        except Exception:
            pass
    return None


def _webhook_id(url: str) -> str:
    try:
        return url.rstrip("/").split("/")[-2]
    except Exception:
        return ""


def _clip_discord(text: str, limit: int = DISCORD_CONTENT_MAX) -> str:
    """Hard cap Discord content (limit ≤1900; Discord hard max is 2000)."""
    if len(text) <= limit:
        return text
    marker = "\n…(truncated)"
    keep = max(0, limit - len(marker))
    return text[:keep] + marker


def send_discord(content: str, webhook_url: str) -> Tuple[bool, str]:
    content = _clip_discord(content)
    payload = json.dumps({"content": content}).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": "agy-runtime100-digest/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return True, f"http={resp.status}"
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        return False, f"HTTPError={exc.code} {body}"
    except Exception as exc:
        return False, f"{type(exc).__name__}:{exc}"


def _venue_snapshot() -> Dict[str, Any]:
    out = {"collateral_jpy": None, "net_btc": None, "active_orders": None, "err": None}
    try:
        os.environ.setdefault("ENABLE_REAL_TRADING", "false")
        from core.bitflyer_client import BitFlyerClient

        c = BitFlyerClient(enable_real_trading=False)
        col = c.get_collateral() or {}
        pos = c.get_positions("FX_BTC_JPY") or []
        orders = c.get_child_orders(product_code="FX_BTC_JPY", child_order_state="ACTIVE") or []
        net = 0.0
        for p in pos:
            sz = float(p.get("size") or 0.0)
            side = str(p.get("side") or "").upper()
            net += sz if side == "BUY" else -sz
        out["collateral_jpy"] = float(col.get("collateral") or 0.0)
        out["net_btc"] = float(net)
        out["active_orders"] = len(orders)
    except Exception as exc:
        out["err"] = f"{type(exc).__name__}:{exc}"
    return out


def _pnl_bp(side: str, entry: float, exit_px: float) -> Optional[float]:
    if not entry or not exit_px or entry <= 0 or exit_px <= 0:
        return None
    # Reject test/garbage prices (real FX_BTC_JPY mid is ~1e6–1e7 JPY)
    if entry < 100_000 or exit_px < 100_000:
        return None
    if side == "BUY":
        bp = (exit_px - entry) / entry * 1e4
    else:
        bp = (entry - exit_px) / entry * 1e4
    # Sanity clamp: single-trade |bp| > 500 is not a real maker/taker tip fill
    if abs(bp) > 500:
        return None
    return bp


def _window_bounds(now: Optional[datetime] = None) -> Dict[str, datetime]:
    now = now or _now_jst()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return {
        "1h": now - timedelta(hours=1),
        "24h": now - timedelta(hours=24),
        "1M": month_start,
        "now": now,
    }


def _empty_window_bp() -> Dict[str, Any]:
    return {
        "pnl_bp": None,
        "n": 0,
        "has_data": False,
        "by_sid_pnl": {},
        "by_sid_n": {},
    }


def _fmt_bp(v: Optional[float], *, has_data: bool) -> str:
    if not has_data or v is None:
        return "--"
    return f"{v:+.1f}bp"


def _fmt_jpy(v: Optional[float], *, has_data: bool) -> str:
    if not has_data or v is None:
        return "--"
    return f"{v:+.1f}JPY"


def _triple_bp(windows: Dict[str, Dict[str, Any]], key: str = "pnl_bp") -> str:
    parts = []
    for w in ("1h", "24h", "1M"):
        slot = windows.get(w) or _empty_window_bp()
        parts.append(f"{w} {_fmt_bp(slot.get(key), has_data=bool(slot.get('has_data')))}")
    return " | ".join(parts)


def _triple_jpy(windows: Dict[str, Dict[str, Any]], key: str = "pnl_jpy") -> str:
    parts = []
    for w in ("1h", "24h", "1M"):
        slot = windows.get(w) or _empty_window_bp()
        parts.append(f"{w} {_fmt_jpy(slot.get(key), has_data=bool(slot.get('has_data')))}")
    return " | ".join(parts)


def _sid_triple_bp(
    windows: Dict[str, Dict[str, Any]], sid: str
) -> str:
    parts = []
    for w in ("1h", "24h", "1M"):
        slot = windows.get(w) or _empty_window_bp()
        by = slot.get("by_sid_pnl") or {}
        if bool(slot.get("has_data")):
            v = float(by.get(sid, 0.0))
            parts.append(f"{w} {v:+.1f}bp")
        else:
            parts.append(f"{w} --")
    return " | ".join(parts)


def analyze_intents(
    path: Path,
    *,
    since: datetime,
    until: Optional[datetime] = None,
    sids: Sequence[str] = SIDS,
) -> Dict[str, Any]:
    until = until or _now_jst()
    sid_set = tuple(sids)
    rows: List[Dict[str, Any]] = []
    if path.exists():
        with path.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                ts = _parse_ts(r.get("ts_jst"))
                if ts is None or ts < since or ts > until:
                    continue
                rows.append(r)

    open_ep: Dict[str, Dict[str, Any]] = {}
    completed: List[Dict[str, Any]] = []
    entries = 0
    holds = 0
    for r in rows:
        ts = _parse_ts(r["ts_jst"])
        if ts is None:
            continue
        tsf = ts.timestamp()
        for it in r.get("intents") or []:
            reason = it.get("reason") or ""
            if reason == "ENTRY_QUOTE":
                entries += 1
            if reason == "HOLD":
                holds += 1
        ps = r.get("per_strategy") or {}
        for sid in sid_set:
            v = float(ps.get(sid) or 0.0)
            if abs(v) > 5e-4:
                if sid not in open_ep:
                    side = "BUY" if v > 0 else "SELL"
                    px = None
                    for it in r.get("intents") or []:
                        if it.get("strategy_id") == sid:
                            if it.get("side"):
                                side = it.get("side")
                            if it.get("limit_price") is not None:
                                px = it.get("limit_price")
                    open_ep[sid] = {
                        "sid": sid,
                        "entry_ts": tsf,
                        "entry_jst": r["ts_jst"],
                        "side": side,
                        "entry_px": px,
                        "signed": v,
                    }
                else:
                    for it in r.get("intents") or []:
                        if it.get("strategy_id") == sid and it.get("limit_price") is not None:
                            open_ep[sid]["last_px"] = it.get("limit_price")
            elif sid in open_ep:
                ep = open_ep.pop(sid)
                exr = None
                exit_px = None
                for it in r.get("intents") or []:
                    if it.get("strategy_id") == sid and str(it.get("reason", "")).startswith(
                        "EXIT"
                    ):
                        exr = it.get("reason")
                        exit_px = it.get("limit_price")
                e_px = ep.get("entry_px") or ep.get("last_px")
                x_px = exit_px or ep.get("last_px")
                pnl = _pnl_bp(ep["side"], float(e_px or 0), float(x_px or 0))
                completed.append(
                    {
                        **ep,
                        "exit_ts": tsf,
                        "exit_jst": r["ts_jst"],
                        "hold_s": tsf - ep["entry_ts"],
                        "exit_reason": exr,
                        "pnl_bp": pnl,
                    }
                )

    now = until.timestamp()
    active: List[Dict[str, Any]] = []
    for sid, ep in open_ep.items():
        e_px = ep.get("entry_px") or ep.get("last_px")
        x_px = ep.get("last_px")
        pnl = (
            _pnl_bp(ep["side"], float(e_px or 0), float(x_px or 0))
            if e_px and x_px
            else None
        )
        active.append({**ep, "hold_s": now - ep["entry_ts"], "pnl_bp": pnl, "status": "OPEN"})

    pnls = [c["pnl_bp"] for c in completed if c.get("pnl_bp") is not None]
    wins = sum(1 for x in pnls if x > 0)
    n = len(completed)
    by_sid_pnl: Dict[str, float] = defaultdict(float)
    by_sid_n: Dict[str, int] = defaultdict(int)
    for c in completed:
        by_sid_n[c["sid"]] += 1
        if c.get("pnl_bp") is not None:
            by_sid_pnl[c["sid"]] += float(c["pnl_bp"])
    return {
        "rows": len(rows),
        "entries": entries,
        "holds": holds,
        "completed": completed,
        "active": active,
        "n": n,
        "wr_pct": (100.0 * wins / n) if n else None,
        "pnl_bp_sum": sum(pnls) if pnls else 0.0,
        "by_sid": dict(Counter(c["sid"] for c in completed)),
        "by_sid_pnl": dict(by_sid_pnl),
        "by_sid_n": dict(by_sid_n),
        "exit_reasons": dict(Counter(c.get("exit_reason") or "UNKNOWN" for c in completed)),
        "has_data": path.exists(),
    }


def analyze_intents_windows(
    path: Path,
    *,
    now: Optional[datetime] = None,
    sids: Sequence[str] = SIDS,
    lookback_h: float = 6.0,
) -> Dict[str, Dict[str, Any]]:
    """Single-pass TF/intent PnL into 1h / 24h / 1M buckets (by exit time)."""
    bounds = _window_bounds(now)
    now_dt = bounds["now"]
    scan_since = bounds["1M"] - timedelta(hours=lookback_h)
    # Track from lookback so positions open before 1M still close cleanly into windows.
    raw = analyze_intents(path, since=scan_since, until=now_dt, sids=sids)
    out: Dict[str, Dict[str, Any]] = {
        w: {
            "pnl_bp": 0.0,
            "n": 0,
            "has_data": bool(raw.get("has_data")),
            "by_sid_pnl": defaultdict(float),
            "by_sid_n": defaultdict(int),
            "completed": [],
            "wr_pct": None,
            "entries": 0,
            "active": raw.get("active") if w == "1h" else [],
        }
        for w in ("1h", "24h", "1M")
    }
    if not raw.get("has_data"):
        return {w: _empty_window_bp() for w in ("1h", "24h", "1M")} | {
            "meta": {"active": [], "path": str(path)}
        }

    for c in raw.get("completed") or []:
        exit_ts = _parse_ts(c.get("exit_jst"))
        if exit_ts is None:
            continue
        pnl = c.get("pnl_bp")
        for w, since in (("1h", bounds["1h"]), ("24h", bounds["24h"]), ("1M", bounds["1M"])):
            if exit_ts < since or exit_ts > now_dt:
                continue
            slot = out[w]
            slot["n"] += 1
            slot["completed"].append(c)
            slot["by_sid_n"][c["sid"]] += 1
            if pnl is not None:
                slot["pnl_bp"] += float(pnl)
                slot["by_sid_pnl"][c["sid"]] += float(pnl)

    # entries in 1h: recount from completed entry_ts within 1h (approx) + raw active
    entries_1h = 0
    for c in raw.get("completed") or []:
        entry_ts = _parse_ts(c.get("entry_jst"))
        if entry_ts is not None and entry_ts >= bounds["1h"] and entry_ts <= now_dt:
            entries_1h += 1
    out["1h"]["entries"] = entries_1h
    out["1h"]["active"] = raw.get("active") or []

    for w in ("1h", "24h", "1M"):
        slot = out[w]
        pnls = [
            c["pnl_bp"] for c in slot["completed"] if c.get("pnl_bp") is not None
        ]
        wins = sum(1 for x in pnls if x > 0)
        n = len(slot["completed"])
        slot["wr_pct"] = (100.0 * wins / n) if n else None
        slot["by_sid_pnl"] = dict(slot["by_sid_pnl"])
        slot["by_sid_n"] = dict(slot["by_sid_n"])
    out["meta"] = {"active": out["1h"].get("active") or [], "path": str(path)}
    return out


def analyze_lane_b(
    *, since: Optional[datetime] = None, until: Optional[datetime] = None
) -> Dict[str, Any]:
    """Aggregate Lane B metrics from heartbeat + lane_b_intents.jsonl actions."""
    until = until or _now_jst()
    since = since or datetime(1970, 1, 1, tzinfo=JST)
    hb = _read_json(SHADOW_DIR / "heartbeat.json")
    hb_lb = dict(hb.get("lane_b") or {})
    path = SHADOW_DIR / "lane_b_intents.jsonl"

    by_sid_n: Dict[str, int] = defaultdict(int)
    by_sid_pnl: Dict[str, float] = defaultdict(float)
    entries = 0
    exits = 0
    quotes = 0
    repegs = 0
    taker = 0
    blocked = 0
    pnl_sum = 0.0
    first_ts: Optional[datetime] = None
    last_ts: Optional[datetime] = None
    last_metrics: Dict[str, Any] = {}

    if path.exists():
        with path.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                ts = _parse_ts(r.get("ts_jst"))
                if ts is None or ts < since or ts > until:
                    continue
                if first_ts is None or ts < first_ts:
                    first_ts = ts
                if last_ts is None or ts > last_ts:
                    last_ts = ts
                m = r.get("metrics") or {}
                if m:
                    last_metrics = m
                for it in r.get("intents") or []:
                    quotes += 1
                    if it.get("repeg_flag") or str(it.get("order_style") or "") == "MAKER_REPEG":
                        repegs += 1
                    style = str(it.get("order_style") or "")
                    if "TAKER" in style.upper() or "CROSS" in style.upper():
                        taker += 1
                for a in r.get("actions") or []:
                    a = str(a)
                    if ":BLOCK:" in a or a.endswith(":would_cross"):
                        blocked += 1
                    parts = a.split(":")
                    sid = parts[1] if len(parts) > 1 else ""
                    if "FILL_ENTRY" in a:
                        entries += 1
                        if sid in LANE_B_SIDS:
                            by_sid_n[sid] += 1
                    if "FILL_EXIT" in a:
                        exits += 1
                        m_pnl = _PNL_RE.search(a)
                        if m_pnl:
                            bp = float(m_pnl.group(1))
                            pnl_sum += bp
                            if sid in LANE_B_SIDS:
                                by_sid_pnl[sid] += bp

    # Cumulative (epoch/since Lane B birth): prefer live heartbeat counters.
    cum_mode = since.year <= 1970
    if cum_mode and hb_lb:
        entries = int(hb_lb.get("lane_b_entries") or entries)
        exits = int(hb_lb.get("lane_b_maker_exits") or exits)
        quotes = int(hb_lb.get("lane_b_quotes") or quotes)
        repegs = int(hb_lb.get("lane_b_repeg_count") or repegs)
        taker = int(hb_lb.get("lane_b_taker_orders") or taker)
        blocked = int(hb_lb.get("lane_b_blocked_cross") or blocked)
        pnl_sum = float(hb_lb.get("lane_b_net_pnl_bp") or pnl_sum)
    net_btc = float(
        hb_lb.get("lane_b_net_btc")
        if hb_lb.get("lane_b_net_btc") is not None
        else (last_metrics.get("lane_b_net_btc") if last_metrics else 0.0)
        or 0.0
    )
    aal = bool(hb_lb.get("AUTO_APPLY_LIVE_LANE_B", False))

    short = {
        "P1_MS1_CSR521": "P1_MS1",
        "P2_VR1_3STATE": "P2_VR1",
        "MS1x2_PROT_MODEL_D": "MS1x2_MODEL_D",
        "MS1_D2xS10_PROT": "MS1_D2xS10",
    }
    strat_parts = []
    for sid in LANE_B_SIDS:
        strat_parts.append(
            f"{short.get(sid, sid)}(N={by_sid_n.get(sid, 0)}, {by_sid_pnl.get(sid, 0.0):+.1f}bp)"
        )

    return {
        "quotes": quotes,
        "entries": entries,
        "maker_exits": exits,
        "repeg": repegs,
        "taker": taker,
        "blocked_cross": blocked,
        "net_btc": net_btc,
        "pnl_bp": float(pnl_sum),
        "AUTO_APPLY_LIVE_LANE_B": aal,
        "by_sid_n": dict(by_sid_n),
        "by_sid_pnl": dict(by_sid_pnl),
        "strat_line": " / ".join(strat_parts),
        "first_ts": first_ts.isoformat() if first_ts else None,
        "last_ts": last_ts.isoformat() if last_ts else None,
        "hb": hb_lb,
        "has_data": path.exists() or bool(hb_lb),
    }


def analyze_lane_b_windows(
    *, now: Optional[datetime] = None
) -> Dict[str, Dict[str, Any]]:
    """Lane B PnL windows from lane_b_intents (single file scan)."""
    bounds = _window_bounds(now)
    now_dt = bounds["now"]
    path = SHADOW_DIR / "lane_b_intents.jsonl"
    out: Dict[str, Dict[str, Any]] = {
        w: {
            "pnl_bp": 0.0,
            "n": 0,
            "has_data": path.exists(),
            "by_sid_pnl": defaultdict(float),
            "by_sid_n": defaultdict(int),
            "entries": 0,
            "maker_exits": 0,
            "taker": 0,
            "quotes": 0,
            "repeg": 0,
        }
        for w in ("1h", "24h", "1M")
    }
    if not path.exists():
        # Fall back to cumulative heartbeat for 1M only display elsewhere
        return {w: _empty_window_bp() for w in ("1h", "24h", "1M")}

    with path.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            ts = _parse_ts(r.get("ts_jst"))
            if ts is None or ts < bounds["1M"] or ts > now_dt:
                continue
            for w, since in (("1h", bounds["1h"]), ("24h", bounds["24h"]), ("1M", bounds["1M"])):
                if ts < since:
                    continue
                slot = out[w]
                for it in r.get("intents") or []:
                    slot["quotes"] += 1
                    if it.get("repeg_flag") or str(it.get("order_style") or "") == "MAKER_REPEG":
                        slot["repeg"] += 1
                    style = str(it.get("order_style") or "")
                    if "TAKER" in style.upper() or "CROSS" in style.upper():
                        slot["taker"] += 1
                for a in r.get("actions") or []:
                    a = str(a)
                    parts = a.split(":")
                    sid = parts[1] if len(parts) > 1 else ""
                    if "FILL_ENTRY" in a:
                        slot["entries"] += 1
                        if sid in LANE_B_SIDS:
                            slot["by_sid_n"][sid] += 1
                    if "FILL_EXIT" in a:
                        slot["maker_exits"] += 1
                        m_pnl = _PNL_RE.search(a)
                        if m_pnl:
                            bp = float(m_pnl.group(1))
                            slot["pnl_bp"] += bp
                            slot["n"] += 1
                            if sid in LANE_B_SIDS:
                                slot["by_sid_pnl"][sid] += bp

    for w in ("1h", "24h", "1M"):
        out[w]["by_sid_pnl"] = dict(out[w]["by_sid_pnl"])
        out[w]["by_sid_n"] = dict(out[w]["by_sid_n"])
        out[w]["has_data"] = True
    return out


def _pid_alive(pid_path: Path) -> Tuple[bool, Optional[int]]:
    if not pid_path.exists():
        return False, None
    try:
        pid = int(pid_path.read_text(encoding="utf-8").strip().split()[0])
    except Exception:
        return False, None
    try:
        os.kill(pid, 0)
        return True, pid
    except OSError:
        return False, pid


def analyze_alpha_windows(
    *, now: Optional[datetime] = None, events_path: Optional[Path] = None
) -> Dict[str, Any]:
    """Alpha SHADOW virtual PnL (JPY) for 1h / 24h / 1M from events.jsonl (+.1 if needed)."""
    bounds = _window_bounds(now)
    now_dt = bounds["now"]
    primary = events_path or ALPHA_EVENTS
    paths: List[Path] = []
    if primary.exists():
        paths.append(primary)
    rotated = Path(str(primary) + ".1")
    if rotated.exists():
        paths.append(rotated)

    alive, pid = _pid_alive(ALPHA_PID)
    out_windows: Dict[str, Dict[str, Any]] = {
        w: {
            "pnl_jpy": 0.0,
            "n": 0,
            "has_data": bool(paths),
            "by_sid_pnl": defaultdict(float),
            "by_sid_n": defaultdict(int),
            "halted": 0,
            "errors": 0,
            "ticks": 0,
        }
        for w in ("1h", "24h", "1M")
    }
    if not paths:
        empty = {w: {**_empty_window_bp(), "pnl_jpy": None} for w in ("1h", "24h", "1M")}
        return {
            "windows": empty,
            "alive": alive,
            "pid": pid,
            "ticks_1h": 0,
            "halted": 0,
            "errors": 0,
            "has_data": False,
        }

    prev_gross: Dict[Tuple[str, str], float] = defaultdict(float)
    prev_fees: Dict[Tuple[str, str], float] = defaultdict(float)
    baseline_known: set = set()
    sessions_anchored: set = set()
    session_id = ""
    last_ts: Optional[datetime] = None
    ticks_1h = 0
    halted = 0
    errors = 0

    # Oldest-first so baselines apply correctly across rotation.
    for path in reversed(paths):
        with path.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except Exception:
                    continue
                name = str(ev.get("event") or "")
                ts = _parse_ts(ev.get("ts") or ev.get("board_time"))
                if ts is not None:
                    last_ts = ts

                if name == "session_start":
                    sid_val = str(ev.get("session_id") or "")
                    if sid_val:
                        session_id = sid_val
                        sessions_anchored.add(sid_val)
                        for k in [k for k in prev_gross if k[0] == sid_val]:
                            prev_gross[k] = 0.0
                            baseline_known.discard(k)
                        for k in [k for k in prev_fees if k[0] == sid_val]:
                            prev_fees[k] = 0.0
                        baselines = ev.get("pnl_baselines") or {}
                        if isinstance(baselines, dict):
                            for strat, raw in baselines.items():
                                try:
                                    prev_gross[(sid_val, str(strat))] = float(
                                        (raw or {}).get("realized_pnl_jpy")
                                        if isinstance(raw, dict)
                                        else raw
                                        or 0.0
                                    )
                                    baseline_known.add((sid_val, str(strat)))
                                except (TypeError, ValueError):
                                    pass
                    continue

                if name in ("orders_halted", "live_guard_block"):
                    if ts is not None and ts >= bounds["1h"]:
                        halted += 1
                    continue
                if name in ("on_board_error", "alpha_shadow_fatal", "exec_tail_fatal"):
                    if ts is not None and ts >= bounds["1h"]:
                        errors += 1
                    continue

                if name == "board_tick":
                    if ts is not None and ts >= bounds["1h"]:
                        ticks_1h += 1
                        out_windows["1h"]["ticks"] += 1
                    continue

                if name != "virtual_fill":
                    continue
                if ev.get("applied") is False:
                    continue

                sid = str(ev.get("strategy_id") or "UNKNOWN")
                ev_sess = str(ev.get("session_id") or session_id or "")
                has_explicit_sid = bool(ev.get("strategy_id"))
                counter_key = (ev_sess, sid if has_explicit_sid else "__legacy_shared__")

                raw_gross = ev.get("realized_pnl_jpy_virtual")
                cur_gross = None
                if raw_gross is not None:
                    try:
                        cur_gross = float(raw_gross)
                    except (TypeError, ValueError):
                        cur_gross = None

                if counter_key not in baseline_known and ev_sess not in sessions_anchored:
                    if cur_gross is not None:
                        prev_gross[counter_key] = cur_gross
                    raw_cum_fees = ev.get("fees_jpy_virtual")
                    if raw_cum_fees is not None:
                        try:
                            prev_fees[counter_key] = float(raw_cum_fees)
                        except (TypeError, ValueError):
                            pass
                    baseline_known.add(counter_key)
                    continue

                delta_gross = 0.0
                if cur_gross is not None:
                    delta_gross = cur_gross - prev_gross[counter_key]
                    prev_gross[counter_key] = cur_gross
                baseline_known.add(counter_key)

                delta_fee = 0.0
                raw_fee = ev.get("fee_jpy")
                raw_cum_fees = ev.get("fees_jpy_virtual")
                if raw_fee is not None:
                    try:
                        delta_fee = float(raw_fee)
                        if raw_cum_fees is not None:
                            prev_fees[counter_key] = float(raw_cum_fees)
                        else:
                            prev_fees[counter_key] += delta_fee
                    except (TypeError, ValueError):
                        pass
                elif raw_cum_fees is not None:
                    try:
                        cur_fees = float(raw_cum_fees)
                        delta_fee = cur_fees - prev_fees[counter_key]
                        prev_fees[counter_key] = cur_fees
                    except (TypeError, ValueError):
                        pass

                delta_net = delta_gross - delta_fee
                if ts is None:
                    continue
                for w, since in (("1h", bounds["1h"]), ("24h", bounds["24h"]), ("1M", bounds["1M"])):
                    if ts < since or ts > now_dt:
                        continue
                    slot = out_windows[w]
                    slot["pnl_jpy"] += delta_net
                    slot["n"] += 1
                    slot["by_sid_pnl"][sid] += delta_net
                    slot["by_sid_n"][sid] += 1

    for w in ("1h", "24h", "1M"):
        out_windows[w]["by_sid_pnl"] = dict(out_windows[w]["by_sid_pnl"])
        out_windows[w]["by_sid_n"] = dict(out_windows[w]["by_sid_n"])
        out_windows[w]["halted"] = halted if w == "1h" else out_windows[w].get("halted", 0)
        out_windows[w]["errors"] = errors if w == "1h" else out_windows[w].get("errors", 0)

    return {
        "windows": out_windows,
        "alive": alive,
        "pid": pid,
        "ticks_1h": ticks_1h,
        "halted": halted,
        "errors": errors,
        "has_data": True,
        "last_ts": last_ts.isoformat() if last_ts else None,
    }


def analyze_live_bp_windows(
    *, now: Optional[datetime] = None
) -> Dict[str, Dict[str, Any]]:
    """LIVE paired-ledger bp windows (absent → has_data=False → '--')."""
    bounds = _window_bounds(now)
    now_dt = bounds["now"]
    path = GO_PAIRED_LEDGER
    out: Dict[str, Dict[str, Any]] = {
        w: {
            "pnl_bp": 0.0,
            "pnl_jpy": 0.0,
            "n": 0,
            "has_data": path.exists(),
            "by_sid_pnl": {},
            "by_sid_n": {},
        }
        for w in ("1h", "24h", "1M")
    }
    if not path.exists():
        return {w: _empty_window_bp() for w in ("1h", "24h", "1M")}

    with path.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            ts = _parse_ts(r.get("ts") or r.get("exit_ts") or r.get("ts_jst"))
            if ts is None or ts < bounds["1M"] or ts > now_dt:
                continue
            bp = r.get("pnl_bp")
            jpy = r.get("pnl_jpy")
            try:
                bp_f = float(bp) if bp is not None else 0.0
            except (TypeError, ValueError):
                bp_f = 0.0
            try:
                jpy_f = float(jpy) if jpy is not None else 0.0
            except (TypeError, ValueError):
                jpy_f = 0.0
            for w, since in (("1h", bounds["1h"]), ("24h", bounds["24h"]), ("1M", bounds["1M"])):
                if ts < since:
                    continue
                out[w]["pnl_bp"] += bp_f
                out[w]["pnl_jpy"] += jpy_f
                out[w]["n"] += 1
                out[w]["has_data"] = True
    return out


def analyze_live_trades(*, since: datetime, until: Optional[datetime] = None) -> Dict[str, Any]:
    until = until or _now_jst()
    path = LIVE_DIR / "trades.jsonl"
    rows: List[Dict[str, Any]] = []
    total_n = 0
    if path.exists():
        with path.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                if not line.strip():
                    continue
                total_n += 1
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                ts = _parse_ts(r.get("ts") or r.get("ts_jst"))
                if ts is None or ts < since or ts > until:
                    continue
                rows.append({**r, "_ts": ts})

    open_leg: Optional[Dict[str, Any]] = None
    completed: List[Dict[str, Any]] = []
    for r in rows:
        side = str(r.get("side") or "").upper()
        size = float(r.get("size") or 0.0)
        ts: datetime = r["_ts"]
        if open_leg is None:
            open_leg = {"side": side, "size": size, "entry_ts": ts, "row": r}
            continue
        if side != open_leg["side"]:
            completed.append(
                {
                    "entry_jst": open_leg["entry_ts"].isoformat(),
                    "exit_jst": ts.isoformat(),
                    "side": open_leg["side"],
                    "size": open_leg["size"],
                    "hold_s": (ts - open_leg["entry_ts"]).total_seconds(),
                    "reason_entry": (open_leg["row"].get("reason") or ""),
                    "reason_exit": r.get("reason") or "",
                    "pnl_bp": None,
                    "pnl_jpy": None,
                }
            )
            open_leg = None
        else:
            open_leg["size"] = float(open_leg["size"]) + size

    orders_path = LIVE_DIR / "orders.jsonl"
    orders_n = 0
    if orders_path.exists():
        try:
            orders_n = sum(1 for _ in orders_path.open("r", encoding="utf-8") if _.strip())
        except Exception:
            orders_n = 0

    return {
        "total_trades_file_n": total_n,
        "window_n": len(rows),
        "completed_n": len(completed),
        "open": open_leg,
        "fills": rows,
        "orders_n": orders_n,
        "completed": completed,
    }


def _fmt_svc(name: str, active: str) -> str:
    if active == "active":
        return f"{name}=ACTIVE"
    if name == "LIVE" and active in ("inactive", "failed"):
        return f"{name}=STOPPED/SAFE_LOCK"
    return f"{name}={active.upper()}"


def _fmt_hold_s(s: float) -> str:
    if s >= 3600:
        return f"{s / 3600:.1f}h"
    if s >= 60:
        return f"{s / 60:.1f}m"
    return f"{s:.0f}s"


def _fmt_ts_jst(ts_s: Any) -> str:
    dt = _parse_ts(ts_s)
    if dt is None:
        return "??:??:?? JST"
    return dt.strftime("%H:%M:%S JST")


def _fmt_trade(tr: Dict[str, Any], *, open_: bool = False) -> str:
    sid = str(tr.get("sid") or "")
    short = sid.replace("TF_", "").replace("_PROT", "")
    side = tr.get("side")
    hold = _fmt_hold_s(float(tr.get("hold_s") or 0))
    pnl = tr.get("pnl_bp")
    pnl_s = "n/a" if pnl is None else f"{pnl:+.1f}bp"
    if open_:
        ts = _fmt_ts_jst(tr.get("entry_jst"))
        return f"{ts} {short} {side} OPEN {hold} mark={pnl_s}"
    ts = _fmt_ts_jst(tr.get("exit_jst") or tr.get("entry_jst"))
    reason = str(tr.get("exit_reason") or "").replace("EXIT_", "")
    return f"{ts} {short} {side} {hold} {reason} {pnl_s}"


def _read_jsonl_tail(path: Path, *, max_rows: int = 200) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    rows: List[Dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fp:
            for line in fp:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:
                    continue
        return rows[-max_rows:]
    except Exception:
        return []


def _go_daily_pnl() -> Dict[str, Any]:
    """Authoritative DailyPnLGuard JSON (LIVE preferred, paper fallback)."""
    for path in (GO_DAILY_PNL_PATH, PAPER_DAILY_PNL_PATH):
        raw = _read_json(path)
        if raw:
            raw["_path"] = str(path)
            raw.setdefault("daily_limit_jpy", DAILY_LIMIT_JPY)
            return raw
    return {
        "jst_day": _now_jst().strftime("%Y-%m-%d"),
        "realized_jpy": 0.0,
        "halted": False,
        "daily_limit_jpy": DAILY_LIMIT_JPY,
        "_path": "missing",
    }


def _go_bridge_state() -> Dict[str, Any]:
    st = _read_json(GO_STATE_PATH)
    if st:
        st["_path"] = str(GO_STATE_PATH)
        return st
    paper_state = Path(
        os.environ.get("GAPCORE_TF_PAPER_STATE", "/tmp/gapcore_tf_runtime100_paper_state.json")
    )
    st = _read_json(paper_state)
    if st:
        st["_path"] = str(paper_state)
        st["_source"] = "paper_fallback"
        return st
    return {"_path": "missing", "target": 0, "actual": 0, "pending": 0}


def _brain_telemetry() -> Dict[str, Any]:
    """Python Warm Path heartbeat (agy-tf-brain out-dir; legacy LIVE_DIR fallback)."""
    for d in (TF_BRAIN_DIR, LIVE_DIR):
        hb = _read_json(d / "heartbeat.json")
        if hb:
            hb["_dir"] = str(d)
            return hb
    return {}


def _host_pressure() -> Dict[str, Any]:
    """Lightweight host pressure probe (no external deps)."""
    out: Dict[str, Any] = {
        "load1": None,
        "mem_avail_pct": None,
        "disk_used_pct": None,
        "ncpu": os.cpu_count() or 2,
    }
    try:
        load1, _, _ = os.getloadavg()
        out["load1"] = float(load1)
    except Exception:
        pass
    try:
        meminfo = Path("/proc/meminfo").read_text(encoding="utf-8")
        total = avail = None
        for line in meminfo.splitlines():
            if line.startswith("MemTotal:"):
                total = float(line.split()[1])
            elif line.startswith("MemAvailable:"):
                avail = float(line.split()[1])
        if total and avail is not None and total > 0:
            out["mem_avail_pct"] = 100.0 * avail / total
    except Exception:
        pass
    try:
        st = os.statvfs(str(ROOT))
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        if total > 0:
            out["disk_used_pct"] = 100.0 * (1.0 - free / total)
    except Exception:
        pass
    return out


def collect_alerts(
    *,
    feeder: str,
    shadow: str,
    alpha: Dict[str, Any],
    sh_hb: Dict[str, Any],
    lb_1h: Dict[str, Any],
    lb_cum_taker: int,
    host: Dict[str, Any],
    now: Optional[datetime] = None,
) -> List[str]:
    """Return alert bullet strings (only anomalies)."""
    now = now or _now_jst()
    alerts: List[str] = []

    if feeder != "active":
        alerts.append(f"Feeder={feeder.upper()}（非アクティブ）")
    if shadow != "active":
        alerts.append(f"Shadow={shadow.upper()}（非アクティブ）")

    alive = bool(alpha.get("alive"))
    ticks = int(alpha.get("ticks_1h") or 0)
    if not alive:
        alerts.append("Alpha=STOP(tick=0)")
    elif ticks <= 0:
        alerts.append("Alpha=RUNだが1h tick=0（途絶疑い）")

    # Lifetime ipc_gaps is dominated by process-start seq jumps — alert on
    # digest-to-digest delta (and optional gap_rate) only (FOUND ladder ①A).
    try:
        gaps_now = int(sh_hb.get("ipc_gaps") or 0)
        frames_now = int(sh_hb.get("frames") or 0)
    except (TypeError, ValueError):
        gaps_now, frames_now = 0, 0
    state_path = SHADOW_DIR / "digest_ipc_gaps_state.json"
    prev_gaps = None
    try:
        if state_path.exists():
            prev = json.loads(state_path.read_text(encoding="utf-8"))
            prev_gaps = int(prev.get("ipc_gaps") or 0)
    except Exception:
        prev_gaps = None
    try:
        state_path.write_text(
            json.dumps(
                {
                    "ipc_gaps": gaps_now,
                    "frames": frames_now,
                    "ts_jst": sh_hb.get("ts_jst"),
                    "updated_at": now.isoformat(),
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    except Exception:
        pass
    if prev_gaps is not None:
        delta = gaps_now - prev_gaps
        if delta < 0:
            # Process restart reset the counter — not an alert by itself.
            delta = 0
        if delta > 0:
            alerts.append(f"ipc_gaps_delta={delta}（digest間）")
        if frames_now > 0 and gaps_now / max(frames_now, 1) >= 0.25 and delta > 0:
            alerts.append(
                f"ipc_gap_rate={gaps_now / frames_now:.2f}（lifetime; delta>0時のみ）"
            )

    cycle = sh_hb.get("cycle_cpu_ms")
    try:
        if cycle is not None and float(cycle) >= CYCLE_CPU_MS_WARN:
            alerts.append(f"cycle_cpu_ms={float(cycle):.2f}（≥{CYCLE_CPU_MS_WARN:.0f}）")
    except (TypeError, ValueError):
        pass

    hb_ts = _parse_ts(sh_hb.get("ts_jst"))
    if hb_ts is not None:
        age = (now - hb_ts).total_seconds()
        if age > HB_STALE_SEC_WARN:
            alerts.append(f"Shadow heartbeat stale={age:.0f}s")
    elif sh_hb:
        pass
    else:
        alerts.append("Shadow heartbeat 欠損")

    if sh_hb.get("err"):
        alerts.append(f"Shadow err={sh_hb.get('err')}")

    ncpu = float(host.get("ncpu") or 2)
    load1 = host.get("load1")
    if load1 is not None and ncpu > 0 and float(load1) / ncpu >= LOAD_PER_CPU_WARN:
        alerts.append(f"load1={float(load1):.2f}（/{ncpu:.0f}CPU）")

    mem_avail = host.get("mem_avail_pct")
    if mem_avail is not None and float(mem_avail) <= MEM_AVAIL_PCT_WARN:
        alerts.append(f"mem_avail={float(mem_avail):.1f}%")

    disk_used = host.get("disk_used_pct")
    if disk_used is not None and float(disk_used) >= DISK_USED_PCT_WARN:
        alerts.append(f"disk_used={float(disk_used):.1f}%")

    taker_1h = int((lb_1h or {}).get("taker") or 0)
    if taker_1h > 0:
        alerts.append(f"lane_b_taker_orders(1h)={taker_1h}（期待値0）")
    elif lb_cum_taker > 0:
        alerts.append(f"lane_b_taker_orders(cum)={lb_cum_taker}（期待値0）")

    if int(alpha.get("errors") or 0) > 0:
        alerts.append(f"Alpha err={int(alpha.get('errors') or 0)}")
    if int(alpha.get("halted") or 0) > 0:
        alerts.append(f"Alpha halted={int(alpha.get('halted') or 0)}")

    return alerts


def _comment_market_system(
    *,
    feeder: str,
    shadow: str,
    alpha_state: str,
    cycle_cpu_ms: float,
    ipc_gaps: Any,
    alerts: List[str],
    host: Dict[str, Any],
) -> str:
    bits = [
        f"Feeder={feeder} Shadow={shadow} Alpha={alpha_state}.",
        f"cycle_cpu_ms={cycle_cpu_ms:.2f} ipc_gaps={ipc_gaps}.",
    ]
    load1 = host.get("load1")
    if load1 is not None:
        bits.append(f"load1={float(load1):.2f}.")
    if alerts:
        bits.append(f"要注意{len(alerts)}件.")
    else:
        bits.append("システム異常検知なし.")
    return " ".join(bits)


def _comment_tf(tf_win: Dict[str, Dict[str, Any]]) -> str:
    h = tf_win.get("1h") or {}
    d = tf_win.get("24h") or {}
    if not h.get("has_data") and not d.get("has_data"):
        return "TF系データ未蓄積（--）."
    n1 = int(h.get("n") or 0)
    n24 = int(d.get("n") or 0)
    p1 = float(h.get("pnl_bp") or 0.0)
    p24 = float(d.get("pnl_bp") or 0.0)
    active_n = len(h.get("active") or [])
    wr = h.get("wr_pct")
    wr_s = "n/a" if wr is None else f"{wr:.0f}%"
    return (
        f"TF 1h N={n1} WR={wr_s} Σ={p1:+.1f}bp / 24h N={n24} Σ={p24:+.1f}bp / "
        f"open={active_n}."
    )


def _comment_mm(mm_win: Dict[str, Dict[str, Any]], *, taker_1h: int) -> str:
    h = mm_win.get("1h") or {}
    d = mm_win.get("24h") or {}
    if not h.get("has_data") and not d.get("has_data"):
        return "MM系データ未蓄積（--）."
    return (
        f"MM 1h entries={int(h.get('entries') or 0)} exits={int(h.get('maker_exits') or 0)} "
        f"Σ={float(h.get('pnl_bp') or 0.0):+.1f}bp / "
        f"24h Σ={float(d.get('pnl_bp') or 0.0):+.1f}bp / "
        f"taker_1h={taker_1h}."
    )


def build_live_report() -> str:
    """LIVE channel only: Go GAPCORE ledger + DailyPnLGuard + Python brain telemetry.

    Shadow channel path is untouched.
    """
    now = _now_jst()
    bridge_svc = _systemctl_is_active("gapcore-tf-live.service")
    brain_svc = _systemctl_is_active("agy-tf-brain.service")
    legacy_live = _systemctl_is_active("agy-runtime100-live.service")
    venue = _venue_snapshot()
    pnl = _go_daily_pnl()
    go_st = _go_bridge_state()
    brain = _brain_telemetry()

    lot = float(go_st.get("lot_size_btc") or 0.001)
    actual_lots = int(go_st.get("actual") or 0)
    pending_lots = int(go_st.get("pending") or 0)
    target_lots = int(go_st.get("target") or 0)
    required_lots = int(go_st.get("required") or (target_lots - actual_lots - pending_lots))
    actual_btc = actual_lots * lot
    if venue.get("net_btc") is not None:
        venue_net = float(venue["net_btc"])
    else:
        venue_net = actual_btc

    realized = float(pnl.get("realized_jpy") or 0.0)
    halted = bool(pnl.get("halted"))
    jst_day = str(pnl.get("jst_day") or now.strftime("%Y-%m-%d"))
    daily_limit = float(pnl.get("daily_limit_jpy") or DAILY_LIMIT_JPY)

    cycle = brain.get("cycle_cpu_ms")
    veto_counts = brain.get("entry_veto_counts") or brain.get("entry_veto_n")
    if isinstance(veto_counts, (int, float)):
        veto_s = f"total={int(veto_counts)}"
    elif isinstance(veto_counts, dict):
        veto_s = ",".join(f"{k}={v}" for k, v in list(veto_counts.items())[:6]) or "n/a"
    else:
        veto_s = "n/a"
    e2 = brain.get("e2_exit_counts") or {}
    soft_n = int(e2.get("FLATTEN_SOFT") or brain.get("flatten_soft_n") or 0)
    hard_n = int(e2.get("FLATTEN_HARD") or brain.get("flatten_hard_n") or 0)
    ttl_n = int(e2.get("TTL_AUTO_FLAT") or brain.get("ttl_auto_flat_n") or 0)
    lut_status = brain.get("lut_status") or brain.get("lut_source") or "n/a"

    exec_rows = _read_jsonl_tail(GO_EXEC_LEDGER, max_rows=50)
    paired = _read_jsonl_tail(GO_PAIRED_LEDGER, max_rows=50)
    fill_lines: List[str] = []
    for r in exec_rows[-5:]:
        ts = r.get("ts") or r.get("event_at") or r.get("ts_ms")
        side = r.get("side") or r.get("Side") or "?"
        px = r.get("price") or r.get("Price") or r.get("fill_price")
        sz = r.get("size") or r.get("Size") or r.get("qty")
        fill_lines.append(
            f"・{_fmt_ts_jst(ts)} {side} size={sz} px={px} "
            f"src={r.get('source') or r.get('fill_src') or 'ledger'}"
        )
    if not fill_lines:
        for r in paired[-5:]:
            fill_lines.append(
                f"・{_fmt_ts_jst(r.get('ts'))} {r.get('entry_side')} "
                f"pnl={r.get('pnl_bp')}bp/{r.get('pnl_jpy')}JPY "
                f"reason={r.get('exit_reason')}"
            )
    if not fill_lines:
        fill_lines = ["・なし（Go execution ledger 空 / 未稼働）"]

    rt_n = len(paired)
    wins = sum(1 for r in paired if r.get("is_win"))
    wr_s = f"{100.0 * wins / rt_n:.0f}%" if rt_n else "n/a"
    pnl_bp_sum = sum(float(r.get("pnl_bp") or 0) for r in paired)
    pnl_jpy_sum = sum(float(r.get("pnl_jpy") or 0) for r in paired)

    status = "ACTIVE" if bridge_svc == "active" else "STOPPED/STAGED"
    coll = venue.get("collateral_jpy")
    coll_s = "n/a" if coll is None else f"{float(coll):,.0f}"

    lines = [
        f"[runtime100 LIVE / Go GAPCORE] {now.strftime('%Y-%m-%d %H:%M')} JST",
        "",
        "【1】稼働（gapcore-tf-live + agy-tf-brain）",
        f"bridge={bridge_svc} / brain={brain_svc} / legacy_runtime100_live={legacy_live}",
        f"LIVE={status} / mode={go_st.get('mode') or 'n/a'} / "
        f"source={go_st.get('_source') or 'go_state'}",
        f"cycle_cpu_ms={float(cycle or 0):.2f} / entry_veto={veto_s} / lut={lut_status}",
        f"E2 exits: FLATTEN_SOFT={soft_n} FLATTEN_HARD={hard_n} TTL_AUTO_FLAT={ttl_n}",
        "",
        "【2】DailyPnLGuard（JST file）",
        f"jst_day={jst_day} realized_jpy={realized:+.2f} halted={halted} "
        f"daily_limit_jpy={daily_limit:.0f}",
        f"pnl_file={pnl.get('_path')}",
        f"証拠金={coll_s} JPY / venue_net={venue_net:+.4f} BTC / "
        f"active_orders={venue.get('active_orders')}",
        "",
        "【3】Go ledger（Actual / Pending / Target）",
        f"Actual={actual_lots} ({actual_btc:+.4f} BTC) / Pending={pending_lots} / "
        f"Target={target_lots} / Required={required_lots}",
        f"reason={go_st.get('target_reason') or 'n/a'} / "
        f"halted_bridge={go_st.get('halted')} / state={go_st.get('_path')}",
        f"ラウンドトリップ={rt_n} WR={wr_s} Σpnl={pnl_bp_sum:+.1f}bp / {pnl_jpy_sum:+.1f}JPY",
        "直近約定:",
        *fill_lines,
    ]
    if venue.get("err"):
        lines.append(f"venue_err={venue['err']}")
    return _clip_discord("\n".join(lines))


def _merge_mm_sid_windows(
    lb_win: Dict[str, Dict[str, Any]],
    md_win: Dict[str, Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """Combine Lane B action PnL with Model D intent-path PnL per window."""
    out: Dict[str, Dict[str, Any]] = {}
    for w in ("1h", "24h", "1M"):
        lb = lb_win.get(w) or _empty_window_bp()
        md = md_win.get(w) or _empty_window_bp()
        has = bool(lb.get("has_data") or md.get("has_data"))
        by_pnl = dict(lb.get("by_sid_pnl") or {})
        by_n = dict(lb.get("by_sid_n") or {})
        for sid, v in (md.get("by_sid_pnl") or {}).items():
            by_pnl[sid] = float(by_pnl.get(sid, 0.0)) + float(v)
        for sid, n in (md.get("by_sid_n") or {}).items():
            by_n[sid] = int(by_n.get(sid, 0)) + int(n)
        pnl = 0.0
        if lb.get("has_data"):
            pnl += float(lb.get("pnl_bp") or 0.0)
        if md.get("has_data"):
            pnl += float(md.get("pnl_bp") or 0.0)
        out[w] = {
            "pnl_bp": pnl if has else None,
            "n": int(lb.get("n") or 0) + int(md.get("n") or 0),
            "has_data": has,
            "by_sid_pnl": by_pnl,
            "by_sid_n": by_n,
            "entries": int(lb.get("entries") or 0),
            "maker_exits": int(lb.get("maker_exits") or 0),
            "taker": int(lb.get("taker") or 0),
            "quotes": int(lb.get("quotes") or 0),
            "repeg": int(lb.get("repeg") or 0),
        }
    return out


def build_shadow_report(*, window_h: float = 1.0) -> str:
    """Shadow/Research hourly digest — numbers top, alerts, per-strategy, 3 comments."""
    del window_h  # layout fixed to 1h/24h/1M; keep arg for CLI compat
    now = _now_jst()
    hour_floor = now.replace(minute=0, second=0, microsecond=0)

    sh_hb = _read_json(SHADOW_DIR / "heartbeat.json")
    shadow = _systemctl_is_active("agy-runtime100-shadow.service")
    feeder = _systemctl_is_active("agy-market-feeder.service")

    live_state = str(sh_hb.get("LIVE") or os.environ.get("LIVE") or "OFF")
    wire_state = str(sh_hb.get("WIRE") or os.environ.get("WIRE") or "NO")

    intents = SHADOW_DIR / "runtime100_intents.jsonl"
    if not intents.exists():
        intents = SHADOW_DIR / "intents.jsonl"

    # Single intents pass covers TF×3 + Model D (Model D lives on intent path, not lane_b).
    combined_sids = tuple(dict.fromkeys([*SIDS, *MM_INTENT_SIDS]))
    all_intent_win = analyze_intents_windows(intents, now=now, sids=combined_sids)
    tf_win: Dict[str, Dict[str, Any]] = {}
    md_win: Dict[str, Dict[str, Any]] = {}
    for w in ("1h", "24h", "1M"):
        src = all_intent_win.get(w) or _empty_window_bp()
        by_pnl = dict(src.get("by_sid_pnl") or {})
        by_n = dict(src.get("by_sid_n") or {})
        tf_pnl = sum(float(by_pnl.get(s, 0.0)) for s in SIDS)
        tf_n = sum(int(by_n.get(s, 0)) for s in SIDS)
        md_pnl = sum(float(by_pnl.get(s, 0.0)) for s in MM_INTENT_SIDS)
        md_n = sum(int(by_n.get(s, 0)) for s in MM_INTENT_SIDS)
        tf_win[w] = {
            "pnl_bp": tf_pnl if src.get("has_data") else None,
            "n": tf_n,
            "has_data": bool(src.get("has_data")),
            "by_sid_pnl": {s: float(by_pnl.get(s, 0.0)) for s in SIDS},
            "by_sid_n": {s: int(by_n.get(s, 0)) for s in SIDS},
            "completed": [c for c in (src.get("completed") or []) if c.get("sid") in SIDS],
            "wr_pct": src.get("wr_pct") if w == "1h" else None,
            "entries": int(src.get("entries") or 0) if w == "1h" else 0,
            "active": [
                a for a in (src.get("active") or []) if a.get("sid") in SIDS
            ]
            if w == "1h"
            else [],
        }
        md_win[w] = {
            "pnl_bp": md_pnl if src.get("has_data") else None,
            "n": md_n,
            "has_data": bool(src.get("has_data")),
            "by_sid_pnl": {s: float(by_pnl.get(s, 0.0)) for s in MM_INTENT_SIDS},
            "by_sid_n": {s: int(by_n.get(s, 0)) for s in MM_INTENT_SIDS},
        }
    # Recompute TF 1h WR from TF-only completes
    tf1 = tf_win["1h"]
    tf_pnls = [
        c["pnl_bp"] for c in (tf1.get("completed") or []) if c.get("pnl_bp") is not None
    ]
    if tf_pnls:
        tf1["wr_pct"] = 100.0 * sum(1 for x in tf_pnls if x > 0) / len(tf1["completed"])
    lb_win = analyze_lane_b_windows(now=now)
    mm_win = _merge_mm_sid_windows(lb_win, md_win)
    alpha = analyze_alpha_windows(now=now)
    alpha_win = alpha.get("windows") or {}
    live_win = analyze_live_bp_windows(now=now)

    # DRYRUN row: Runtime100 paper (Lane A + Lane B) in bp — observation-only shadow.
    dryrun_win: Dict[str, Dict[str, Any]] = {}
    for w in ("1h", "24h", "1M"):
        tf = tf_win.get(w) or _empty_window_bp()
        mm = mm_win.get(w) or _empty_window_bp()
        has = bool(tf.get("has_data") or mm.get("has_data"))
        pnl = 0.0
        if tf.get("has_data"):
            pnl += float(tf.get("pnl_bp") or 0.0)
        if mm.get("has_data"):
            pnl += float(mm.get("pnl_bp") or 0.0)
        dryrun_win[w] = {
            "pnl_bp": pnl if has else None,
            "has_data": has,
            "by_sid_pnl": {},
            "by_sid_n": {},
            "n": int(tf.get("n") or 0) + int(mm.get("n") or 0),
        }

    lb_cum = analyze_lane_b(since=datetime(1970, 1, 1, tzinfo=JST), until=now)
    host = _host_pressure()
    alerts = collect_alerts(
        feeder=feeder,
        shadow=shadow,
        alpha=alpha,
        sh_hb=sh_hb,
        lb_1h=mm_win.get("1h") or {},
        lb_cum_taker=int(lb_cum.get("taker") or 0),
        host=host,
        now=now,
    )

    if alpha.get("alive"):
        alpha_state = "RUN"
        if int(alpha.get("ticks_1h") or 0) <= 0:
            alpha_state = "RUN(tick=0)"
    else:
        alpha_state = "STOP(tick=0)"

    feeder_state = "ACTIVE" if feeder == "active" else feeder.upper()
    shadow_state = "ACTIVE" if shadow == "active" else shadow.upper()

    if alerts:
        alert_block = "\n".join(f"• {a}" for a in alerts)
    else:
        alert_block = "• 異常なし"

    market_c = _comment_market_system(
        feeder=feeder_state,
        shadow=shadow_state,
        alpha_state=alpha_state,
        cycle_cpu_ms=float(sh_hb.get("cycle_cpu_ms") or 0.0),
        ipc_gaps=sh_hb.get("ipc_gaps"),
        alerts=alerts,
        host=host,
    )
    tf_c = _comment_tf(tf_win)
    mm_c = _comment_mm(mm_win, taker_1h=int((mm_win.get("1h") or {}).get("taker") or 0))

    lines = [
        f"📊 [1h] {hour_floor.strftime('%Y-%m-%d %H:00')} JST | LIVE={live_state} / WIRE={wire_state}",
        f"🟢 System: Feeder={feeder_state} · Shadow={shadow_state} · Alpha={alpha_state}",
        "",
        f"• レーンA (TF): {_triple_bp(tf_win)}",
        f"• レーンB (MM): {_triple_bp(mm_win)}",
        f"• Alpha (6str): {_triple_jpy(alpha_win)}",
        f"• DRYRUN: {_triple_bp(dryrun_win)}",
        f"• LIVE: {_triple_bp(live_win)}",
        "",
        "⚠️ 要注意:",
        alert_block,
        "",
        "📋 個別戦略成績（1h / 24h / 1ヶ月）",
        "※ 別単位（bp と JPY）の混同注意。未集計枠は -- 表示",
        "",
        "【Lane A / TF系（bp）】",
        f"• TF_OVERHEAT_STALL_900: {_sid_triple_bp(tf_win, 'TF_OVERHEAT_STALL_900')}",
        f"• TF_BREAKOUT_FLOW_EV_900: {_sid_triple_bp(tf_win, 'TF_BREAKOUT_FLOW_EV_900')}",
        f"• TF_TAKER_TREND_VR20_IMB85_120: {_sid_triple_bp(tf_win, 'TF_TAKER_TREND_VR20_IMB85_120')}",
        "",
        "【Lane B / MM系（bp）】",
        f"• P1_MS1_CSR521: {_sid_triple_bp(mm_win, 'P1_MS1_CSR521')}",
        f"• P2_VR1_3STATE: {_sid_triple_bp(mm_win, 'P2_VR1_3STATE')}",
        f"• MS1x2_PROT_MODEL_D: {_sid_triple_bp(mm_win, 'MS1x2_PROT_MODEL_D')}",
        "",
        "【Dryrun/LIve（bp）】",
        f"• DRYRUN: {_triple_bp(dryrun_win)}",
        f"• LIVE: {_triple_bp(live_win)}",
        "",
        "💬 1時間経過コメント:",
        market_c,
        "",
        "📈 TF戦略コメント:",
        tf_c,
        "",
        "🏦 MM戦略コメント:",
        mm_c,
    ]
    return _clip_discord("\n".join(lines))


def check_live_instant_notify() -> str:
    """runtime100-live currently disables Discord notify at unit level."""
    env = _systemctl_env("agy-runtime100-live.service")
    disabled = env.get("DISABLE_DISCORD_NOTIFY", "")
    has_notify = False
    for rel in (
        "scripts/portfolio_runtime/live_adapter.py",
        "scripts/portfolio_runtime/runtime100.py",
    ):
        p = ROOT / rel
        if not p.exists():
            continue
        txt = p.read_text(encoding="utf-8", errors="replace")
        if "discord" in txt.lower() and "webhook" in txt.lower():
            has_notify = True
    if disabled in ("1", "true", "True") and not has_notify:
        return (
            "LIVE instant fill alerts: OFF "
            "(agy-runtime100-live.service DISABLE_DISCORD_NOTIFY=1; "
            "no webhook send in live_adapter/runtime100). "
            "Hourly --channel live is the LIVE summary path (no duplicate spam)."
        )
    return (
        f"LIVE notify probe: DISABLE_DISCORD_NOTIFY={disabled!r} "
        f"code_webhook_refs={has_notify}"
    )


def main(argv: Optional[List[str]] = None) -> int:
    _load_dotenv()
    # Re-assert isolation after dotenv (dotenv must not arm LIVE).
    os.environ.setdefault("LIVE", "OFF")
    os.environ.setdefault("WIRE", "NO")
    os.environ.setdefault("AUTO_APPLY_LIVE", "False")
    os.environ.setdefault("ENABLE_REAL_TRADING", "false")
    _assert_observation_lock()

    ap = argparse.ArgumentParser(description="runtime100 dual-channel Discord digest")
    ap.add_argument(
        "--channel",
        choices=["live", "shadow", "all"],
        default="all",
        help="live=LIVE webhook only; shadow=HOURLY ops webhook; all=both",
    )
    ap.add_argument("--dry-run", action="store_true", help="Print only; do not POST")
    ap.add_argument("--window-h", type=float, default=1.0)
    ap.add_argument("--webhook-url", default="", help="Optional override for single channel")
    args = ap.parse_args(argv)

    live_url = resolve_live_webhook_url()
    shadow_url = resolve_shadow_webhook_url()
    print(
        f"[digest] webhook LIVE={_mask_webhook(live_url or '')} "
        f"SHADOW={_mask_webhook(shadow_url or '')}",
        flush=True,
    )
    print(f"[digest] {check_live_instant_notify()}", flush=True)

    reports: List[Tuple[str, str, Optional[str]]] = []
    # LIVE Discord digest is OFF unless explicitly re-enabled (default 0).
    live_ch_on = os.environ.get("RUNTIME100_DIGEST_LIVE_CHANNEL", "0").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    if args.channel in ("live", "all"):
        if live_ch_on:
            reports.append(("live", build_live_report(), live_url))
        else:
            print(
                "[digest] LIVE channel suppressed "
                "(RUNTIME100_DIGEST_LIVE_CHANNEL!=1; Shadow-only policy)",
                flush=True,
            )
            if args.channel == "live":
                return 0
    if args.channel in ("shadow", "all"):
        reports.append(("shadow", build_shadow_report(window_h=float(args.window_h)), shadow_url))

    rc = 0
    for name, text, url in reports:
        text = _clip_discord(text)
        print(text, flush=True)
        print("---", flush=True)
        print(f"chars[{name}]={len(text)}", flush=True)
        if args.dry_run:
            print(f"[digest] dry-run: {name} not posted", flush=True)
            continue
        dest = (args.webhook_url or "").strip() or url
        if not dest:
            print(f"[digest] ERROR: {name} webhook URL not resolved", file=sys.stderr, flush=True)
            rc = 2
            continue
        if name == "shadow" and not (args.webhook_url or "").strip():
            wid = _webhook_id(dest)
            if wid != ALLOWED_HOURLY_OPS_WEBHOOK_ID:
                print(
                    f"[digest] ERROR: shadow/hourly webhook id={wid} "
                    f"want={ALLOWED_HOURLY_OPS_WEBHOOK_ID} (refusing RESEARCH/WATCH/LIVE mix)",
                    file=sys.stderr,
                    flush=True,
                )
                rc = 2
                continue
        ok, detail = send_discord(text, dest)
        print(f"[digest] post[{name}] ok={ok} detail={detail} id={_webhook_id(dest)}", flush=True)
        if not ok:
            rc = 1
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
