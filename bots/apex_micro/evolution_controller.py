#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""APEX_MICRO 24/7 self-evolution controller (SHADOW only).

Baseline (B-1): Unified main PROT winners (not PegTrail P8_PASS):
  WOBIMM4x2_PROT / MS1x2_PROT as FROZEN Lane-A reference.
Loops every --interval-sec (default 900 = 15m):
  1) Degradation brake vs Unified baseline PF
  2) Optional Phase8 re-calibration (nice/ionice) — PegTrail remains SHADOW observer
  3) Hypothesis backlog nudge toward Unified A/B Δbp

NEVER sets LIVE=ON. WIRE=NO. Does not touch /opt/agy/live.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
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
)

AG = Path(__file__).resolve().parents[2]
RULES = AG / "bots" / "apex_micro" / "config" / "active_alpha_rules.json"
LEDGER = AG / "data" / "audit" / "experiment_ledger.jsonl"
UNIFIED_LEDGER = AG / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
SCORECARD = AG / "data" / "mm_research" / "apex_micro" / "phase8_scorecard.json"
SHADOW_HOURLY = AG / "data" / "mm_research" / "apex_micro" / "shadow_hourly.jsonl"
BACKLOG = AG / "docs" / "research_backlog.md"
STATE = AG / "data" / "mm_research" / "apex_micro" / "evolution_state.json"
OPT_SCRIPT = AG / "scripts" / "research" / "optimize_apex_phase8.py"
JST = timezone(timedelta(hours=9))

# --- Unified main PROT baseline metadata (Article5 Rule1: no hardcoded KPI) ---
# Frozen +4708 / train_net removed. Beat-baseline uses live scorecard gates only.
BASELINE = {
    "id": "UNIFIED_MAIN_PROT",
    "families": ["WOBIMM4x2_PROT", "MS1x2_PROT"],
    "oos_n": None,
    "oos_pf": None,
    "oos_net_bp": None,
    "train_n": None,
    "train_pf": None,
    "train_net_bp": None,
    "kpi_status": "UNVERIFIED_STALE",
    "kpi_note": (
        "Hardcoded oos_net_bp=+4708 removed (AGY 第5条ルール1). "
        "Do not cite frozen Net/PF as SoT; use liveparity ledger scorecards."
    ),
    "per_family": {},
    "pegtrail_observer_only": True,
    "pegtrail_ref": {
        "id": "P8_PASS",
        "status": "OBSERVER_ONLY",
        "kpi_status": "UNVERIFIED_STALE",
    },
}
# Live promote / hunt floor (not a frozen historical Net)
HUNT_MIN_PF = 1.2
HUNT_MIN_NET_BP = 0.0
HUNT_MIN_L3 = 0.0
PF_BRAKE = 1.10
RECAL_MIN_HOURS = 6.0

DEFAULT_EXIT_TEMPLATE = {
    "style": "TRAIL_TP15",
    "tp_bp": 12.0,
    "trail_arm_bp": 5.5,
    "trail_drop_bp": 1.75,
    "sl_bp": -4.5,
    "max_hold_ms": 200000,
    "aging_guard": False,
}
DEFAULT_ENTRY_TEMPLATE = {
    "spread_max_bp": 3.0,
    "wobi_abs_min": 0.35,
    "exclude_fake_cancel_only": True,
}
DEFAULT_EXEC_TEMPLATE = {
    "entry": "MAKER_OFFSET",
    "maker_offset_ratio": 0.97,
    "maker_timeout_ms": 3000,
    "rtt_ms": 120,
    "aging_guard": False,
}


def _now() -> datetime:
    return datetime.now(JST)


def _load_rules() -> Dict[str, Any]:
    return json.loads(RULES.read_text(encoding="utf-8"))


def _save_rules(rules: Dict[str, Any]) -> None:
    rules["LIVE"] = "OFF"
    rules["updated_jst"] = _now().isoformat()
    RULES.write_text(json.dumps(rules, ensure_ascii=False, indent=2), encoding="utf-8")


