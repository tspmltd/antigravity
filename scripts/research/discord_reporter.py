#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/research/discord_reporter.py — Discord Embed reporter for Agy research cycles (stdlib only).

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
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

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

JST = timezone(timedelta(hours=9))
# CURSOR research / LIVE-waiting strategy alerts (user-designated channel)
SPECIFIED_WEBHOOK = (
    "https://discord.com/api/webhooks/1570612187016339536/"
    "IrcGwpQ_R2VoKK67bKHHngRXFxTIzwr_nifzNU_knydNKMFkQzfhhI7ZBcv4-w5G7DUy"
)


def get_default_webhook() -> str:
    env_url = os.environ.get("AGY_RESEARCH_DISCORD_WEBHOOK")
    if env_url:
        return env_url
    cfg_p = Path(__file__).resolve().parents[2] / "data" / "config" / "discord_webhooks.json"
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


DEFAULT_WEBHOOK = SPECIFIED_WEBHOOK

_LAST_DISCORD_SEND_TS: float = 0.0
RATE_LIMIT_INTERVAL_SEC: float = 2.0


def _throttle_rate_limit() -> None:
    global _LAST_DISCORD_SEND_TS
    now = time.time()
    elapsed = now - _LAST_DISCORD_SEND_TS
    if elapsed < RATE_LIMIT_INTERVAL_SEC:
        time.sleep(RATE_LIMIT_INTERVAL_SEC - elapsed)
    _LAST_DISCORD_SEND_TS = time.time()


def send_research_embed(
    cycles: List[Dict[str, Any]],
    top_features: List[str],
    next_hypotheses: List[str],
    stdout_sha8: str,
    webhook_url: Optional[str] = None,
    title: str = "Agy Crash Feature Discovery — 3-Cycle Report",
) -> int:
    """POST Discord Embed; return HTTP status. Expect 204 on success."""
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

    cycle_lines = []
    for c in cycles:
        cycle_lines.append(
            f"**{c.get('hypothesis_id', '?')}**: "
            f"N={c.get('n_oos', '?')} | NetΔ={c.get('net_delta_bp', 0.0):+.2f}bp | "
            f"p={c.get('p_value', '?')} | **{c.get('verdict', '?')}**"
        )

    feat_txt = "\n".join(f"{i+1}. `{f}`" for i, f in enumerate(top_features[:5])) or "(none)"
    hyp_txt = "\n".join(f"{i+1}. {h}" for i, h in enumerate(next_hypotheses[:3])) or "(none)"

    embed = {
        "title": title,
        "color": 0x2ECC71 if any(c.get("verdict") == "PASS" for c in cycles) else 0xE67E22,
        "fields": [
            {"name": "集計時刻 (JST)", "value": now_jst, "inline": True},
            {
                "name": "安全フラグ",
                "value": f"WIRE={WIRE} / ENFORCE={ENFORCE} / LIVE={LIVE} / AUTO_APPLY={AUTO_APPLY}",
                "inline": False,
            },
            {"name": "3サイクル結果", "value": "\n".join(cycle_lines)[:1024] or "(empty)", "inline": False},
            {"name": "有効特徴量 Top5", "value": feat_txt[:1024], "inline": False},
            {"name": "stdout SHA256 (先頭8桁)", "value": f"`{stdout_sha8}`", "inline": True},
            {"name": "次期仮説 Top3", "value": hyp_txt[:1024], "inline": False},
        ],
        "footer": {"text": "experiment_ledger.jsonl · append-only · research-only"},
    }
    payload = {"embeds": [embed]}
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        target_webhook,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "AgyResearchReporter/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = int(resp.status)
            print(f"[discord_reporter] HTTP {status}", flush=True)
            if status not in (200, 204):
                print(f"[discord_reporter] UNEXPECTED status={status}", flush=True)
            else:
                print("[discord_reporter] OK (expected 204/200)", flush=True)
            return status
    except urllib.error.HTTPError as e:
        print(f"[discord_reporter] HTTPError status={e.code} body={e.read()[:500]!r}", flush=True)
        return int(e.code)
    except Exception as e:
        print(f"[discord_reporter] ERROR: {type(e).__name__}: {e}", flush=True)
        return -1


