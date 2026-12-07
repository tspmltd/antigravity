#!/usr/bin/env python3
"""Hourly R&D agent status digest → Discord RESEARCH (昇格なしでも毎時通知).

Collects Alpha discovery/critic/dryrun_promote/peg + Agy peg/v2-discovery
latest artifacts and posts a compact status. WIRE=NO LIVE=OFF.

Target webhook id (locked): 1578930973444276295 (agent_研究開発)
Never posts to HOURLY ops / LIVE / WATCH / PROMOTE from this script.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
ALPHA = Path.home() / "gapcore-platform-alpha"
JST = timezone(timedelta(hours=9))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

ALLOWED_RESEARCH_ID = "1578930973444276295"
BLOCKED_IDS = frozenset(
    {
        "1570667394093809694",  # HOURLY ops
        "1571953699109212260",  # LIVE
        "1570679712920109126",  # WATCH
        "1486980493063749722",  # PROMOTE
    }
)


def _load(path: Path) -> Optional[dict]:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _webhook_id(url: str) -> str:
    try:
        return url.rstrip("/").split("/")[-2]
    except Exception:
        return ""


def resolve_research_webhook() -> str:
    for k in ("AGY_RESEARCH_DISCORD_WEBHOOK", "DISCORD_WEBHOOK_RESEARCH"):
        v = (os.environ.get(k) or "").strip()
        if v:
            return v
    # Alpha local discord.env (gitignored) as secondary
    alpha_env = ALPHA / "scripts" / "ops" / "discord.env"
    if alpha_env.exists():
        for line in alpha_env.read_text(encoding="utf-8").splitlines():
            if line.startswith("DISCORD_WEBHOOK_RESEARCH="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    cfg = ROOT / "data" / "config" / "discord_webhooks.json"
    if cfg.exists():
        try:
            d = json.loads(cfg.read_text(encoding="utf-8"))
            v = str(
                d.get("agent_research_webhook")
                or (d.get("channels") or {}).get("agy_research")
                or ""
            ).strip()
            if v:
                return v
        except Exception:
            pass
    return ""


def _post(url: str, content: str) -> str:
    body = json.dumps({"content": content[:1800]}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "agy-research-agents-hourly"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return f"http_{resp.status}"
    except urllib.error.HTTPError as e:
        return f"http_{e.code}"
    except Exception as e:  # noqa: BLE001
        return f"error:{type(e).__name__}"


def _alpha_lines() -> List[str]:
    lines: List[str] = []
    cycle = _load(ALPHA / "data/research/discovery_alpha/latest_cycle.json")
    critic = _load(ALPHA / "data/research/discovery_alpha/latest_critic.json")
    promote = _load(ALPHA / "data/research/dryrun_candidates/latest_promote.json")
    peg = _load(ALPHA / "data/research/peg_research_alpha/latest_peg_research.json")
    watch = _load(ALPHA / "data/research/watch_alpha/latest_watch.json")

    if cycle:
        ar = cycle.get("agent_report") or {}
        s2 = cycle.get("stage2") or {}
        lines.append(
            f"• alpha-discovery cycle={cycle.get('cycle')} "
            f"verdict={ar.get('verdict')} gate_pass={s2.get('any_gate_v2_pass')} "
            f"wire={ar.get('wire', 'NO')}"
        )
    else:
        lines.append("• alpha-discovery: (no latest_cycle.json)")

    if critic:
        ar = critic.get("agent_report") or {}
        lines.append(
            f"• alpha-critic verdict={ar.get('verdict')} "
            f"rejected={critic.get('any_rejected_by_critic')}"
        )
    if promote:
        ar = promote.get("agent_report") or {}
        lines.append(
            f"• alpha-dryrun-promote cycle={promote.get('source_cycle')} "
            f"verdict={ar.get('verdict')} newly={promote.get('newly_added_n')} "
            f"active={promote.get('active_n')} pass_seen={promote.get('pass_seen_n')}"
        )
    if peg:
        ar = peg.get("agent_report") or {}
        lines.append(
            f"• alpha-peg-research overall={peg.get('overall')} "
            f"verdict={ar.get('verdict')} peg_wire=FORBIDDEN"
        )
    if watch:
        lines.append(
            f"• alpha-watch misconduct_n={watch.get('misconduct_n')} "
            f"verdict={(watch.get('agent_report') or {}).get('verdict')}"
        )
    return lines


def _agy_lines() -> List[str]:
    lines: List[str] = []
    peg = _load(ROOT / "data/research/peg_research_agent/latest_peg_research.json")
    v2 = _load(ROOT / "data/research/discovery_v2/latest_cycle.json")
    if peg:
        lines.append(
            f"• agy-peg-research overall={peg.get('overall')} "
            f"wire=NO live=OFF peg_wire=FORBIDDEN"
        )
    else:
        lines.append("• agy-peg-research: (no latest)")
    if v2:
        vp = v2.get("verified_pass_v2") or []
        names = ", ".join(str(x.get("name")) for x in vp[:5]) if vp else "none"
        lines.append(
            f"• agy-v2-discovery Cycle #{v2.get('cycle')} "
            f"VERIFIED_PASS_V2: {names} ts={v2.get('ts')}"
        )
    else:
        lines.append("• agy-v2-discovery: (no latest_cycle.json)")
    return lines


def build_message() -> str:
    now = datetime.now(JST).strftime("%Y-%m-%d %H:%M JST")
    lines = [
        f"[R&D hourly] {now} | LIVE=OFF / WIRE=NO / ENFORCE=0",
        "研究・昇格アラート状態（PASSなしでも毎時通知 / 昇格≠LIVE配線）:",
        "",
        "【Alpha】",
        *_alpha_lines(),
        "",
        "【Feeder/antigravity】",
        *_agy_lines(),
        "",
        "昇格・配線: Gate/VERIFIED が出るまで見送り（PROMOTE は候補時のみ別チャネル）。",
    ]
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    # load dotenv lightly
    envp = ROOT / ".env"
    if envp.exists():
        for line in envp.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--webhook-url", default="")
    args = ap.parse_args(argv)

    msg = build_message()
    print(msg, flush=True)
    url = (args.webhook_url or "").strip() or resolve_research_webhook()
    wid = _webhook_id(url)
    if not url:
        print("[rd-hourly] ERROR: research webhook unresolved", file=sys.stderr)
        return 2
    if wid in BLOCKED_IDS:
        print(f"[rd-hourly] ERROR: blocked webhook id={wid}", file=sys.stderr)
        return 2
    if wid != ALLOWED_RESEARCH_ID:
        print(
            f"[rd-hourly] ERROR: research id={wid} want={ALLOWED_RESEARCH_ID}",
            file=sys.stderr,
        )
        return 2
    if args.dry_run:
        print(f"[rd-hourly] dry-run id={wid}", flush=True)
        return 0
    st = _post(url, msg)
    print(f"[rd-hourly] post {st} id={wid}", flush=True)
    out = ROOT / "data" / "research" / "rd_hourly_digest"
    out.mkdir(parents=True, exist_ok=True)
    (out / "latest.json").write_text(
        json.dumps(
            {
                "ts": datetime.now(JST).isoformat(),
                "discord": st,
                "webhook_id": wid,
                "wire": WIRE,
                "live": LIVE,
                "message": msg,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return 0 if st.startswith("http_20") else 1


if __name__ == "__main__":
    raise SystemExit(main())
