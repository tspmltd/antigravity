# -*- coding: utf-8 -*-
"""TF LIVE Discord trade + hourly notify (non-blocking, never raises into trade loop).

Webhook default is the TF LIVE channel. Override with TF_LIVE_DISCORD_WEBHOOK.
Skip entirely when DISABLE_DISCORD_NOTIFY=1.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence

JST = timezone(timedelta(hours=9))

# Canonical LIVE ops channel (same as antigravity.quant_pipeline.live_discord)
DEFAULT_TF_LIVE_DISCORD_WEBHOOK = (
    "https://discord.com/api/webhooks/1571953699109212260/"
    "e0G63Tce1ttRvdTVYpf6OvxQqWyulx6x9oTFPpXqmgjrXubCdI_OnsU46oicK59B11FR"
)
TIMEOUT_S = 4.0
SIZE_BTC_DEFAULT = 0.001


def webhook_url() -> str:
    """LIVE trade notify target — prefer env, else shared LIVE webhook default."""
    try:
        from antigravity.quant_pipeline.live_discord import live_discord_webhook_url

        return live_discord_webhook_url()
    except Exception:
        return (
            os.environ.get("TF_LIVE_DISCORD_WEBHOOK")
            or os.environ.get("DISCORD_LIVE_WEBHOOK_URL")
            or os.environ.get("DISCORD_TF2B_WOBI3_LIVE_WEBHOOK_URL")
            or DEFAULT_TF_LIVE_DISCORD_WEBHOOK
        ).strip()


def notify_disabled() -> bool:
    return os.environ.get("DISABLE_DISCORD_NOTIFY", "").strip() == "1"


def pnl_jpy(pnl_bp: float, entry_px: float, size_btc: float = SIZE_BTC_DEFAULT) -> float:
    return float(pnl_bp) * float(entry_px) * float(size_btc) / 1e4


def exit_kind_label(raw: str) -> str:
    u = (raw or "").upper()
    if "SL" in u:
        return "SL"
    if "HORIZON" in u:
        return "HORIZON"
    if "TP" in u or "MAKER" in u:
        return "TP_MAKER"
    return raw or "UNKNOWN"


def _post_sync(content: str, *, url: Optional[str] = None, timeout_s: float = TIMEOUT_S) -> int:
    """POST content; returns HTTP status or 0 on failure. Never raises."""
    if notify_disabled():
        return 0
    target = (url or webhook_url()).strip()
    if not target:
        return 0
    body = json.dumps({"content": content[:1900]}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        target,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "tf-pfill-live/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=float(timeout_s)) as resp:
            return int(getattr(resp, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        try:
            return int(exc.code)
        except Exception:
            return 0
    except Exception:
        return 0


def post_discord(
    content: str,
    *,
    url: Optional[str] = None,
    timeout_s: float = TIMEOUT_S,
    blocking: bool = False,
) -> int:
    """Fire-and-forget by default so the trade loop never waits on Discord."""
    if notify_disabled():
        return 0
    if blocking:
        return _post_sync(content, url=url, timeout_s=timeout_s)

    def _run() -> None:
        _post_sync(content, url=url, timeout_s=timeout_s)

    try:
        threading.Thread(target=_run, name="tf-live-discord", daemon=True).start()
    except Exception:
        return 0
    return 1


def fetch_collateral_jpy(client: Any) -> Optional[float]:
    """Best-effort collateral read; never raises."""
    if client is None:
        return None
    try:
        raw = client.get_collateral()
        if isinstance(raw, dict):
            for key in ("collateral", "Collateral"):
                if key in raw and raw[key] is not None:
                    return float(raw[key])
    except Exception:
        return None
    return None


def format_boot_message(
    *,
    strategies: Sequence[str],
    wire: str,
    live: str,
    size_btc: float,
    collateral_jpy: Optional[float],
) -> str:
    col = f"{collateral_jpy:,.0f} JPY" if collateral_jpy is not None else "n/a"
    return (
        f"**TF LIVE boot** `{datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S JST')}`\n"
        f"WIRE=`{wire}` LIVE=`{live}` size=`{size_btc}`\n"
        f"strategies=`{', '.join(strategies)}`\n"
        f"collateral=`{col}`"
    )


def format_entry_message(
    *,
    strategy_id: str,
    side: str,
    entry_px: float,
    collateral_jpy: Optional[float],
) -> str:
    col = f"{collateral_jpy:,.0f}" if collateral_jpy is not None else "n/a"
    return (
        f"**TF LIVE ENTRY** `{strategy_id}`\n"
        f"side=`{side}` entry=`{entry_px:,.0f}`\n"
        f"collateral_jpy=`{col}`"
    )


def format_exit_message(
    *,
    strategy_id: str,
    side: str,
    entry_px: float,
    exit_px: float,
    pnl_bp: float,
    exit_kind: str,
    exit_repeg: int,
    collateral_jpy: Optional[float],
    size_btc: float = SIZE_BTC_DEFAULT,
) -> str:
    jpy = pnl_jpy(pnl_bp, entry_px, size_btc)
    col = f"{collateral_jpy:,.0f}" if collateral_jpy is not None else "n/a"
    kind = exit_kind_label(exit_kind)
    return (
        f"**TF LIVE EXIT** `{strategy_id}` `{kind}`\n"
        f"side=`{side}` entry=`{entry_px:,.0f}` exit=`{exit_px:,.0f}`\n"
        f"pnl=`{pnl_bp:+.2f} bp` (`{jpy:+.0f} JPY`) · exit_repeg=`{exit_repeg}`\n"
        f"collateral_jpy=`{col}`"
    )


def _stats(pnls: List[float]) -> Dict[str, Any]:
    n = len(pnls)
    if n == 0:
        return {"N": 0, "WR": 0.0, "med": 0.0, "L3": 0.0, "PF": 0.0, "sum_bp": 0.0}
    wins = sum(1 for p in pnls if p > 0)
    ordered = sorted(pnls)
    mid = n // 2
    med = float(ordered[mid]) if n % 2 else 0.5 * (ordered[mid - 1] + ordered[mid])
    l3 = float(sum(ordered[: min(3, n)]))
    gp = sum(p for p in pnls if p > 0)
    gl = abs(sum(p for p in pnls if p < 0))
    pf = (gp / gl) if gl > 1e-12 else (999.0 if gp > 0 else 0.0)
    return {
        "N": n,
        "WR": wins / n,
        "med": med,
        "L3": l3,
        "PF": pf,
        "sum_bp": float(sum(pnls)),
    }


def summarize_trades(
    trades: Sequence[Dict[str, Any]],
    *,
    strategy_ids: Sequence[str],
    since_ts: Optional[float] = None,
) -> Dict[str, Any]:
    by: Dict[str, List[float]] = {sid: [] for sid in strategy_ids}
    by_tag: Dict[str, List[float]] = {}
    exits: Dict[str, int] = {}
    n_repeg = 0
    for tr in trades:
        ts = float(tr.get("ts") or 0.0)
        if since_ts is not None and ts < since_ts:
            continue
        sid = str(tr.get("strategy_id") or "")
        if sid not in by:
            by[sid] = []
        pnl = float(tr.get("pnl_bp") or 0.0)
        by[sid].append(pnl)
        tag = str(tr.get("code_tag") or "untagged")
        by_tag.setdefault(tag, []).append(pnl)
        kind = exit_kind_label(str(tr.get("exit_kind") or ""))
        exits[kind] = exits.get(kind, 0) + 1
        n_repeg += int(tr.get("exit_repeg") or 0)
    return {
        "by_strategy": {sid: _stats(pnls) for sid, pnls in by.items()},
        "by_code_tag": {tag: _stats(pnls) for tag, pnls in sorted(by_tag.items())},
        "exit_kinds": exits,
        "n_exit_repeg": n_repeg,
    }


def format_hourly_message(
    *,
    lifetime: Dict[str, Any],
    window: Dict[str, Any],
    window_label: str,
    pos: Optional[Dict[str, Any]],
    collateral_jpy: Optional[float],
    err: Optional[str],
    n_exit_repeg_total: int,
) -> str:
    def _blk(title: str, blob: Dict[str, Any]) -> str:
        lines = [f"**{title}**"]
        for sid, st in (blob.get("by_strategy") or {}).items():
            lines.append(
                f"`{sid}` N={st['N']} WR={st['WR']:.2f} med={st['med']:+.2f} "
                f"L3={st['L3']:+.1f} PF={st['PF']:.2f} sum={st['sum_bp']:+.1f}"
            )
        tags = blob.get("by_code_tag") or {}
        if tags:
            lines.append("by_code_tag:")
            for tag, st in tags.items():
                lines.append(
                    f"  `{tag}` N={st['N']} WR={st['WR']:.2f} med={st['med']:+.2f} "
                    f"L3={st['L3']:+.1f} PF={st['PF']:.2f} sum={st['sum_bp']:+.1f}"
                )
        kinds = blob.get("exit_kinds") or {}
        if kinds:
            lines.append("exits: " + ", ".join(f"{k}={v}" for k, v in sorted(kinds.items())))
        lines.append(f"n_exit_repeg(window)={blob.get('n_exit_repeg', 0)}")
        return "\n".join(lines)

    col = f"{collateral_jpy:,.0f}" if collateral_jpy is not None else "n/a"
    if pos:
        pos_s = f"{pos.get('strategy_id')} {pos.get('side')} @{pos.get('entry_px')}"
    else:
        pos_s = "FLAT"
    head = (
        f"**TF LIVE hourly** `{datetime.now(JST).strftime('%Y-%m-%d %H:%M JST')}` "
        f"window=`{window_label}`\n"
        f"pos=`{pos_s}` collateral=`{col}` err=`{err}` "
        f"n_exit_repeg_total=`{n_exit_repeg_total}`\n"
    )
    return head + _blk("since_boot", lifetime) + "\n" + _blk("last_1h", window)


def format_ops_state_message(
    *,
    prev: str,
    state: str,
    meta: Optional[Dict[str, Any]] = None,
) -> str:
    meta = meta or {}
    lag = meta.get("tape_lag_s")
    lag_s = f"{lag:.1f}s" if isinstance(lag, (int, float)) else "n/a"
    tag = meta.get("code_tag") or "n/a"
    return (
        f"**TF LIVE OPS** `{datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S JST')}`\n"
        f"state `{prev}` → `{state}` · tape_lag=`{lag_s}` · code_tag=`{tag}`\n"
        f"entries={'PAUSED' if state != 'OK' else 'OPEN'}"
    )


def notify_boot(**kwargs: Any) -> int:
    return post_discord(format_boot_message(**kwargs))


def notify_entry(**kwargs: Any) -> int:
    return post_discord(format_entry_message(**kwargs))


def notify_exit(**kwargs: Any) -> int:
    return post_discord(format_exit_message(**kwargs))


def notify_hourly(**kwargs: Any) -> int:
    return post_discord(format_hourly_message(**kwargs))


def notify_ops_state(**kwargs: Any) -> int:
    return post_discord(format_ops_state_message(**kwargs))


def hour_floor_ts(now: Optional[float] = None) -> float:
    dt = datetime.fromtimestamp(now if now is not None else time.time(), JST)
    return dt.replace(minute=0, second=0, microsecond=0).timestamp()
