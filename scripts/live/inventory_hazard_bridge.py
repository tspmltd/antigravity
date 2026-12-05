#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""InventoryHazard continuous hazard / continuation-EV execution bridge.

Exit-only overlay → Target ∈ {-1,0,+1} for gapcore UDS.
No fixed 900s / -90bp SL / TP. never MARKET (maker LIMIT → cross LIMIT).

Governance: WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False.
Does not import Private API order clients. Does not touch VR1 sock.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import socket
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

JST = timezone(timedelta(hours=9))
STRATEGY_ID = "INVENTORY_HAZARD"
DEFAULT_UDS = "/tmp/gapcore_ih.sock"
DEFAULT_STATE = "/tmp/gapcore_ih_state.json"
GO_FLAG = AG / "data" / "GO_IH_LIVE.flag"
FEEDER_LATEST = AG / "data" / "market_feeder" / "latest.json"
LEDGER = AG / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"

MAKER_WAIT_S = 2.0
EMERGENCY_CROSS_TICKS = 3
EXIT_FRICTION_BP = 1.5
TAIL_LOSS_BP = 3.5
EMERGENCY_P = 0.85

_FORBIDDEN_MODS = (
    "core.bitflyer_client",
    "antigravity.quant_pipeline.run_wobimm_live",
    "antigravity.quant_pipeline.run_wobimm4x2_prot_live",
)


class Phase(str, Enum):
    FLAT = "FLAT"
    HOLD = "HOLD"
    UNWIND_CANDIDATE = "UNWIND_CANDIDATE"


@dataclass
class PosState:
    side: str
    entry_price: float
    entry_time: float
    mfe_bp: float = 0.0
    size: float = 0.001


@dataclass
class BridgeState:
    phase: Phase = Phase.FLAT
    unwind_latched: bool = False
    last_reason: str = ""
    pos: Optional[PosState] = None


@dataclass
class ExecPlan:
    child_order_type: str  # LIMIT only
    limit_price_ticks: int
    maker_wait_s: float = 0.0
    emergency_cross: bool = False
    reason: str = ""


def _iso() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")


def _log(msg: str) -> None:
    print(f"[{_iso()}] {msg}", flush=True)


def _assert_no_private_api() -> None:
    for name in _FORBIDDEN_MODS:
        if name in sys.modules:
            raise RuntimeError(f"FORBIDDEN_IMPORT_LOADED: {name}")


def go_ih_active(path: Path = GO_FLAG) -> bool:
    if not path.exists():
        return False
    status = None
    wire = None
    for ln in path.read_text(encoding="utf-8").splitlines():
        if ln.startswith("status="):
            status = ln.split("=", 1)[1].strip()
        if ln.startswith("wire="):
            wire = ln.split("=", 1)[1].strip()
    return status == "ACTIVE" and wire == "YES"


def read_feeder(path: Path = FEEDER_LATEST) -> Dict[str, float]:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    mid = float(raw.get("mid") or raw.get("ltp") or 0.0)
    bb = float(raw.get("best_bid") or raw.get("bb") or 0.0)
    ba = float(raw.get("best_ask") or raw.get("ba") or 0.0)
    if mid <= 0 and bb > 0 and ba > 0:
        mid = 0.5 * (bb + ba)
    spread_bp = ((ba - bb) / mid * 1e4) if mid > 0 and ba > bb else float("nan")
    return {
        "mid": mid,
        "bb": bb,
        "ba": ba,
        "spread_bp": spread_bp,
        "l1_ratio": float(raw.get("l1_ratio") or raw.get("wobi") or 0.0),
        "micro_dev": float(raw.get("micro_dev") or 0.0),
        "cancel_velocity_qty_1s": float(raw.get("cancel_velocity_qty_1s") or 0.0),
        "wobi": float(raw.get("wobi") or 0.0),
    }