def _load_state() -> Dict[str, Any]:
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {
        "last_recal_jst": None,
        "cycles": 0,
        "last_brake": None,
        "baseline": BASELINE,
    }


def _save_state(st: Dict[str, Any]) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    st["baseline"] = BASELINE
    STATE.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")


def restore_p8_pass_promotion(rules: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Re-apply frozen P8_PASS promotion (LIVE stays OFF)."""
    rules = rules if rules is not None else _load_rules()
    rules["LIVE"] = "OFF"
    rules["strategy"] = "MakerOffset_TrailTP15"
    rules["source"] = "Phase8 P8_PASS"
    rules["mode_required"] = "SHADOW_HONEST"
    rules["entry_enabled"] = True
    rules["entry_enabled_reason"] = (
        "P8_PASS observer restore (SHADOW); "
        f"kpi_status={BASELINE.get('kpi_status')} — no hardcoded Net/PF SoT"
    )
    rules["exit"] = dict(DEFAULT_EXIT_TEMPLATE)
    ent = rules.setdefault("entry", {})
    for k, v in DEFAULT_ENTRY_TEMPLATE.items():
        ent[k] = v
    ent.setdefault("size_btc", 0.001)
    ent.setdefault("h8", {"enabled": False, "h8_score_min": None, "top_pct": None})
    exe = rules.setdefault("execution", {})
    for k, v in DEFAULT_EXEC_TEMPLATE.items():
        exe[k] = v
    exe["exit"] = "TRAIL_OR_TP_MAKER_SL_TAKER"
    rules["baseline"] = dict(BASELINE)
    rules.setdefault("degradation_brake", {})["pf_lt"] = PF_BRAKE
    rules["degradation_brake"]["baseline_id"] = BASELINE["id"]
    rules["degradation_brake"]["baseline_pf"] = None  # no hardcoded PF SoT
    rules["degradation_brake"]["kpi_status"] = BASELINE.get("kpi_status")
    rules["degradation_brake"].setdefault("min_shadow_hours", 3)
    rules["degradation_brake"].setdefault("min_n_per_hour", 30)
    best = rules.get("phase8_best") or {}
    if best.get("id") != "P8_PASS" or best.get("verdict") != "PASS":
        rules["phase8_best"] = {
            "id": "P8_PASS",
            "verdict": "PASS",
            "scorecard": {
                "n": None,
                "net_bp": None,
                "pf": None,
                "kpi_status": "UNVERIFIED_STALE",
            },
            "train_scorecard": {
                "n": None,
                "net_bp": None,
                "pf": None,
                "kpi_status": "UNVERIFIED_STALE",
            },
            "params": {
                **DEFAULT_EXEC_TEMPLATE,
                **{k: DEFAULT_EXIT_TEMPLATE[k] for k in ("tp_bp", "trail_arm_bp", "trail_drop_bp", "sl_bp", "max_hold_ms")},
                "entry": "MAKER_OFFSET",
                "exit_style": "TRAIL_TP15",
                "promoted": "P8_PASS",
            },
        }
    return rules


def ensure_p8_pass_baseline_in_rules() -> None:
    """Stamp P8_PASS baseline into active rules (LIVE stays OFF)."""
    rules = _load_rules()
    rules["LIVE"] = "OFF"
    rules["baseline"] = dict(BASELINE)
    rules.setdefault("degradation_brake", {})["pf_lt"] = PF_BRAKE
    rules["degradation_brake"]["baseline_id"] = BASELINE["id"]
    rules["degradation_brake"]["baseline_pf"] = None
    rules["degradation_brake"]["kpi_status"] = BASELINE.get("kpi_status")
    rules["degradation_brake"].setdefault("min_shadow_hours", 3)
    rules["degradation_brake"].setdefault("min_n_per_hour", 30)
    # If recal demoted PASS or exit template drifted, restore P8_PASS floor
    best = rules.get("phase8_best") or {}
    exit_cfg = rules.get("exit") or {}
    sc = best.get("scorecard") or {}
    live_ok = (
        best.get("verdict") == "PASS"
        and float(sc.get("pf") or 0) > HUNT_MIN_PF
        and float(sc.get("net_bp") or 0) > HUNT_MIN_NET_BP
        and float(sc.get("leave_top3_net_bp") or sc.get("L3") or 0) > HUNT_MIN_L3
    )
    drifted = (
        best.get("id") != "P8_PASS"
        or best.get("verdict") != "PASS"
        or float(exit_cfg.get("trail_arm_bp") or 0) != DEFAULT_EXIT_TEMPLATE["trail_arm_bp"]
        or float(exit_cfg.get("tp_bp") or 0) != DEFAULT_EXIT_TEMPLATE["tp_bp"]
        or int(exit_cfg.get("max_hold_ms") or 0) != DEFAULT_EXIT_TEMPLATE["max_hold_ms"]
    )
    if drifted and not live_ok:
        rules = restore_p8_pass_promotion(rules)
    else:
        ent = rules.setdefault("entry", {})
        for k, v in DEFAULT_ENTRY_TEMPLATE.items():
            ent.setdefault(k, v)
        exe = rules.setdefault("execution", {})
        for k, v in DEFAULT_EXEC_TEMPLATE.items():
            exe.setdefault(k, v)
    _save_rules(rules)
    print(
        f"[evo] baseline={BASELINE['id']} kpi_status={BASELINE.get('kpi_status')} "
        f"hunt_floors PF>{HUNT_MIN_PF} Net>{HUNT_MIN_NET_BP} L3>{HUNT_MIN_L3} "
        f"brake_lt={PF_BRAKE} entry_enabled={rules.get('entry_enabled')}",
        flush=True,
    )


def recent_pf_from_shadow_or_ledger(n_tail: int = 8) -> Optional[float]:
    """Prefer rolling shadow_hourly PF (enough samples); else ledger PASS/round avg."""
    rules = _load_rules() if RULES.exists() else {}
    brake = rules.get("degradation_brake") or {}
    min_hours = int(brake.get("min_shadow_hours", 3))
    min_n = int(brake.get("min_n_per_hour", 30))
    if SHADOW_HOURLY.exists():
        lines = SHADOW_HOURLY.read_text(encoding="utf-8").strip().splitlines()
        rows = []
        for ln in lines[-max(n_tail, min_hours):]:
            try:
                rows.append(json.loads(ln))
            except json.JSONDecodeError:
                continue
        pfs = [
            float(r["pf"])
            for r in rows
            if r.get("pf") is not None and int(r.get("n") or 0) >= min_n
        ]
        if len(pfs) >= min_hours:
            return float(sum(pfs) / len(pfs))
        print(
            f"[evo] shadow samples insufficient for brake "
            f"({len(pfs)}/{min_hours} hours with N>={min_n})",
            flush=True,
        )

    if not LEDGER.exists():
        return None
    lines = LEDGER.read_text(encoding="utf-8").strip().splitlines()
    rows = []
    for ln in lines[-max(n_tail * 4, 32):]:
        try:
            rows.append(json.loads(ln))
        except json.JSONDecodeError:
            continue
    # Prefer latest PASS for baseline health (do not average FAIL grid noise)
    passes = [r for r in rows if str(r.get("verdict")) == "PASS" and r.get("pf") is not None]
    if passes:
        return float(passes[-1]["pf"])
    apex = [r for r in rows if str(r.get("round", "")).startswith("apex_phase")]
    if not apex:
        return None
    latest_round = str(apex[-1].get("round") or "")
    same = [r for r in apex if str(r.get("round")) == latest_round][-n_tail:]
    pfs = [float(r["pf"]) for r in same if r.get("pf") is not None]
    return float(sum(pfs) / len(pfs)) if pfs else None


def apply_degradation_brake(pf: Optional[float]) -> bool:
    """Brake if monitored PF < 1.10 while entry_enabled (P8_PASS degradation)."""
    rules = _load_rules()
    assert rules.get("LIVE") == "OFF"
    thr = float((rules.get("degradation_brake") or {}).get("pf_lt", PF_BRAKE))
    if pf is None:
        print("[evo] no recent PF; skip brake", flush=True)
        return False
    # No hardcoded baseline PF — brake solely against degradation threshold
    if pf < thr and bool(rules.get("entry_enabled", False)):
        rules["entry_enabled"] = False
        rules["entry_enabled_reason"] = (
            f"auto-brake vs {BASELINE['id']}: monitored_pf={pf:.4f} < {thr} "
            f"(kpi_status={BASELINE.get('kpi_status')}) @ {_now().isoformat()}"
        )
        _save_rules(rules)
        print(f"[evo] BRAKE engaged entry_enabled=false pf={pf:.4f} thr={thr}", flush=True)
        return True
    print(
        f"[evo] brake check ok pf={pf:.4f} thr={thr} "
        f"kpi_status={BASELINE.get('kpi_status')} "
        f"entry_enabled={rules.get('entry_enabled')}",
        flush=True,
    )
    return False


def maybe_recalibrate(st: Dict[str, Any], force: bool = False) -> Dict[str, Any]:
    """Run Phase8 optimizer under nice/ionice if due. Never LIVE."""
    last = st.get("last_recal_jst")
    due = True
    if last and not force:
        try:
            prev = datetime.fromisoformat(last)
            due = (_now() - prev).total_seconds() >= RECAL_MIN_HOURS * 3600
        except Exception:
            due = True
    if not due:
        print(f"[evo] recal skip (last={last})", flush=True)
        return {"ran": False, "reason": "not_due"}
    if not OPT_SCRIPT.exists():
        print(f"[evo] missing {OPT_SCRIPT}", flush=True)
        return {"ran": False, "reason": "no_script"}

    cmd = ["nice", "-n", "19", "ionice", "-c", "3", sys.executable, str(OPT_SCRIPT)]
    print(f"[evo] recalibrate hunt-vs-baseline: {' '.join(cmd)}", flush=True)
    env = os.environ.copy()
    env["OMP_NUM_THREADS"] = "1"
    env["OPENBLAS_NUM_THREADS"] = "1"
    env["MKL_NUM_THREADS"] = "1"
    proc = subprocess.run(cmd, cwd=str(AG), env=env, capture_output=True, text=True, timeout=900)
    print((proc.stdout or "")[-2000:], flush=True)
    if proc.returncode != 0:
        print(f"[evo] recal FAIL rc={proc.returncode}\n{(proc.stderr or '')[-1000:]}", flush=True)
        return {"ran": True, "ok": False, "rc": proc.returncode}
    st["last_recal_jst"] = _now().isoformat()
    rules = _load_rules()
    rules["LIVE"] = "OFF"
    # If new export is not better than baseline, restore frozen P8_PASS promotion
    best = rules.get("phase8_best") or {}
    sc = best.get("scorecard") or {}
    new_pf = float(sc.get("pf") or 0.0)
    new_net = float(sc.get("net_bp") or 0.0)
    new_l3 = float(sc.get("leave_top3_net_bp") or sc.get("L3") or 0.0)
    # Article5: never beat a frozen +4708 KPI; require live scorecard floors
    beats = (
        best.get("verdict") == "PASS"
        and new_pf > HUNT_MIN_PF
        and new_net > HUNT_MIN_NET_BP
        and new_l3 > HUNT_MIN_L3
    )
    if beats:
        print(
            f"[evo] NEW ALPHA passes live floors: PF={new_pf} Net={new_net} L3={new_l3} "
            f"(kpi_status={BASELINE.get('kpi_status')})",
            flush=True,
        )
        rules["baseline"] = dict(BASELINE)
        _save_rules(rules)
    else:
        rules = restore_p8_pass_promotion(rules)
        _save_rules(rules)
        print(
            f"[evo] recal done; restored P8_PASS (need PF>{HUNT_MIN_PF} Net>{HUNT_MIN_NET_BP} "
            f"L3>{HUNT_MIN_L3}; got pf={new_pf} net={new_net} L3={new_l3})",
            flush=True,
        )
    return {"ran": True, "ok": True, "rc": 0, "new_pf": new_pf, "new_net": new_net}


def nudge_backlog() -> None:
    if not BACKLOG.exists():
        return
    text = BACKLOG.read_text(encoding="utf-8")
    stamp = f"<!-- evo {_now().strftime('%Y-%m-%d %H')} -->"
    if stamp in text:
        return
    ideas = [
        "",
        f"## Evolution nudge {_now().strftime('%Y-%m-%d %H:%M JST')} (baseline {BASELINE['id']})",
        f"- Hunt Unified A/B Δbp > 0 vs LaneA {BASELINE['families']} "
        f"(live floors PF>{HUNT_MIN_PF} Net>{HUNT_MIN_NET_BP} L3>{HUNT_MIN_L3}; "
        f"kpi_status={BASELINE.get('kpi_status')})",
        "- InventoryHazard exit + ReservationSkew continuous offset on *_PROT_MLB only",
        "- Feature Lake hourly: cancel_velocity / book_replenish_ratio / queue_depletion_rate",
        "- PegTrail P8_PASS = observer-only (not hunt baseline)",
        "",
    ]
    BACKLOG.write_text(text.rstrip() + "\n" + "\n".join(ideas), encoding="utf-8")
    print("[evo] backlog nudged", flush=True)


def one_cycle(*, recal: bool = False, force_recal: bool = False) -> Dict[str, Any]:
    print(f"=== EVO CYCLE {_now().isoformat()} WIRE={WIRE} LIVE={LIVE} ===", flush=True)
    assert WIRE == "NO" and LIVE == "OFF"
    st = _load_state()
    ensure_p8_pass_baseline_in_rules()
    pf = recent_pf_from_shadow_or_ledger()
    braked = apply_degradation_brake(pf)
    recal_info: Dict[str, Any] = {"ran": False}
    if recal:
        recal_info = maybe_recalibrate(st, force=force_recal)
    nudge_backlog()
    st["cycles"] = int(st.get("cycles", 0)) + 1
    if braked:
        st["last_brake"] = _now().isoformat()
    _save_state(st)
    summary = {
        "ts_jst": _now().isoformat(),
        "baseline": BASELINE,
        "recent_pf": pf,
        "braked": braked,
        "recal": recal_info,
        "cycles": st["cycles"],
        "LIVE": "OFF",
        "schedule": "every 15m; recal due every 6h when --recal",
    }
    print(f"[evo] done {json.dumps(summary)}", flush=True)
    return summary


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="APEX evolution controller (SHADOW)")
    ap.add_argument("--once", action="store_true", help="Single cycle then exit (default)")
    ap.add_argument("--loop", action="store_true", help="Loop forever at interval")
    ap.add_argument("--interval-sec", type=int, default=900, help="Loop interval (default 15m)")
    ap.add_argument("--recal", action="store_true", help="Allow Phase8 recal when due")
    ap.add_argument("--force-recal", action="store_true", help="Force recal this cycle")
    args = ap.parse_args(argv)

    if not args.loop:
        one_cycle(recal=args.recal or args.force_recal, force_recal=args.force_recal)
        return 0

    print(
        f"[evo] entering loop interval={args.interval_sec}s baseline={BASELINE['id']} "
        f"(LIVE stays OFF)",
        flush=True,
    )
    while True:
        try:
            one_cycle(recal=args.recal, force_recal=False)
        except Exception as e:
            print(f"[evo] ERROR {type(e).__name__}: {e}", flush=True)
        time.sleep(max(60, int(args.interval_sec)))


if __name__ == "__main__":
    raise SystemExit(main())
