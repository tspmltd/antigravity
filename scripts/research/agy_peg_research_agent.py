#!/usr/bin/env python3
"""Agy/Feeder PEG-only research agent — digest + Discord RESEARCH/PROMOTE.

WIRE=NO LIVE=OFF AUTO_APPLY=OFF. Does not mutate ledger/LUT or restart processes.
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
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY == "OFF"

SIG = ROOT / "data" / "research" / "signal_interaction"
JST = timezone(timedelta(hours=9))
RESEARCH_IDS = frozenset({"1578930973444276295", "1570667394093809694"})
PROMOTE_ID = "1486980493063749722"
WATCH_ID = "1570679712920109126"


def _webhook_id(url: str) -> str:
    try:
        return url.rstrip("/").split("/")[-2]
    except Exception:
        return ""


def _resolve(keys: tuple[str, ...], cfg_keys: tuple[str, ...] = ()) -> str:
    for k in keys:
        v = (os.environ.get(k) or "").strip()
        if v:
            return v
    cfg_p = ROOT / "data" / "config" / "discord_webhooks.json"
    if cfg_p.exists():
        try:
            cfg = json.loads(cfg_p.read_text(encoding="utf-8"))
            ch = cfg.get("channels") or {}
            for k in cfg_keys:
                v = str(ch.get(k) or cfg.get(k) or "").strip()
                if v:
                    return v
        except Exception:
            pass
    return ""


def _post(url: str, content: str) -> str:
    if not url:
        return "skipped_empty"
    body = json.dumps({"content": content[:1800]}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "agy-peg-research"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return f"http_{resp.status}"
    except urllib.error.HTTPError as e:
        return f"http_{e.code}"
    except Exception as e:  # noqa: BLE001
        return f"error:{type(e).__name__}"


def _load_stem(stem: str) -> Dict[str, Any]:
    js = SIG / f"{stem}.json"
    md = SIG / f"{stem}.md"
    ent: Dict[str, Any] = {"stem": stem, "json": js.exists(), "md": md.exists()}
    if js.exists():
        try:
            d = json.loads(js.read_text(encoding="utf-8"))
            for k in ("overall", "verdict", "selection", "promote"):
                if k in d:
                    ent[k] = d[k]
            if isinstance(d.get("summary"), dict):
                ent["overall"] = d["summary"].get("overall", ent.get("overall"))
        except Exception as e:  # noqa: BLE001
            ent["json_err"] = type(e).__name__
    if md.exists():
        for line in md.read_text(encoding="utf-8", errors="ignore").splitlines()[:12]:
            if "overall" in line.lower() or "FAIL_" in line:
                ent["md_line"] = line.strip()[:220]
                break
    return ent


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out-dir", type=Path, default=ROOT / "data" / "research" / "peg_research_agent")
    ap.add_argument(
        "--run-cf",
        action="store_true",
        help="Required for fresh verdict: run placement_cf.py (no static FAIL echo)",
    )
    ap.add_argument("--max-hours", type=int, default=24)
    args = ap.parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)

    run_info: Dict[str, Any] = {"ran": False, "reason": "skipped"}
    if args.run_cf:
        import subprocess

        script = ROOT / "scripts" / "research" / "placement_cf.py"
        py = ROOT / "venv" / "bin" / "python3"
        try:
            proc = subprocess.run(
                [
                    "nice",
                    "-n",
                    "19",
                    "ionice",
                    "-c",
                    "3",
                    str(py),
                    "-u",
                    str(script),
                    "--run-cf",
                    "--max-hours",
                    str(args.max_hours),
                ],
                cwd=str(ROOT),
                capture_output=True,
                text=True,
                timeout=600,
                check=False,
            )
            run_info = {
                "ran": True,
                "exit": proc.returncode,
                "stdout_tail": (proc.stdout or "")[-400:],
            }
        except Exception as e:  # noqa: BLE001
            run_info = {"ran": False, "reason": type(e).__name__}

    stems = [
        "placement_cf",
        "cf_ticks_pfill_ev_grid",
        "imp_val_repeg_modeld_tfoh",
        "modeld_b1_queue_observe",
        "peg_alpha_bt",
        "peg_alpha_v1_bt",
        "peg_alpha_v2_ablation",
    ]
    arts = {s: _load_stem(s) for s in stems}

    overall: Optional[str] = None
    if args.run_cf:
        pc = arts.get("placement_cf") or {}
        overall = pc.get("overall")
        if overall is None:
            line = str(pc.get("md_line") or "")
            if "FAIL_NO_CANDIDATE_PASS" in line:
                overall = "FAIL_NO_CANDIDATE_PASS"
            elif "PASS" in line:
                overall = "PASS_HINT"
            elif "NEED_L2" in line:
                overall = "NEED_L2_COLUMNS"
        if overall is None:
            overall = "NEED_MORE"
    else:
        # P3: do not re-post stale 12/7 FAIL without recompute.
        overall = "STALE_NO_RECOMPUTE"

    any_pass = bool(overall) and "FAIL" not in str(overall) and "PASS" in str(overall)
    if overall in ("FAIL_NO_CANDIDATE_PASS", "STALE_NO_RECOMPUTE", "NEED_L2_COLUMNS", None):
        any_pass = False

    research = _resolve(
        ("AGY_RESEARCH_DISCORD_WEBHOOK", "DISCORD_WEBHOOK_RESEARCH"),
        ("agy_research", "agy_research_webhook", "agent_research_webhook"),
    )
    promote = _resolve(
        ("AGY_PROMOTE_DISCORD_WEBHOOK", "DISCORD_WEBHOOK_PROMOTE", "AGY_DRYRUN_WEBHOOK"),
        ("promote", "promote_webhook", "unified_dryrun_webhook"),
    )
    if research and _webhook_id(research) not in RESEARCH_IDS:
        research = ""
    if promote and _webhook_id(promote) != PROMOTE_ID:
        promote = ""

    msg = (
        f"[agy-peg-research] overall={overall} any_pass={any_pass} run_cf={bool(args.run_cf)} "
        f"wire=NO live=OFF peg_wire=FORBIDDEN ts={datetime.now(JST).isoformat()}"
    )
    discord = {
        "research": _post(research, msg) if args.run_cf else "skipped_stale",
        "promote": (
            _post(promote, f"[agy-昇格候補/PEG] {msg} ≠LIVE_GO")
            if any_pass
            else "skipped"
        ),
    }
    payload = {
        "timestamp": datetime.now(JST).isoformat(),
        "governance": {
            "WIRE": WIRE,
            "LIVE": LIVE,
            "AUTO_APPLY": AUTO_APPLY,
            "ENFORCE": ENFORCE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            "peg_wire": "FORBIDDEN",
            "adoption_evidence": False,
        },
        "overall": overall,
        "run_cf": run_info,
        "artifacts": arts,
        "discord": discord,
        "watch_channel_id_for_misconduct": WATCH_ID,
    }
    (args.out_dir / "latest_peg_research.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "ok": True,
                "overall": overall,
                "run_cf": bool(args.run_cf),
                "discord": discord,
                "wire": WIRE,
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
