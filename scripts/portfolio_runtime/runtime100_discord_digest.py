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
from typing import Any, Dict, List, Optional, Tuple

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
SIDS = (
    "TF_OVERHEAT_STALL_900",
    "TF_BREAKOUT_FLOW_EV_900",
    "TF_TAKER_TREND_VR20_IMB85_120",
)
LANE_B_SIDS = ("P1_MS1_CSR521", "P2_VR1_3STATE")
_PNL_RE = re.compile(r"pnl=([+-]?\d+(?:\.\d+)?)bp", re.I)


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
        dt = datetime.fromisoformat(str(ts_s))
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


def resolve_shadow_webhook_url() -> Optional[str]:
    for key in (
        "RUNTIME100_DISCORD_WEBHOOK",
        "AGY_RESEARCH_DISCORD_WEBHOOK",
        "AGY_RUNTIME100_DISCORD_WEBHOOK",
        "DISCORD_OBSERVATION_WEBHOOK_URL",
    ):
        v = os.environ.get(key, "").strip()
        if v:
            return v
    if WEBHOOK_CFG.exists():
        try:
            cfg = json.loads(WEBHOOK_CFG.read_text(encoding="utf-8"))
            for k in (
                "hourly_rd_digest_webhook",
                "cursor_research_webhook",
                "default_research_webhook",
            ):
                url = cfg.get(k)
                if url:
                    return str(url)
        except Exception:
            pass
    return None


def send_discord(content: str, webhook_url: str) -> Tuple[bool, str]:
    payload = json.dumps(
        {"content": content[:DISCORD_CONTENT_MAX]}, ensure_ascii=False
    ).encode("utf-8")
    req = urllib.request.Request(
        webhook_url,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "Agy-Runtime100Digest/2.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            ok = 200 <= int(resp.status) < 300
            return ok, f"http_{resp.status}"
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", errors="replace")[:200]
        except Exception:
            pass
        return False, f"HTTPError:{exc.code}:{body}"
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


def analyze_intents(
    path: Path, *, since: datetime, until: Optional[datetime] = None
) -> Dict[str, Any]:
    until = until or _now_jst()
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
        for sid in SIDS:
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
        "exit_reasons": dict(Counter(c.get("exit_reason") or "UNKNOWN" for c in completed)),
    }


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
        "MS1x2_PROT_MODEL_D": "MS1x2_MODEL_D",  # legacy label map
        "MS1_D2xS10_PROT": "MS1_D2xS10",
    }
    strat_parts = []
    for sid in LANE_B_SIDS:
        strat_parts.append(
            f"{short[sid]}(N={by_sid_n.get(sid, 0)}, {by_sid_pnl.get(sid, 0.0):+.1f}bp)"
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
    }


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

    # Pair BUY/SELL into round-trips when possible (simple FIFO by side flips)
    open_leg: Optional[Dict[str, Any]] = None
    completed: List[Dict[str, Any]] = []
    for r in rows:
        side = str(r.get("side") or "").upper()
        size = float(r.get("size") or 0.0)
        ts: datetime = r["_ts"]
        if open_leg is None:
            open_leg = {"side": side, "size": size, "entry_ts": ts, "row": r}
            continue
        # flatten / reverse closes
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
                    "pnl_bp": None,  # fill px not always in trades.jsonl
                    "pnl_jpy": None,
                }
            )
            # residual if sizes differ — keep simple: clear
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
    paper_state = Path(os.environ.get("GAPCORE_TF_PAPER_STATE", "/tmp/gapcore_tf_runtime100_paper_state.json"))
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
    return "\n".join(lines)


