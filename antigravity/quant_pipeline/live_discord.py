#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Canonical Discord webhook for ALL LIVE trading lanes.

WOBIMM5 LIVE / WOBIMM LIVE / TF2B_WOBI3 LIVE (and any REAL lane) post here.
Paper/honest stay on their own channels.

Override: DISCORD_LIVE_WEBHOOK_URL
Fallback aliases: DISCORD_TF2B_WOBI3_LIVE_WEBHOOK_URL (same ops channel historically)

dotenv is OPTIONAL. System python3 without python-dotenv must still work:
env vars and/or a simple KEY=VALUE parse of antigravity/.env are enough.
"""
from __future__ import annotations

import json
import os
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional

DEFAULT_LIVE_DISCORD_WEBHOOK_URL = (
    "https://discord.com/api/webhooks/1571953699109212260/"
    "e0G63Tce1ttRvdTVYpf6OvxQqWyulx6x9oTFPpXqmgjrXubCdI_OnsU46oicK59B11FR"
)

_ENV_LOADED = False


def _simple_load_dotenv(path: Path) -> None:
    """Minimal KEY=VALUE loader (no dotenv dependency). Does not override env."""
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


def _ensure_env_loaded() -> None:
    """Best-effort .env load: prefer python-dotenv; else stdlib parse."""
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    _ENV_LOADED = True
    ag_root = Path(__file__).resolve().parents[2]  # .../antigravity (repo root)
    env_path = ag_root / ".env"
    try:
        from dotenv import load_dotenv  # type: ignore

        load_dotenv(env_path, override=False)
        load_dotenv(override=False)
    except ImportError:
        if env_path.is_file():
            _simple_load_dotenv(env_path)


def live_discord_webhook_url() -> str:
    _ensure_env_loaded()
    return (
        os.environ.get("DISCORD_LIVE_WEBHOOK_URL")
        or os.environ.get("DISCORD_TF2B_WOBI3_LIVE_WEBHOOK_URL")
        or DEFAULT_LIVE_DISCORD_WEBHOOK_URL
    ).strip()


LIVE_DISCORD_WEBHOOK_URL = live_discord_webhook_url()


def post_live_discord(
    payload: Dict[str, Any],
    *,
    timeout: float = 10.0,
    webhook_url: Optional[str] = None,
) -> int:
    """POST JSON payload to the LIVE webhook. Returns HTTP status.

    DISABLE_DISCORD_NOTIFY=1|true|yes → no network call (unit-test guard).
    webhook_url: optional explicit override (e.g. live_exec_params.json).
    """
    flag = os.environ.get("DISABLE_DISCORD_NOTIFY", "").strip().lower()
    if flag in ("1", "true", "yes", "on"):
        return 204
    url = (webhook_url or "").strip() or live_discord_webhook_url()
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


def live_trade_embed(
    *,
    lane: str,
    kind: str,
    description: str,
    footer_ts: str = "",
    color: Optional[int] = None,
) -> Dict[str, Any]:
    if color is None:
        color = 0xE74C3C if kind.upper() in {"CLOSE", "FINAL", "FLATTEN"} else 0x2ECC71
    return {
        "username": lane,
        "embeds": [
            {
                "title": f"{lane} · {kind}",
                "description": description,
                "color": color,
                "footer": {"text": f"Antigravity · LIVE · {footer_ts}".strip(" ·")},
            }
        ],
    }
