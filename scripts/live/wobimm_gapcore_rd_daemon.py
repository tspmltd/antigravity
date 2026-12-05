#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Nonstop Bounded Live Auto-R&D daemon for gapcore WOBIMM LIVE.

- Never starts run_wobimm4x2_prot_live.py
- Watches gapcore bridge + signal PIDs
- Every 30 new paired_ledger trades (or 60m): evaluate --auto-tune-bounded
- LIVE processes stay up (hot-reload via live_exec_params.json)
- Hard kill / 3 consecutive rollbacks → GO=STOPPED and stop children
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, Optional

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

from scripts.research.live_execution_rd_loop import (  # noqa: E402
    GO_TELEMETRY,
    HARD_LOCKS,
    LEGACY_PAIRED_LEDGER,
    LIVE_LEDGER,
    PARAMS_PATH,
    auto_tune_bounded,
    evaluate_last_n,
    load_params,
    notify_daemon_event,
    resolve_live_trade_path,
    write_go_flag,
)

JST = timezone(timedelta(hours=9))
BRIDGE_PIDF = AG / "data" / "wobimm_gapcore_live_bridge.pid"
SIGNAL_PIDF = AG / "data" / "wobimm_gapcore_signal.pid"
DAEMON_PIDF = AG / "data" / "wobimm_gapcore_rd_daemon.pid"
DAEMON_STATE = AG / "data" / "audit" / "wobimm_gapcore_rd_daemon_state.json"
DAEMON_LOG = AG / "logs" / "wobimm_gapcore_rd_daemon.log"
GO_FLAG = AG / "data" / "GO_WOBIMM_LIVE.flag"
TARGET_TRADES = 15
MAX_MINUTES = 180
MAX_CONSEC_ROLLBACKS = 3
POLL_SEC = 20


def _log(msg: str) -> None:
    line = f"[{datetime.now(JST).isoformat()}] {msg}"
    print(line, flush=True)
    DAEMON_LOG.parent.mkdir(parents=True, exist_ok=True)
    with DAEMON_LOG.open("a", encoding="utf-8") as fp:
        fp.write(line + "\n")


def _pid_alive(path: Path) -> bool:
    try:
        pid = int(path.read_text(encoding="utf-8").strip() or "0")
    except Exception:
        return False
    if pid <= 0:
        return False
    return Path(f"/proc/{pid}").exists()


def gapcore_alive() -> bool:
    return _pid_alive(BRIDGE_PIDF) and _pid_alive(SIGNAL_PIDF)


def ledger_n() -> int:
    path = resolve_live_trade_path()
    if not path.exists():
        return 0
    with path.open("r", encoding="utf-8") as fp:
        return sum(1 for _ in fp)


def load_state() -> Dict[str, Any]:
    if not DAEMON_STATE.exists():
        return {
            "halted": False,
            "consec_rollbacks": 0,
            "total_windows": 0,
            "base_n": ledger_n(),
            "window_start_epoch": time.time(),
        }
    try:
        return json.loads(DAEMON_STATE.read_text(encoding="utf-8"))
    except Exception:
        return {"halted": False, "consec_rollbacks": 0, "total_windows": 0}


def save_state(st: Dict[str, Any]) -> None:
    DAEMON_STATE.parent.mkdir(parents=True, exist_ok=True)
    st["updated_jst"] = datetime.now(JST).isoformat()
    tmp = DAEMON_STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, DAEMON_STATE)


def stop_children(reason: str) -> None:
    write_go_flag(status="STOPPED", reason=reason, operator="gapcore_rd_daemon")
    for pf in (SIGNAL_PIDF, BRIDGE_PIDF):
        if not pf.exists():
            continue
        try:
            pid = int(pf.read_text(encoding="utf-8").strip() or "0")
            if pid > 0:
                os.kill(pid, 15)
        except Exception:
            pass
    # never touch run_wobimm4x2_prot_live
    subprocess.run(["pkill", "-f", "bin/wobimm-live-bridge"], check=False)
    subprocess.run(["pkill", "-f", "scripts/live/wobimm_gapcore_signal.py"], check=False)


def read_go_reason() -> str:
    if not GO_FLAG.exists():
        return ""
    for line in GO_FLAG.read_text(encoding="utf-8").splitlines():
        if line.startswith("reason="):
            return line.split("=", 1)[1].strip()
    return ""


