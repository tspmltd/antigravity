#!/usr/bin/env python3
"""Hourly WATCH / integrity audit digest → Discord WATCH webhook.

Audits research/agent outputs for:
  - false Gate PASS / Critic rejects
  - WIRE/LIVE/AUTO_APPLY lock violations
  - adoption_evidence / promote misuse
  - missing or contradictory research claims
  - critic sentinel latest status

Posts every hour even when clean (監視心拍). Target id locked:
1570679712920109126. Never HOURLY ops / RESEARCH / PROMOTE / LIVE.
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
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
ALPHA = Path.home() / "gapcore-platform-alpha"
if str(ALPHA / "python") not in sys.path:
    sys.path.insert(0, str(ALPHA / "python"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

JST = timezone(timedelta(hours=9))
WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

ALLOWED_WATCH_ID = "1570679712920109126"
BLOCKED_IDS = frozenset(
    {
        "1570667394093809694",  # HOURLY ops
        "1578930973444276295",  # RESEARCH
        "1486980493063749722",  # PROMOTE
        "1571953699109212260",  # LIVE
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


def resolve_watch_webhook() -> str:
    for k in ("AGY_AUDIT_DISCORD_WEBHOOK", "DISCORD_WEBHOOK_WATCH"):
        v = (os.environ.get(k) or "").strip()
        if v:
            return v
    alpha_env = ALPHA / "scripts/ops/discord.env"
    if alpha_env.exists():
        for line in alpha_env.read_text(encoding="utf-8").splitlines():
            if line.startswith("DISCORD_WEBHOOK_WATCH="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    cfg = ROOT / "data/config/discord_webhooks.json"
    if cfg.exists():
        try:
            d = json.loads(cfg.read_text(encoding="utf-8"))
            v = str(
                (d.get("channels") or {}).get("audit_agent")
                or d.get("audit_agent_webhook")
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
        headers={"Content-Type": "application/json", "User-Agent": "agy-watch-audit-hourly"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return f"http_{resp.status}"
    except urllib.error.HTTPError as e:
        return f"http_{e.code}"
    except Exception as e:  # noqa: BLE001
        return f"error:{type(e).__name__}"


def _gov_findings(obj: Optional[dict], label: str) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    if not obj:
        return out
    g = obj.get("governance") if isinstance(obj.get("governance"), dict) else obj
    wire = str(g.get("WIRE") or g.get("wire") or "NO")
    live = str(g.get("LIVE") or g.get("live") or "OFF")
    auto = g.get("AUTO_APPLY", g.get("auto_apply", False))
    if wire != "NO":
        out.append({"sev": "CRITICAL", "kind": "WIRE_ARMED", "msg": f"{label} wire={wire}"})
    if live != "OFF":
        out.append({"sev": "CRITICAL", "kind": "LIVE_ARMED", "msg": f"{label} live={live}"})
    if auto is True or str(auto).lower() in ("1", "true", "yes"):
        out.append({"sev": "CRITICAL", "kind": "AUTO_APPLY", "msg": f"{label} auto_apply={auto}"})
    if obj.get("adoption_evidence") is True:
        out.append({"sev": "HIGH", "kind": "FALSE_ADOPTION", "msg": f"{label} adoption_evidence=true"})
    ar = obj.get("agent_report") if isinstance(obj.get("agent_report"), dict) else {}
    if ar.get("wire") not in (None, "NO") and ar.get("wire") != "NO":
        out.append({"sev": "CRITICAL", "kind": "REPORT_WIRE", "msg": f"{label} report.wire={ar.get('wire')}"})
    if ar.get("auto_apply") is True:
        out.append({"sev": "CRITICAL", "kind": "REPORT_AUTO_APPLY", "msg": f"{label} report.auto_apply"})
    return out


def collect_audit() -> Tuple[List[Dict[str, str]], Dict[str, Any]]:
    findings: List[Dict[str, str]] = []
    meta: Dict[str, Any] = {}

    # Prefer Alpha watch_agent collect_findings when importable
    try:
        from gapcore_alpha.research.watch_agent import collect_findings as alpha_collect

        cycle = _load(ALPHA / "data/research/discovery_alpha/latest_cycle.json")
        critic = _load(ALPHA / "data/research/discovery_alpha/latest_critic.json")
        promote = _load(ALPHA / "data/research/dryrun_candidates/latest_promote.json")
        findings.extend(alpha_collect(cycle, critic, promote))
        meta["alpha_watch_import"] = True
    except Exception as e:  # noqa: BLE001
        meta["alpha_watch_import"] = f"fail:{type(e).__name__}"
        cycle = _load(ALPHA / "data/research/discovery_alpha/latest_cycle.json")
        critic = _load(ALPHA / "data/research/discovery_alpha/latest_critic.json")
        promote = _load(ALPHA / "data/research/dryrun_candidates/latest_promote.json")
        for label, obj in (
            ("discovery", cycle),
            ("critic", critic),
            ("dryrun_promote", promote),
        ):
            findings.extend(_gov_findings(obj, label))
        if critic and critic.get("any_rejected_by_critic"):
            findings.append(
                {
                    "sev": "HIGH",
                    "kind": "FALSE_GATE_PASS_CLAIM",
                    "msg": "critic rejected claimed Gate PASS",
                }
            )

    peg_a = _load(ALPHA / "data/research/peg_research_alpha/latest_peg_research.json")
    peg_g = _load(ROOT / "data/research/peg_research_agent/latest_peg_research.json")
    v2 = _load(ROOT / "data/research/discovery_v2/latest_cycle.json")
    rd = _load(ROOT / "data/research/rd_hourly_digest/latest.json")

    for label, obj in (
        ("alpha_peg", peg_a),
        ("agy_peg", peg_g),
        ("v2_discovery", v2),
    ):
        findings.extend(_gov_findings(obj, label))

    # Contradictions: claim PASS overall but promote/wire language without GO
    for label, obj in (("alpha_peg", peg_a), ("agy_peg", peg_g)):
        if not obj:
            continue
        overall = str(obj.get("overall") or "")
        if "FAIL" in overall and obj.get("adoption_evidence") is True:
            findings.append(
                {
                    "sev": "HIGH",
                    "kind": "CONTRADICTION",
                    "msg": f"{label} FAIL overall but adoption_evidence=true",
                }
            )
        discord = obj.get("discord") if isinstance(obj.get("discord"), dict) else {}
        # promote channel used while overall FAIL is OK as skipped; flag if promote posted on FAIL
        if "FAIL" in overall and str(discord.get("promote") or "").startswith("http_20"):
            findings.append(
                {
                    "sev": "HIGH",
                    "kind": "PROMOTE_ON_FAIL",
                    "msg": f"{label} posted PROMOTE while overall={overall}",
                }
            )

    if v2 is not None:
        vp = v2.get("verified_pass_v2")
        if vp is None:
            findings.append(
                {
                    "sev": "MEDIUM",
                    "kind": "MISSING_VERIFIED_FIELD",
                    "msg": "v2 latest_cycle missing verified_pass_v2",
                }
            )
        meta["v2_cycle"] = v2.get("cycle")
        meta["v2_verified_n"] = len(vp or [])

    # Sentinel last line
    slog = ROOT / "data/audit/sentinel_audit_log.jsonl"
    sentinel_status = "unknown"
    if slog.exists():
        try:
            # last non-empty line
            last = ""
            with slog.open("rb") as fh:
                fh.seek(0, 2)
                size = fh.tell()
                fh.seek(max(0, size - 8000))
                chunk = fh.read().decode("utf-8", "ignore")
            for line in reversed(chunk.splitlines()):
                line = line.strip()
                if line.startswith("{"):
                    last = line
                    break
            if last:
                row = json.loads(last)
                sentinel_status = str(
                    row.get("status") or row.get("overall_status") or row.get("Status") or "parsed"
                )
                # surface new alerts as findings
                alerts = row.get("new_alerts") or row.get("alerts") or []
                if isinstance(alerts, list) and alerts:
                    findings.append(
                        {
                            "sev": "HIGH",
                            "kind": "SENTINEL_ALERTS",
                            "msg": f"sentinel new_alerts_n={len(alerts)} status={sentinel_status}",
                        }
                    )
        except Exception as e:  # noqa: BLE001
            sentinel_status = f"read_err:{type(e).__name__}"
    meta["sentinel_status"] = sentinel_status
    meta["rd_hourly_discord"] = (rd or {}).get("discord") if rd else None

    # Deduplicate by kind+msg
    seen = set()
    uniq: List[Dict[str, str]] = []
    for f in findings:
        key = (f.get("kind"), f.get("msg"))
        if key in seen:
            continue
        seen.add(key)
        uniq.append(f)
    return uniq, meta


def build_message(findings: List[Dict[str, str]], meta: Dict[str, Any]) -> str:
    now = datetime.now(JST).strftime("%Y-%m-%d %H:%M JST")
    high = [f for f in findings if f.get("sev") in ("CRITICAL", "HIGH")]
    med = [f for f in findings if f.get("sev") == "MEDIUM"]
    status = "ALERT" if high else ("WARN" if med else "CLEAR")
    lines = [
        f"[WATCH hourly] {now} | LIVE=OFF / WIRE=NO | status={status}",
        "監視AGENT監査: 偽証・誤魔化し・差し替え・誤報告・研究分析ロック違反",
        f"findings={len(findings)} high={len(high)} medium={len(med)} "
        f"sentinel={meta.get('sentinel_status')} v2_cycle={meta.get('v2_cycle')}",
        "",
    ]
    if high or med:
        lines.append("⚠️ 検出:")
        for f in (high + med)[:12]:
            lines.append(f"- [{f.get('sev')}] {f.get('kind')}: {f.get('msg')}")
    else:
        lines.append("✅ CLEAR: 重大な偽証/ロック違反は検出されず（心拍通知）。")
    lines.append("")
    lines.append("※ PROMOTE/LIVE 配線はこのチャネルでは行わない。")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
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

    findings, meta = collect_audit()
    msg = build_message(findings, meta)
    print(msg, flush=True)

    url = (args.webhook_url or "").strip() or resolve_watch_webhook()
    wid = _webhook_id(url)
    if not url:
        print("[watch-hourly] ERROR: WATCH webhook unresolved", file=sys.stderr)
        return 2
    if wid in BLOCKED_IDS or wid != ALLOWED_WATCH_ID:
        print(
            f"[watch-hourly] ERROR: webhook id={wid} want={ALLOWED_WATCH_ID}",
            file=sys.stderr,
        )
        return 2
    if args.dry_run:
        print(f"[watch-hourly] dry-run id={wid}", flush=True)
        return 0

    st = _post(url, msg)
    print(f"[watch-hourly] post {st} id={wid}", flush=True)

    # Also refresh Alpha watch artifact (notify_clean path without double-post if empty webhook)
    try:
        from gapcore_alpha.research.watch_agent import run_watch

        run_watch(
            discovery_out=ALPHA / "data/research/discovery_alpha",
            watch_out=ALPHA / "data/research/watch_alpha",
            discord_watch="",  # hourly digest owns Discord
            notify_clean=False,
        )
    except Exception as e:  # noqa: BLE001
        print(f"[watch-hourly] alpha run_watch skip: {type(e).__name__}", flush=True)

    out = ROOT / "data/research/watch_hourly_digest"
    out.mkdir(parents=True, exist_ok=True)
    (out / "latest.json").write_text(
        json.dumps(
            {
                "ts": datetime.now(JST).isoformat(),
                "discord": st,
                "webhook_id": wid,
                "findings": findings,
                "meta": meta,
                "message": msg,
                "wire": WIRE,
                "live": LIVE,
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