def load_pos_state(path: Path = Path(DEFAULT_STATE)) -> Optional[PosState]:
    if not path.exists():
        return None
    try:
        d = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    side = str(d.get("side") or "").upper()
    px = float(d.get("entry_price") or 0.0)
    ts = float(d.get("entry_time") or 0.0)
    if side not in ("BUY", "SELL") or px <= 0 or ts <= 0:
        return None
    return PosState(
        side=side,
        entry_price=px,
        entry_time=ts,
        mfe_bp=float(d.get("mfe_bp") or 0.0),
        size=float(d.get("size") or 0.001),
    )


def pnl_features(pos: PosState, mid: float, now: float) -> Dict[str, float]:
    if pos.side == "BUY":
        ret = ((mid - pos.entry_price) / pos.entry_price * 1e4) if pos.entry_price > 0 else 0.0
    else:
        ret = ((pos.entry_price - mid) / pos.entry_price * 1e4) if pos.entry_price > 0 else 0.0
    pos.mfe_bp = max(float(pos.mfe_bp), float(ret))
    drawdown = max(0.0, -float(ret))
    mfe_rec = max(0.0, float(pos.mfe_bp) + min(0.0, float(ret)))
    return {
        "hold_sec": max(0.0, float(now - pos.entry_time)),
        "current_pnl_bp": float(ret),
        "drawdown_bp": drawdown,
        "mfe_recovery_bp": mfe_rec,
        "mfe_bp": float(pos.mfe_bp),
    }


def build_exec_plan(
    *,
    side_exit: str,
    bb: float,
    ba: float,
    p_hardstop: float,
    emergency: bool = False,
) -> ExecPlan:
    """never MARKET: maker LIMIT first; emergency → deep cross LIMIT."""
    if emergency or p_hardstop >= EMERGENCY_P:
        ticks = EMERGENCY_CROSS_TICKS
        if side_exit == "SELL":
            px = int(bb) - ticks
        else:
            px = int(ba) + ticks
        return ExecPlan(
            child_order_type="LIMIT",
            limit_price_ticks=px,
            maker_wait_s=0.0,
            emergency_cross=True,
            reason="CROSS_LIMIT",
        )
    # Aggressive maker at touch
    if side_exit == "SELL":
        px = int(bb)
    else:
        px = int(ba)
    return ExecPlan(
        child_order_type="LIMIT",
        limit_price_ticks=px,
        maker_wait_s=MAKER_WAIT_S,
        emergency_cross=False,
        reason="PASSIVE_MAKER",
    )