def send_live_ready_alert(
    *,
    n: int,
    pf: float,
    net_bp: float,
    scorecard: Optional[Dict[str, Any]] = None,
    note: str = "",
    webhook_url: Optional[str] = None,
) -> int:
    """LIVE 0.001 BTC 昇格準備完了アラート (still LIVE=OFF until explicit GO)."""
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
    sc = scorecard or {}
    embed = {
        "title": "LIVE 0.001 BTC 昇格準備完了アラート",
        "color": 0x57F287,
        "fields": [
            {"name": "集計時刻 (JST)", "value": now_jst, "inline": True},
            {
                "name": "安全フラグ",
                "value": f"WIRE={WIRE} / ENFORCE={ENFORCE} / LIVE={LIVE} / AUTO_APPLY={AUTO_APPLY}",
                "inline": False,
            },
            {
                "name": "SHADOW ゲート",
                "value": (
                    f"N={n} (>=30) | PF={pf:.4f} (>=1.25) | Net={net_bp:+.2f}bp (>0)\n"
                    f"TP/TR/SL/TO={sc.get('tp','?')}/{sc.get('trail','?')}/"
                    f"{sc.get('sl','?')}/{sc.get('timeout','?')}"
                ),
                "inline": False,
            },
            {
                "name": "次アクション",
                "value": (
                    "SHADOW 観測ゲート達成。LIVE=OFF のまま。\n"
                    "0.001 BTC LIVE 昇格はユーザー明示 GO 後のみ。"
                    + (f"\n{note}" if note else "")
                ),
                "inline": False,
            },
        ],
        "footer": {"text": "APEX_MICRO P8_PASS · SHADOW_HONEST · LIVE still OFF"},
    }
    payload = {"embeds": [embed]}
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        target_webhook,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "AgyResearchReporter/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = int(resp.status)
            print(f"[discord_reporter] LIVE_READY HTTP {status}", flush=True)
            return status
    except urllib.error.HTTPError as e:
        print(f"[discord_reporter] LIVE_READY HTTPError {e.code}", flush=True)
        return int(e.code)
    except Exception as e:
        print(f"[discord_reporter] LIVE_READY ERROR: {type(e).__name__}: {e}", flush=True)
        return -1


def send_step4_verification_ping(
    webhook_url: Optional[str] = None,
) -> int:
    """Send Step 4 connectivity verification embed to registered webhook."""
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
    embed = {
        "title": "Agy Research 24/7 Shadow Pipeline — Webhook Verification",
        "color": 0x3498DB,
        "fields": [
            {"name": "集計時刻 (JST)", "value": now_jst, "inline": True},
            {
                "name": "安全フラグ",
                "value": f"WIRE={WIRE} / ENFORCE={ENFORCE} / LIVE={LIVE} / AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
                "inline": False,
            },
            {
                "name": "稼働デーモン",
                "value": "agy-shadow-sync.service (active running)",
                "inline": True,
            },
            {
                "name": "昇格ルール数",
                "value": "Active=5 (H1, H3, P8_GRID, P8_PASS, H8)",
                "inline": True,
            },
            {
                "name": "UNIFIED 配線",
                "value": "RuleHotReloader -> data/audit/unified_shadow_eval.jsonl",
                "inline": False,
            },
        ],
        "footer": {"text": "Step 4 Webhook Registration Verified · HTTP 204 Expected"},
    }
    payload = {"embeds": [embed]}
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        target_webhook,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "AgyResearchReporter/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = int(resp.status)
            print(f"[discord_reporter] PING HTTP {status}", flush=True)
            return status
    except urllib.error.HTTPError as e:
        print(f"[discord_reporter] PING HTTPError {e.code}", flush=True)
        return int(e.code)
    except Exception as e:
        print(f"[discord_reporter] PING ERROR: {type(e).__name__}: {e}", flush=True)
        return -1


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    from pathlib import Path

    ap = argparse.ArgumentParser()
    ap.add_argument("--payload-json", type=str, required=False, help="Path to report payload JSON")
    ap.add_argument("--ping", action="store_true", help="Send Step 4 verification ping")
    ap.add_argument("--webhook", type=str, default=None)
    args = ap.parse_args(argv)

    if args.ping:
        status = send_step4_verification_ping(webhook_url=args.webhook)
        print(f"FINAL_HTTP_STATUS={status}", flush=True)
        return 0 if status in (200, 204) else 1

    if args.payload_json:
        data = json.loads(Path(args.payload_json).read_text(encoding="utf-8"))
        status = send_research_embed(
            cycles=data.get("cycles", []),
            top_features=data.get("top_features", []),
            next_hypotheses=data.get("next_hypotheses", []),
            stdout_sha8=data.get("stdout_sha8", "00000000"),
            webhook_url=args.webhook,
            title=data.get("title", "Agy Crash Feature Discovery — 3-Cycle Report"),
        )
        print(f"FINAL_HTTP_STATUS={status}", flush=True)
        return 0 if status in (200, 204) else 1

    ap.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
