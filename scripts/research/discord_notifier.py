#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/research/discord_notifier.py — Discord Notification and Emergency Alert Dispatcher.

Governance Lock:
  WIRE = "NO"
  ENFORCE = 0
  LIVE = "OFF"
  AUTO_APPLY = "OFF"
  AUTO_APPLY_LIVE = False
"""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = "OFF"
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY == "OFF"
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

from scripts.research.discord_reporter import (
    DEFAULT_WEBHOOK,
    _throttle_rate_limit,
    get_default_webhook,
    send_research_embed,
)

JST = timezone(timedelta(hours=9))


def send_sentinel_emergency_alert(
    title: str,
    alerts: List[Dict[str, Any]],
    status_summary: str,
    webhook_url: Optional[str] = None,
) -> int:
    """Send immediate emergency alert to Discord webhook on sentinel violations."""
    assert (
        WIRE == "NO"
        and ENFORCE == 0
        and LIVE == "OFF"
        and AUTO_APPLY == "OFF"
        and AUTO_APPLY_LIVE is False
    ), "GOVERNANCE_VIOLATION"

    target_webhook = webhook_url or get_default_webhook()
    _throttle_rate_limit()

    now_jst = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")

    alert_lines = []
    for a in alerts[:10]:
        cat = a.get("category", "ALERT")
        msg = a.get("message", "")
        sev = a.get("severity", "CRITICAL")
        alert_lines.append(f"• **[{sev}] {cat}**: {msg}")

    embed = {
        "title": f"🚨 {title}",
        "color": 0xE74C3C,  # Red
        "fields": [
            {"name": "検知時刻 (JST)", "value": now_jst, "inline": True},
            {
                "name": "安全フラグ",
                "value": f"WIRE={WIRE} / ENFORCE={ENFORCE} / LIVE={LIVE} / AUTO_APPLY={AUTO_APPLY}",
                "inline": False,
            },
            {"name": "概要ステータス", "value": status_summary[:1024] or "(none)", "inline": False},
            {"name": "検知アラート詳細", "value": "\n".join(alert_lines)[:1024] or "(none)", "inline": False},
        ],
        "footer": {"text": "unified_critic_sentinel.py · fail-closed gate active"},
    }

    payload = {"embeds": [embed]}
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        target_webhook,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "AgySentinelNotifier/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = int(resp.status)
            return status
    except urllib.error.HTTPError as e:
        return int(e.code)
    except Exception:
        return -1