def decide_tick(
    st: BridgeState,
    *,
    now: float,
    mid: float,
    bb: float,
    ba: float,
    lut: Any,
    force_p: Optional[float] = None,
) -> Tuple[int, str, Optional[ExecPlan], Dict[str, Any]]:
    """Return (target, reason, exec_plan, audit).

    Target ∈ {-1,0,+1}. Exit-only: never opens from FLAT.
    """
    _assert_no_private_api()
    audit: Dict[str, Any] = {"hazard_valid": False, "p_hardstop": None, "continuation_ev_bp": None}

    pos = st.pos
    if pos is None:
        st.phase = Phase.FLAT
        st.unwind_latched = False
        return 0, "FLAT", None, audit

    feats = pnl_features(pos, mid, now)
    hold = feats["hold_sec"]
    pnl = feats["current_pnl_bp"]
    dd = feats["drawdown_bp"]
    mfe_rec = feats["mfe_recovery_bp"]

    keep_target = 1 if pos.side == "BUY" else -1
    exit_side = "SELL" if pos.side == "BUY" else "BUY"

    # Irreversible latch
    if st.unwind_latched or st.phase == Phase.UNWIND_CANDIDATE:
        st.phase = Phase.UNWIND_CANDIDATE
        st.unwind_latched = True
        plan = build_exec_plan(side_exit=exit_side, bb=bb, ba=ba, p_hardstop=force_p or 1.0, emergency=True)
        assert plan.child_order_type == "LIMIT" and plan.child_order_type != "MARKET"
        audit.update({"hold_sec": hold, "current_pnl_bp": pnl, "latched": True})
        return 0, "UNWIND_LATCHED", plan, audit

    ev = lut.evaluate_inventory_hazard(hold, dd, mfe_rec)
    audit["hazard_valid"] = bool(ev.get("hazard_valid"))
    if not ev.get("hazard_valid"):
        # Fail-Closed: block entry (already exit-only) + force safe flatten
        st.phase = Phase.UNWIND_CANDIDATE
        st.unwind_latched = True
        plan = build_exec_plan(side_exit=exit_side, bb=bb, ba=ba, p_hardstop=1.0, emergency=True)
        audit["error"] = ev.get("error")
        return 0, "FAIL_CLOSED_LUT", plan, audit

    p = float(force_p) if force_p is not None else float(ev["p_hardstop"])
    thr = float(ev["exit_p_threshold"])
    from antigravity.quant_pipeline.distilled_policy import continuation_ev_bp

    cont = continuation_ev_bp(p, mfe_rec, TAIL_LOSS_BP, EXIT_FRICTION_BP)
    audit.update(
        {
            "p_hardstop": p,
            "exit_p_threshold": thr,
            "continuation_ev_bp": cont,
            "hold_sec": hold,
            "current_pnl_bp": pnl,
            "drawdown_bp": dd,
            "mfe_recovery_bp": mfe_rec,
        }
    )

    # Recovery Protect
    if hold < 10.0 or pnl > 0.0:
        st.phase = Phase.HOLD
        return keep_target, "RECOVERY_PROTECT", None, audit

    # Hazard / ContEV unwind (hold>=10 and pnl<=0)
    hazard_hit = p >= thr
    cont_hit = cont < -EXIT_FRICTION_BP
    if hazard_hit or cont_hit:
        st.phase = Phase.UNWIND_CANDIDATE
        st.unwind_latched = True
        emergency = p >= EMERGENCY_P
        plan = build_exec_plan(
            side_exit=exit_side, bb=bb, ba=ba, p_hardstop=p, emergency=emergency
        )
        assert plan.child_order_type == "LIMIT"
        assert "MARKET" not in plan.child_order_type
        why = "P_HARDSTOP" if hazard_hit else "CONT_EV"
        return 0, f"IH_UNWIND_{why}", plan, audit

    st.phase = Phase.HOLD
    return keep_target, "HOLD", None, audit


def send_intent(uds_path: str, payload: Dict[str, Any], timeout: float = 1.5) -> Dict[str, Any]:
    raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(uds_path)
        sock.sendall(raw)
        buf = b""
        while b"\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
    if not buf:
        return {"ok": False, "reject_reason": "empty_response"}
    return json.loads(buf.decode("utf-8").split("\n", 1)[0])


def make_payload(
    target: int,
    reason: str,
    plan: Optional[ExecPlan],
    audit: Dict[str, Any],
) -> Dict[str, Any]:
    ticks = int(plan.limit_price_ticks) if plan else 0
    return {
        "strategy_id": STRATEGY_ID,
        "target": int(target),
        "reason": reason,
        "limit_price_ticks": ticks,
        "ts_ms": int(time.time() * 1000),
        "child_order_type": plan.child_order_type if plan else "LIMIT",
        "maker_wait_s": plan.maker_wait_s if plan else 0.0,
        "emergency_cross": bool(plan.emergency_cross) if plan else False,
        "p_hardstop": audit.get("p_hardstop"),
        "continuation_ev_bp": audit.get("continuation_ev_bp"),
        "hazard_valid": audit.get("hazard_valid"),
        "WIRE": WIRE,
        "LIVE": LIVE,
        "ENFORCE": ENFORCE,
        "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
    }