def run_window_eval(n: int, why: str) -> Dict[str, Any]:
    ev = evaluate_last_n(n)
    tune = auto_tune_bounded(n=n, min_n=min(20, max(1, n)))
    action = str(tune.get("action") or "")
    payload_title = f"Bounded Live Auto-R&D · {why}"
    metrics = (ev.get("metrics") or {}) if isinstance(ev, dict) else {}
    desc = (
        f"n=`{n}` action=`{action}` cycle=`{load_params().get('cycle_id')}`\n"
        f"ev_bp=`{(metrics.get('live') or {}).get('ev_bp')}` "
        f"payoff=`{(metrics.get('live') or {}).get('payoff_ratio')}`\n"
        f"whitelist=`{(load_params().get('whitelist'))}`"
    )
    notify_daemon_event(payload_title, desc, color=0x3498DB)
    _log(f"EVAL_DONE why={why} n={n} action={action} ev_ok={ev.get('ok')}")
    return {"evaluate": ev, "tune": tune, "action": action}


def main() -> int:
    DAEMON_PIDF.write_text(str(os.getpid()), encoding="utf-8")
    st = load_state()
    st["halted"] = False
    st["halt_reason"] = ""
    st["base_n"] = ledger_n()
    st["window_start_epoch"] = time.time()
    st["consec_rollbacks"] = int(st.get("consec_rollbacks") or 0)
    save_state(st)
    write_go_flag(status="ACTIVE", reason="gapcore_live_nonstop_cycle1", operator="gapcore_rd_daemon")
    _log(
        f"DAEMON_START base_n={st['base_n']} target={TARGET_TRADES} "
        f"max_min={MAX_MINUTES} consec_rollbacks={st['consec_rollbacks']}"
    )
    notify_daemon_event(
        "[START] gapcore RD daemon (nonstop)",
        f"base_n=`{st['base_n']}` target=`{TARGET_TRADES}` max_min=`{MAX_MINUTES}`",
        color=0x2ECC71,
    )

    while True:
        if not gapcore_alive():
            _log("GAPCORE_GONE → evaluate + stop")
            new = max(1, ledger_n() - int(st.get("base_n") or 0))
            run_window_eval(new, "PROCESS_GONE")
            stop_children("gapcore_process_gone")
            st["halted"] = True
            st["halt_reason"] = "PROCESS_GONE"
            save_state(st)
            return 1

        go_reason = read_go_reason()
        if GO_FLAG.exists() and "status=STOPPED" in GO_FLAG.read_text(encoding="utf-8"):
            new = max(1, ledger_n() - int(st.get("base_n") or 0))
            run_window_eval(new, f"GO_STOPPED:{go_reason}")
            stop_children(f"go_stopped:{go_reason}")
            st["halted"] = True
            st["halt_reason"] = go_reason or "GO_STOPPED"
            save_state(st)
            return 0

        cur = ledger_n()
        new = cur - int(st.get("base_n") or 0)
        elapsed_min = (time.time() - float(st.get("window_start_epoch") or time.time())) / 60.0
        _log(f"TICK new={new}/{TARGET_TRADES} elap_min={elapsed_min:.1f} ledger_n={cur}")

        due_trades = new >= TARGET_TRADES
        due_time = elapsed_min >= MAX_MINUTES
        if due_trades or due_time:
            why = "TARGET_TRADES" if due_trades else "MAX_MINUTES"
            n = TARGET_TRADES if due_trades else max(1, new)
            result = run_window_eval(n, why)
            action = str(result.get("action") or "")
            st["total_windows"] = int(st.get("total_windows") or 0) + 1
            if action == "AUTO_EXEC_ROLLBACK" or action.endswith("ROLLBACK"):
                st["consec_rollbacks"] = int(st.get("consec_rollbacks") or 0) + 1
            elif action == "TUNE_APPLIED":
                st["consec_rollbacks"] = 0
            elif action in ("VERIFIED_PASS", "NEED_MORE_DATA", "SKIP"):
                pass  # keep counter

            if int(st.get("consec_rollbacks") or 0) >= MAX_CONSEC_ROLLBACKS:
                _log(f"HALT consec_rollbacks={st['consec_rollbacks']}")
                notify_daemon_event(
                    "Daemon HALT · MAX_CONSEC_ROLLBACKS",
                    f"consec_rollbacks=`{st['consec_rollbacks']}`",
                    color=0xE74C3C,
                )
                stop_children("max_consec_rollbacks_3")
                st["halted"] = True
                st["halt_reason"] = "MAX_CONSEC_ROLLBACKS"
                save_state(st)
                return 0

            # Nonstop: reset window counters, keep LIVE running (params hot-reloaded).
            st["base_n"] = ledger_n()
            st["window_start_epoch"] = time.time()
            save_state(st)
            _log(
                f"WINDOW_CONTINUE base_n={st['base_n']} consec_rollbacks={st['consec_rollbacks']} "
                f"params={PARAMS_PATH}"
            )

        time.sleep(POLL_SEC)


if __name__ == "__main__":
    raise SystemExit(main())
