#!/usr/bin/env python3
"""Hourly + on-demand system status (CPU/MEM/DISK/PIDs) → Discord ALERT.

Covers Feeder (antigravity) + Alpha SHADOW node health. WIRE=NO LIVE=OFF.
Target webhook id locked: 1578932154514018325.
Never posts to RESEARCH / HOURLY ops / WATCH / PROMOTE / LIVE trading.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
ALPHA = Path.home() / "gapcore-platform-alpha"
JST = timezone(timedelta(hours=9))

WIRE = "NO"
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and LIVE == "OFF" and AUTO_APPLY_LIVE is False

ALLOWED_ALERT_ID = "1578932154514018325"
BLOCKED = frozenset(
    {
        "1570667394093809694",
        "1578930973444276295",
        "1570679712920109126",
        "1486980493063749722",
        "1571953699109212260",
        "1578671986270273566",
    }
)

# Process patterns only (do not hard-code PIDs — restarts invalidate them).
# This script never restarts processes.
WATCH = [
    ("feeder", "", "market_feeder_service"),
    ("RT100", "", "runtime100.py --mode shadow"),
    ("Alpha", "", "bin/alpha-shadow"),
    ("watchdog", "", "antigravity.risk_guard.watchdog"),
]


def _webhook_id(url: str) -> str:
    try:
        return url.rstrip("/").split("/")[-2]
    except Exception:
        return ""


def resolve_alert_webhook() -> str:
    for k in ("DISCORD_WEBHOOK_ALERT", "DISCORD_ALERT_WEBHOOK_URL", "AGY_ALERT_DISCORD_WEBHOOK"):
        v = (os.environ.get(k) or "").strip()
        if v:
            return v
    alpha_env = ALPHA / "scripts/ops/discord.env"
    if alpha_env.exists():
        for line in alpha_env.read_text(encoding="utf-8").splitlines():
            if line.startswith("DISCORD_WEBHOOK_ALERT="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _post(url: str, content: str) -> str:
    body = json.dumps({"content": content[:1800]}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "agy-system-status-hourly"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return f"http_{resp.status}"
    except urllib.error.HTTPError as e:
        return f"http_{e.code}"
    except Exception as e:  # noqa: BLE001
        return f"error:{type(e).__name__}"


def _load1() -> float:
    try:
        with open("/proc/loadavg", encoding="utf-8") as f:
            return float(f.read().split()[0])
    except Exception:
        return -1.0


def _read_proc_stat() -> Tuple[int, int]:
    with open("/proc/stat", encoding="utf-8") as f:
        parts = f.readline().split()
    vals = [int(x) for x in parts[1:]]
    total = sum(vals)
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return total, idle


def _cpu_pct() -> float:
    try:
        import psutil  # type: ignore

        return float(psutil.cpu_percent(interval=0.5))
    except Exception:
        pass
    try:
        import time

        t0, i0 = _read_proc_stat()
        time.sleep(0.4)
        t1, i1 = _read_proc_stat()
        dt = t1 - t0
        if dt <= 0:
            return 0.0
        return max(0.0, min(100.0, (1.0 - (i1 - i0) / dt) * 100.0))
    except Exception:
        return -1.0


def _mem() -> Dict[str, float]:
    try:
        import psutil  # type: ignore

        vm = psutil.virtual_memory()
        return {
            "used_pct": float(vm.percent),
            "free_gb": float(vm.available) / (1024**3),
            "total_gb": float(vm.total) / (1024**3),
        }
    except Exception:
        pass
    try:
        info = {}
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                k, v = line.split(":", 1)
                info[k] = int(v.strip().split()[0]) * 1024
        total = info.get("MemTotal", 0)
        avail = info.get("MemAvailable", info.get("MemFree", 0))
        used = total - avail
        return {
            "used_pct": (used / total * 100.0) if total else 0.0,
            "free_gb": avail / (1024**3),
            "total_gb": total / (1024**3),
        }
    except Exception:
        return {"used_pct": -1.0, "free_gb": -1.0, "total_gb": -1.0}


def _disk(path: str = "/home/azureuser") -> Dict[str, float]:
    total, used, free = shutil.disk_usage(path)
    return {
        "used_pct": (used / total * 100.0) if total else 0.0,
        "free_gb": free / (1024**3),
        "total_gb": total / (1024**3),
    }


def _pid_alive(pid: str) -> bool:
    if not pid:
        return False
    return Path(f"/proc/{pid}").exists()


def _pgrep(pattern: str) -> List[Tuple[str, str]]:
    try:
        out = subprocess.check_output(
            ["pgrep", "-af", pattern], text=True, stderr=subprocess.DEVNULL
        )
    except Exception:
        return []
    rows = []
    for line in out.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2:
            rows.append((parts[0], parts[1][:120]))
    return rows


def collect() -> Dict[str, Any]:
    cpu = _cpu_pct()
    mem = _mem()
    disk = _disk()
    load1 = _load1()
    procs = {}
    for name, expect_pid, pattern in WATCH:
        alive_expect = _pid_alive(expect_pid) if expect_pid else False
        matches = _pgrep(pattern)
        procs[name] = {
            "expect_pid": expect_pid or None,
            "expect_alive": alive_expect,
            "matches": [{"pid": p, "cmd": c} for p, c in matches[:3]],
            "ok": alive_expect or bool(matches),
        }
    level = "normal"
    triggers: List[str] = []
    if cpu >= 95 or mem["used_pct"] >= 92 or disk["used_pct"] >= 92:
        level = "critical"
    elif cpu >= 85 or mem["used_pct"] >= 85 or disk["used_pct"] >= 85 or load1 >= 4.0:
        level = "warning"
    if cpu >= 85:
        triggers.append(f"CPU高負荷逼迫: {cpu:.1f}%")
    if mem["used_pct"] >= 85:
        triggers.append(
            f"メモリ逼迫: {mem['used_pct']:.1f}% (空き: {mem['free_gb']:.2f} GB)"
        )
    if disk["used_pct"] >= 85:
        triggers.append(
            f"ディスク使用率逼迫: {disk['used_pct']:.1f}% (空き: {disk['free_gb']:.1f} GB)"
        )
    if load1 >= 4.0:
        triggers.append(f"load1逼迫: {load1:.2f}")
    for name, info in procs.items():
        if not info["ok"]:
            triggers.append(f"PID欠落: {name} expect={info['expect_pid']}")
            if level == "normal":
                level = "warning"
    return {
        "cpu_pct": cpu,
        "mem": mem,
        "disk": disk,
        "load1": load1,
        "procs": procs,
        "level": level,
        "triggers": triggers,
    }


def build_message(data: Dict[str, Any], *, force_alert: bool) -> str:
    now = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S")
    level = data["level"]
    if level == "critical":
        title = "🚨 【システム圧迫緊急警報】Antigravity Azure Node 負荷逼迫"
    elif level == "warning":
        title = "⚠️ 【システム圧迫注意報】Antigravity Azure Node 高負荷検知"
    else:
        title = "🟢 【システム状況】Feeder+Alpha Node 心拍"
    lines = [
        title,
        f"発生時刻: {now}",
        "サーバー: Antigravity Azure Node (Feeder + Alpha)",
        "━━━━━━━━━━━━━━━━━━━━━",
        f"level={level} LIVE=OFF WIRE=NO",
        "",
        "⚡ CPU / Load",
        f"CPU: {data['cpu_pct']:.1f}% · load1={data['load1']:.2f}",
        "",
        "🧠 メモリ",
        f"使用率: {data['mem']['used_pct']:.1f}% "
        f"(空き: {data['mem']['free_gb']:.2f} GB / {data['mem']['total_gb']:.1f} GB)",
        "",
        "💾 ディスク",
        f"使用率: {data['disk']['used_pct']:.1f}% (空き: {data['disk']['free_gb']:.1f} GB)",
        "",
        "🔧 PID / プロセス",
    ]
    for name, info in data["procs"].items():
        mark = "ACTIVE" if info["ok"] else "MISSING"
        pid = info["expect_pid"] or (
            info["matches"][0]["pid"] if info["matches"] else "?"
        )
        lines.append(f"• {name}: {mark} pid={pid}")
    if data["triggers"]:
        lines += ["", "検知トリガー:"]
        for t in data["triggers"]:
            lines.append(f"• ❗ {t}")
    elif force_alert or level == "normal":
        lines += ["", "検知トリガー:", "• （なし / 心拍通知）"]
    lines += ["", "※ 本スクリプトは feeder/RT100/Alpha を停止・再起動しません。"]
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
    ap.add_argument("--only-if-pressure", action="store_true")
    ap.add_argument("--webhook-url", default="")
    args = ap.parse_args(argv)

    data = collect()
    if args.only_if_pressure and data["level"] == "normal":
        print("[sys-hourly] skip normal (only-if-pressure)", flush=True)
        return 0

    msg = build_message(data, force_alert=not args.only_if_pressure)
    print(msg, flush=True)
    url = (args.webhook_url or "").strip() or resolve_alert_webhook()
    wid = _webhook_id(url)
    if not url or wid != ALLOWED_ALERT_ID or wid in BLOCKED:
        print(f"[sys-hourly] ERROR webhook id={wid} want={ALLOWED_ALERT_ID}", flush=True)
        return 2
    if args.dry_run:
        print(f"[sys-hourly] dry-run id={wid}", flush=True)
        return 0
    st = _post(url, msg)
    print(f"[sys-hourly] post {st} id={wid}", flush=True)
    out = ROOT / "data/research/system_status_hourly"
    out.mkdir(parents=True, exist_ok=True)
    (out / "latest.json").write_text(
        json.dumps(
            {
                "ts": datetime.now(JST).isoformat(),
                "discord": st,
                "webhook_id": wid,
                "data": data,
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