def run_loop(
    *,
    uds: str = DEFAULT_UDS,
    state_path: Path = Path(DEFAULT_STATE),
    interval_s: float = 1.0,
    once: bool = False,
) -> None:
    from antigravity.quant_pipeline.distilled_policy import get_policy_lut

    _assert_no_private_api()
    lut = get_policy_lut()
    st = BridgeState()
    _log(
        f"IH_BRIDGE start uds={uds} go_active={go_ih_active()} "
        f"hazard_valid={lut.hazard_valid} interval={interval_s}"
    )
    while True:
        now = time.time()
        st.pos = load_pos_state(state_path)
        book = read_feeder()
        mid = float(book.get("mid") or 0.0)
        bb = float(book.get("bb") or 0.0)
        ba = float(book.get("ba") or 0.0)
        if mid <= 0 or bb <= 0 or ba <= 0:
            _log("FEEDER_STALE skip")
        else:
            target, reason, plan, audit = decide_tick(
                st, now=now, mid=mid, bb=bb, ba=ba, lut=lut
            )
            payload = make_payload(target, reason, plan, audit)
            _log(
                f"tick phase={st.phase.value} target={target} reason={reason} "
                f"p={audit.get('p_hardstop')} cont_ev={audit.get('continuation_ev_bp')} "
                f"plan={None if plan is None else plan.child_order_type}"
            )
            if go_ih_active():
                try:
                    resp = send_intent(uds, payload)
                    _log(f"uds_resp={json.dumps(resp, ensure_ascii=False)[:300]}")
                except Exception as exc:
                    _log(f"uds_err={type(exc).__name__}:{exc}")
            else:
                _log("uds_skip GO_IH_LIVE not ACTIVE/wire=YES (SHADOW compute-only)")
        if once:
            break
        time.sleep(interval_s)


def _demo_p_from_drawdown(drawdown_bp: float) -> float:
    """Demo mapping for --self-test-replay when LUT table is near-zero.

    Maps adverse depth to p_hardstop so state-machine early exit is observable.
    Not used in live decide_tick unless force_p is passed.
    """
    dd = max(0.0, float(drawdown_bp))
    # 0bp→0.05, 5bp→0.55, 8bp→0.70, 15bp→0.90, 30bp+→0.99
    p = 0.05 + dd / 10.0
    return max(0.0, min(0.99, p))