def build_shadow_report(*, window_h: float = 1.0) -> str:
    now = _now_jst()
    since_1h = now - timedelta(hours=window_h)
    since_fix = FIX_CUTOFF

    sh_hb = _read_json(SHADOW_DIR / "heartbeat.json")
    sh_gate = _read_json(SHADOW_DIR / "shadow_gate_report.json") or _read_json(
        SHADOW_DIR / "runtime100_gate.json"
    )
    shadow = _systemctl_is_active("agy-runtime100-shadow.service")
    feeder = _systemctl_is_active("agy-market-feeder.service")

    intents = SHADOW_DIR / "runtime100_intents.jsonl"
    if not intents.exists():
        intents = SHADOW_DIR / "intents.jsonl"
    hour = analyze_intents(intents, since=since_1h, until=now)
    cum = analyze_intents(intents, since=since_fix, until=now)
    lb_cum = analyze_lane_b(since=datetime(1970, 1, 1, tzinfo=JST), until=now)
    lb_1h = analyze_lane_b(since=since_1h, until=now)

    uptime_h = float(sh_gate.get("uptime_h") or 0.0)
    cycle_p95 = sh_gate.get("cycle_ms_p95")
    cycle_now = sh_hb.get("cycle_cpu_ms")
    ipc_gaps = sh_hb.get("ipc_gaps")

    recent = (hour["completed"][-3:] + hour["active"][:2])[-5:]
    if not recent:
        recent = cum["completed"][-5:]
    hist_lines = [
        "・" + _fmt_trade(tr, open_=tr.get("status") == "OPEN") for tr in recent[-5:]
    ] or ["・なし"]
    active_lines = [
        "・" + _fmt_trade(tr, open_=True) for tr in cum["active"]
    ] or ["・なし（フラット）"]

    wr = hour["wr_pct"]
    wr_s = "n/a" if wr is None else f"{wr:.0f}%"
    wr_c = cum["wr_pct"]
    wr_c_s = "n/a" if wr_c is None else f"{wr_c:.0f}%"

    lines = [
        f"[runtime100 Shadow 観測レポート] {now.strftime('%Y-%m-%d %H:%M')} JST",
        "",
        "【1】Shadow稼働・Gate",
        f"Feeder={_fmt_svc('Feeder', feeder).split('=')[1]} / "
        f"Shadow={_fmt_svc('Shadow', shadow).split('=')[1]}",
        f"cycle_cpu_ms now={float(cycle_now or 0):.2f} / gate_p95={float(cycle_p95 or 0):.2f}",
        f"ipc_gaps={ipc_gaps} / uptime={uptime_h:.2f}h",
        f"parity={sh_gate.get('decision_parity_rate')} / "
        f"residual_60s={sh_gate.get('residual_resolved_60s_rate')} / "
        f"promote_ready={sh_gate.get('promote_ready')}",
        "",
        "【2】レーンA（TF Shadow）",
        f"直近{window_h:.0f}h: N={hour['n']} WR={wr_s} PnL={hour['pnl_bp_sum']:+.1f}bp "
        f"entries={hour['entries']}",
        f"累計(19:43〜): N={cum['n']} WR={wr_c_s} PnL={cum['pnl_bp_sum']:+.1f}bp "
        f"exits={cum['exit_reasons']}",
        "保有中:",
        *active_lines,
        "直近履歴:",
        *hist_lines,
        "",
        "【3】レーンB（Post-Only Maker / Shadow）",
        f"モード=SHADOW（AUTO_APPLY_LIVE_LANE_B={lb_cum['AUTO_APPLY_LIVE_LANE_B']}） / "
        f"建玉={lb_cum['net_btc']:+.4f} BTC",
        f"直近{window_h:.0f}h: entries={lb_1h['entries']} maker_exits={lb_1h['maker_exits']} "
        f"repeg≈{lb_1h['repeg']} taker={lb_1h['taker']} PnL={lb_1h['pnl_bp']:+.1f}bp",
        f"累計: quotes={lb_cum['quotes']} entries={lb_cum['entries']} "
        f"maker_exits={lb_cum['maker_exits']} repeg={lb_cum['repeg']} "
        f"taker={lb_cum['taker']} PnL={lb_cum['pnl_bp']:+.1f}bp",
        f"戦略別(entry N / exit-pnl when logged): {lb_cum['strat_line']}",
        f"※exit詳細はheartbeat集計優先（intentログは新規quote時のみ追記）",
    ]
    if lb_cum["taker"] != 0:
        lines.append(f"⚠ lane_b_taker_orders={lb_cum['taker']}（期待値0）")
    return "\n".join(lines)


def check_live_instant_notify() -> str:
    """runtime100-live currently disables Discord notify at unit level."""
    env = _systemctl_env("agy-runtime100-live.service")
    disabled = env.get("DISABLE_DISCORD_NOTIFY", "")
    # Grep-ish: no discord send in live_adapter/runtime100 apply path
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
    ap = argparse.ArgumentParser(description="runtime100 dual-channel Discord digest")
    ap.add_argument(
        "--channel",
        choices=["live", "shadow", "all"],
        default="all",
        help="live=LIVE webhook only; shadow=research webhook; all=both",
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
    if args.channel in ("live", "all"):
        reports.append(("live", build_live_report(), live_url))
    if args.channel in ("shadow", "all"):
        reports.append(("shadow", build_shadow_report(window_h=float(args.window_h)), shadow_url))

    rc = 0
    for name, text, url in reports:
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
        ok, detail = send_discord(text, dest)
        print(f"[digest] post[{name}] ok={ok} detail={detail}", flush=True)
        if not ok:
            rc = 1
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