def self_test_replay(ledger_path: Path = LEDGER, max_rows: int = 5000) -> int:
    """Replay crash + recovery paths; compare IH early exit vs fixed 900s/-90bp."""
    from antigravity.quant_pipeline.distilled_policy import get_policy_lut

    lut = get_policy_lut()
    rows: List[Dict[str, Any]] = []
    if ledger_path.exists():
        with ledger_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except Exception:
                    continue
    rows = rows[-max_rows:]

    entry = 10000000.0
    crash_rets = [0.0, -2.0, -5.0, -12.0, -30.0, -50.0, -70.0, -89.42]
    recover_rets = [0.0, -1.0, 0.5, 1.5, 3.5, 5.0, 6.0, 7.5]

    def _mk_path(rets: List[float], tag: str) -> List[Dict[str, Any]]:
        out = []
        mfe = 0.0
        for i, ret in enumerate(rets):
            mfe = max(mfe, float(ret))
            mid = entry * (1.0 + ret / 1e4)
            out.append(
                {
                    "side": "BUY",
                    "entry_price": entry,
                    "hold_s": 5.0 + i * 5.0,
                    "ret_bp": float(ret),
                    "mae_bp": abs(min(0.0, float(ret))),
                    "mfe_bp": mfe,
                    "mid": mid,
                    "tag": tag,
                }
            )
        return out

    crash = _mk_path(crash_rets, "SYNTH_CRASH")
    recover = _mk_path(recover_rets, "SYNTH_RECOVER")

    mx = 0.0
    hz = (lut.doc or {}).get("inventory_hazard") or {}
    for cell in (hz.get("table") or {}).values():
        try:
            mx = max(mx, float(cell.get("p_hardstop") or 0.0))
        except Exception:
            pass
    print(
        "[REPLAY] start crash_n=%d recover_n=%d ledger_n=%d hazard_valid=%s lut_max_p=%.6f table_n=%s"
        % (
            len(crash),
            len(recover),
            len(rows),
            lut.hazard_valid,
            mx,
            hz.get("table_n"),
        )
    )

    def _run_path(label: str, path: List[Dict[str, Any]], use_demo_p: bool) -> Dict[str, float]:
        ih_exits = 0
        protect_holds = 0
        st = BridgeState()
        unwind_ret = None
        final_ret = float(path[-1]["ret_bp"])
        for r in path:
            st.pos = PosState(
                side="BUY",
                entry_price=float(r["entry_price"]),
                entry_time=0.0,
                mfe_bp=float(r.get("mfe_bp") or 0.0),
            )
            hold = float(r["hold_s"])
            ret = float(r["ret_bp"])
            mid = float(r["mid"])
            force = _demo_p_from_drawdown(abs(min(0.0, ret))) if use_demo_p else None
            target, reason, plan, audit = decide_tick(
                st, now=hold, mid=mid, bb=mid - 1.0, ba=mid + 1.0, lut=lut, force_p=force
            )
            if reason == "RECOVERY_PROTECT":
                protect_holds += 1
            if target == 0 and ("UNWIND" in reason or reason == "UNWIND_LATCHED"):
                ih_exits += 1
                if unwind_ret is None and reason.startswith("IH_UNWIND"):
                    unwind_ret = ret
            cot = plan.child_order_type if plan else None
            assert cot is None or cot == "LIMIT"
            plan_reason = plan.reason if plan else None
            print(
                f"[REPLAY_{label}] hold={hold:.1f}s ret={ret:+.2f}bp target={target} "
                f"reason={reason} p={audit.get('p_hardstop')} "
                f"cont_ev={audit.get('continuation_ev_bp')} "
                f"force_p={force} child_order_type={cot} exec={plan_reason} MARKET=0"
            )
        # fixed baselines would realize final_ret (crash to -89.42) or wait 900s
        fixed_sl_ret = -90.0
        fixed_path_ret = final_ret
        ih_ret = float(unwind_ret) if unwind_ret is not None else final_ret
        saved_vs_final = ih_ret - fixed_path_ret  # less negative is positive saved
        saved_vs_sl90 = ih_ret - fixed_sl_ret
        print(
            f"[REPLAY_{label}_SUMMARY] ih_exits={ih_exits} protect_holds={protect_holds} "
            f"unwind_ret_bp={unwind_ret} final_ret_bp={final_ret} "
            f"saved_bp_vs_path_final={saved_vs_final:+.2f} "
            f"saved_bp_vs_fixed_m90sl={saved_vs_sl90:+.2f} "
            f"fixed900_would_wait=yes never_MARKET=1"
        )
        return {
            "ih_exits": float(ih_exits),
            "protect_holds": float(protect_holds),
            "saved_bp_vs_path_final": float(saved_vs_final),
            "saved_bp_vs_fixed_m90sl": float(saved_vs_sl90),
        }

    real_c = _run_path("REAL_LUT_CRASH", crash, use_demo_p=False)
    demo_c = _run_path("DEMO_P_CRASH", crash, use_demo_p=True)
    demo_r = _run_path("DEMO_P_RECOVER", recover, use_demo_p=True)
    print(
        "[REPLAY_SUMMARY] "
        f"real_lut_crash_ih_exits={int(real_c['ih_exits'])} "
        f"demo_crash_ih_exits={int(demo_c['ih_exits'])} "
        f"demo_crash_saved_bp_vs_final={demo_c['saved_bp_vs_path_final']:+.2f} "
        f"demo_crash_saved_bp_vs_m90sl={demo_c['saved_bp_vs_fixed_m90sl']:+.2f} "
        f"demo_recover_protect_holds={int(demo_r['protect_holds'])} "
        f"demo_recover_ih_exits={int(demo_r['ih_exits'])} "
        f"lut_max_p={mx:.6f}"
    )
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="InventoryHazard gapcore bridge (exit-only)")
    ap.add_argument("--uds", default=DEFAULT_UDS)
    ap.add_argument("--state", default=DEFAULT_STATE)
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--self-test-replay", action="store_true")
    args = ap.parse_args(argv)
    if args.self_test_replay:
        return self_test_replay()
    run_loop(uds=args.uds, state_path=Path(args.state), interval_s=args.interval, once=args.once)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
