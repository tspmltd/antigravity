#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""WOBIMM4x2_PROT signal-only process → gapcore UDS Target bridge.

Responsibilities:
  - Read public/shared board features
  - Run WOBIMM4x2_PROT decide logic (entry / TP / SL / PROT)
  - Emit Target ∈ {-1,0,+1} to /tmp/gapcore_wobimm.sock
  - NEVER import or call bitFlyer Private API (sendchildorder/cancel/...)

Inventory / OMS / fills belong to gapcore-platform positionmgr.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import sys
import time
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

FEEDER_LATEST = AG / "data" / "market_feeder" / "latest.json"


def _load_wobi_engine():
    """Lazy import — avoids antigravity package dotenv for --demo path."""
    from antigravity.quant_pipeline.run_dryrun_tf2b_wobi3 import (  # noqa: E402
        WOBIDirectionalEngine3,
    )

    return WOBIDirectionalEngine3()

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY_LIVE is False
), "GOVERNANCE_VIOLATION"

STRATEGY = "WOBIMM4x2_PROT"
DEFAULT_UDS = "/tmp/gapcore_wobimm.sock"
DEFAULT_STATE = "/tmp/gapcore_wobimm_state.json"
PARAMS_PATH = AG / "data" / "live_exec_params.json"
JST = timezone(timedelta(hours=9))
TP_BP = 1.5
MIN_HOLD_SEC = 0.0
USE_FIXED_TP_RESTING = False
EMERGENCY_CROSS_TICKS = 3
ENTRY_REPRICE_COOLDOWN_SEC = 6.0

# Refuse accidental private API import in this process
_FORBIDDEN_MODS = (
    "core.bitflyer_client",
    "antigravity.quant_pipeline.run_wobimm4x2_prot_live",
)


@dataclass
class PosState:
    side: str
    entry_price: float
    entry_time: float
    adverse_warned: bool = False
    adverse_warn_t: float = 0.0
    mfe_bp: float = 0.0


def _iso() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")


def _log(msg: str) -> None:
    print(f"[{_iso()}] {msg}", flush=True)


def _assert_no_private_api() -> None:
    for name in _FORBIDDEN_MODS:
        if name in sys.modules:
            raise RuntimeError(f"FORBIDDEN_IMPORT_LOADED: {name}")


def load_live_exec_params(path: Path = PARAMS_PATH) -> Dict[str, Any]:
    """Hot-reload whitelist from data/live_exec_params.json (no process restart)."""
    global MIN_HOLD_SEC, USE_FIXED_TP_RESTING, EMERGENCY_CROSS_TICKS, ENTRY_REPRICE_COOLDOWN_SEC
    defaults = {
        "min_hold_sec": MIN_HOLD_SEC,
        "use_fixed_tp_resting": USE_FIXED_TP_RESTING,
        "emergency_cross_ticks": EMERGENCY_CROSS_TICKS,
        "entry_reprice_cooldown_sec": ENTRY_REPRICE_COOLDOWN_SEC,
    }
    if not path.exists():
        return {"whitelist": defaults, "mtime": 0.0, "cycle_id": ""}
    try:
        mtime = path.stat().st_mtime
        obj = json.loads(path.read_text(encoding="utf-8"))
        wl = dict(defaults)
        wl.update(obj.get("whitelist") or {})
        MIN_HOLD_SEC = float(wl.get("min_hold_sec") or 0.0)
        USE_FIXED_TP_RESTING = bool(wl.get("use_fixed_tp_resting"))
        EMERGENCY_CROSS_TICKS = max(1, min(5, int(wl.get("emergency_cross_ticks") or 3)))
        ENTRY_REPRICE_COOLDOWN_SEC = float(wl.get("entry_reprice_cooldown_sec") or 6.0)
        return {
            "whitelist": {
                "min_hold_sec": MIN_HOLD_SEC,
                "use_fixed_tp_resting": USE_FIXED_TP_RESTING,
                "emergency_cross_ticks": EMERGENCY_CROSS_TICKS,
                "entry_reprice_cooldown_sec": ENTRY_REPRICE_COOLDOWN_SEC,
            },
            "mtime": mtime,
            "cycle_id": str(obj.get("cycle_id") or ""),
        }
    except Exception as exc:
        return {"whitelist": defaults, "mtime": 0.0, "cycle_id": "", "error": str(exc)}


def decide_wobimm4x2_prot(
    *,
    pos: Optional[PosState],
    now: float,
    mid: float,
    bb: float,
    ba: float,
    wobi: float,
    ofi: float,
    micro_skew_bp: float,
    l1_ratio: float,
    tb_200ms: float,
    ta_200ms: float,
    min_hold_sec: float = 0.0,
) -> Tuple[Optional[str], Optional[float], str, bool]:
    """Parity with Unified DRYRUN / LIVE decide (signal only)."""
    if pos is not None:
        age = now - pos.entry_time
        if pos.side == "BUY":
            ret_bp = ((mid - pos.entry_price) / pos.entry_price * 1e4) if pos.entry_price > 0 else 0.0
        else:
            ret_bp = ((pos.entry_price - mid) / pos.entry_price * 1e4) if pos.entry_price > 0 else 0.0
        pos.mfe_bp = max(float(pos.mfe_bp), float(ret_bp))

        if ret_bp >= float(TP_BP):
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = ba if exit_side == "SELL" else bb
            return exit_side, exit_px, f"TP (ret={ret_bp:+.2f}bp age={age:.1f}s)", False

        if not pos.adverse_warned:
            if pos.side == "BUY":
                if micro_skew_bp <= -0.40 and l1_ratio <= 0.15 and ta_200ms >= 0.008:
                    pos.adverse_warned = True
                    pos.adverse_warn_t = now
            else:
                if micro_skew_bp >= 0.40 and l1_ratio >= 0.85 and tb_200ms >= 0.008:
                    pos.adverse_warned = True
                    pos.adverse_warn_t = now

        if pos.adverse_warned:
            warn_age = now - pos.adverse_warn_t
            if ret_bp <= -3.5:
                exit_side = "SELL" if pos.side == "BUY" else "BUY"
                exit_px = bb if exit_side == "SELL" else ba
                return exit_side, exit_px, f"PROT_CAP_EXIT (ret={ret_bp:+.2f}bp warn_age={warn_age:.1f}s)", True
            if warn_age >= 2.0 and ret_bp <= -2.0:
                exit_side = "SELL" if pos.side == "BUY" else "BUY"
                exit_px = bb if exit_side == "SELL" else ba
                return exit_side, exit_px, f"PROT_TIMEOUT_EXIT (ret={ret_bp:+.2f}bp)", True
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = ba if exit_side == "SELL" else bb
            return exit_side, exit_px, "PROT_RESTING_LOCK", False

        if ret_bp <= -4.0 or age >= 90.0:
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = bb if exit_side == "SELL" else ba
            return exit_side, exit_px, f"SL (ret={ret_bp:+.2f}bp age={age:.1f}s)", True

        # Soft / resting exits respect optional min-hold (hot-reloaded whitelist).
        if float(min_hold_sec) > 0.0 and age < float(min_hold_sec):
            return (
                None,
                None,
                f"HOLD (age={age:.1f}s<{float(min_hold_sec):.1f}s ret={ret_bp:+.2f}bp)",
                False,
            )

        if age >= 25.0 and (
            (pos.side == "BUY" and ofi < -0.10) or (pos.side == "SELL" and ofi > 0.10)
        ):
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = ba if exit_side == "SELL" else bb
            return exit_side, exit_px, f"SOFT_EXIT (ret={ret_bp:+.2f}bp age={age:.1f}s)", False

        exit_side = "SELL" if pos.side == "BUY" else "BUY"
        exit_px = ba if exit_side == "SELL" else bb
        return exit_side, exit_px, "RESTING_EXIT", False

    if wobi >= 0.20 and ofi >= 0.0:
        return "BUY", bb, "WOBIMM4x2_BUY", False
    if wobi <= -0.20 and ofi <= 0.0:
        return "SELL", ba, "WOBIMM4x2_SELL", False
    return None, None, "PULL", False


def side_price_to_target(side: Optional[str], pos: Optional[PosState]) -> int:
    """Map decide side to TargetQty lots relative to desired inventory."""
    if side is None:
        if pos is None:
            return 0
        # HOLD / PULL while in position → keep target aligned with actual side
        return 1 if pos.side == "BUY" else -1
    side_u = side.upper()
    if pos is None:
        if side_u == "BUY":
            return 1
        if side_u == "SELL":
            return -1
        return 0
    # Exit: flatten
    return 0


def deep_cross_ticks(side: str, bb: float, ba: float, ticks: int = EMERGENCY_CROSS_TICKS) -> int:
    if bb <= 0 or ba <= 0:
        return int(round((bb + ba) / 2)) if (bb + ba) > 0 else 0
    t = max(1, min(5, int(ticks)))
    if side.upper() == "SELL":
        return int(bb) - t
    return int(ba) + t


def maker_ticks(side: str, px: float, bb: float, ba: float) -> int:
    if bb <= 0 or ba <= 0:
        return int(round(px)) if px > 0 else 0
    if side.upper() == "BUY":
        return int(min(int(round(px)), int(bb)))
    return int(max(int(round(px)), int(ba)))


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


def read_bridge_state(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def sync_pos_from_bridge(state: Dict[str, Any], pos: Optional[PosState], mid: float, now: float) -> Optional[PosState]:
    actual = int(state.get("actual") or 0)
    if actual == 0:
        return None
    side = "BUY" if actual > 0 else "SELL"
    if pos is not None and pos.side == side:
        return pos
    return PosState(side=side, entry_price=float(mid or 1.0), entry_time=now)


def fetch_public_board(product: str = "FX_BTC_JPY") -> Tuple[float, float, float]:
    """Public REST only (no auth, no private endpoints)."""
    url = f"https://api.bitflyer.com/v1/getboard?product_code={product}"
    req = urllib.request.Request(url, headers={"User-Agent": "wobimm-gapcore-signal/1.0"})
    with urllib.request.urlopen(req, timeout=3) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    bb = float(data["bids"][0]["price"])
    ba = float(data["asks"][0]["price"])
    mid = (bb + ba) / 2.0
    return bb, ba, mid


def run_demo_burst(uds: str, duration_sec: float) -> int:
    """Forced Target sequence for PAPER exclusivity soak (no private API)."""
    _assert_no_private_api()
    _log(f"DEMO_BURST start uds={uds} duration={duration_sec}s")
    try:
        bb, ba, mid = fetch_public_board()
    except Exception as exc:
        _log(f"DEMO board fallback: {exc}")
        bb, ba, mid = 10000000.0, 10000010.0, 10000005.0
    t0 = time.time()
    seq = [
        (1, "WOBI_ENTRY", int(bb)),
        (1, "WOBI_ENTRY_REPEAT", int(bb)),  # must yield Required=0 after pending
        (1, "WOBI_ENTRY_REPEAT2", int(bb)),
        (0, "FLAT", int(ba)),
        (-1, "WOBI_SHORT", int(ba)),
        (-1, "WOBI_SHORT_REPEAT", int(ba)),
        (0, "FLAT2", int(bb)),
    ]
    i = 0
    while time.time() - t0 < duration_sec:
        target, reason, ticks = seq[i % len(seq)]
        i += 1
        payload = {
            "strategy_id": STRATEGY,
            "target": target,
            "reason": reason,
            "limit_price_ticks": ticks,
            "ts_ms": int(time.time() * 1000),
        }
        try:
            res = send_intent(uds, payload)
            _log(
                f"SIGNAL target={target} reason={reason} -> ok={res.get('ok')} "
                f"rejected={res.get('rejected')} required={res.get('required')} "
                f"pending={res.get('pending')} actual={res.get('actual')} "
                f"would_submit={res.get('would_submit_lots')} reject={res.get('reject_reason')}"
            )
        except Exception as exc:
            _log(f"SIGNAL_ERR {exc}")
        time.sleep(0.8)
    _log("DEMO_BURST done")
    return 0


def _load_feeder_book() -> Optional[Dict[str, Any]]:
    if not FEEDER_LATEST.exists():
        return None
    try:
        data = json.loads(FEEDER_LATEST.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("stale") or data.get("awaiting_snapshot"):
        return None
    return data


def run_live_signal(args: argparse.Namespace) -> int:
    _assert_no_private_api()
    stop = {"flag": False}

    def _stop(*_a: Any) -> None:
        stop["flag"] = True

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    eng = _load_wobi_engine()
    pos: Optional[PosState] = None
    last_target: Optional[int] = None
    state_path = Path(args.state)
    uds = args.uds
    params = load_live_exec_params()
    params_mtime = float(params.get("mtime") or 0.0)
    _log(
        f"SIGNAL_START strategy={STRATEGY} uds={uds} feeder={FEEDER_LATEST} "
        f"lot=0.001 private_api=FORBIDDEN hot_reload={PARAMS_PATH} "
        f"cycle={params.get('cycle_id')} whitelist={params.get('whitelist')}"
    )

    t0 = time.time()
    while not stop["flag"] and (args.duration <= 0 or time.time() - t0 < args.duration):
        now = time.time()
        # Nonstop hot-reload: pick up Auto-R&D whitelist without process restart.
        try:
            cur_mtime = PARAMS_PATH.stat().st_mtime if PARAMS_PATH.exists() else 0.0
        except OSError:
            cur_mtime = 0.0
        if cur_mtime > params_mtime:
            params = load_live_exec_params()
            params_mtime = float(params.get("mtime") or cur_mtime)
            _log(f"HOT_RELOAD cycle={params.get('cycle_id')} whitelist={params.get('whitelist')}")

        bb = ba = mid = 0.0
        wobi = ofi = micro_skew_bp = 0.0
        l1_ratio = 0.5
        tb_200ms = ta_200ms = 0.0
        try:
            snap = _load_feeder_book()
            if snap is not None:
                bb = float(snap.get("best_bid") or 0)
                ba = float(snap.get("best_ask") or 0)
                mid = float(snap.get("mid") or ((bb + ba) / 2 if bb and ba else 0))
                bids = snap.get("bids") or []
                asks = snap.get("asks") or []
                m = eng.update_and_evaluate(bids, asks, bb, ba, now)
                wobi = float(m.get("wobi") or 0.0)
                ofi = float(m.get("recent_ofi") or m.get("ofi") or 0.0)
                micro_px = float(m.get("micro_price") or mid)
                micro_skew_bp = (micro_px - mid) / mid * 1e4 if mid > 0 else 0.0
                bid_sz = float(snap.get("best_bid_size") or 0)
                ask_sz = float(snap.get("best_ask_size") or 0)
                den = bid_sz + ask_sz
                l1_ratio = (bid_sz / den) if den > 0 else 0.5
            else:
                bb, ba, mid = fetch_public_board()
                m = eng.update_and_evaluate(
                    [{"price": bb, "size": 0.01}],
                    [{"price": ba, "size": 0.01}],
                    bb,
                    ba,
                    now,
                )
                wobi = float(m.get("wobi") or 0.0)
                ofi = float(m.get("recent_ofi") or m.get("ofi") or 0.0)
        except Exception as exc:
            _log(f"FEED_ERR {exc}")
            time.sleep(0.5)
            continue

        if bb <= 0 or ba <= 0:
            time.sleep(0.2)
            continue

        bridge_st = read_bridge_state(state_path)
        pos = sync_pos_from_bridge(bridge_st, pos, mid, now)

        side, px, reason, emergency = decide_wobimm4x2_prot(
            pos=pos,
            now=now,
            mid=mid,
            bb=bb,
            ba=ba,
            wobi=wobi,
            ofi=ofi,
            micro_skew_bp=micro_skew_bp,
            l1_ratio=l1_ratio,
            tb_200ms=tb_200ms,
            ta_200ms=ta_200ms,
            min_hold_sec=float(MIN_HOLD_SEC),
        )
        target = side_price_to_target(side, pos)
        if abs(target) > 1:
            _log(f"REJECT_LOCAL abs(target)>1 got={target}")
            time.sleep(0.2)
            continue

        if side is None:
            limit_ticks = int(round(mid)) if mid > 0 else 0
        elif emergency:
            limit_ticks = deep_cross_ticks(side, bb, ba)
        else:
            limit_ticks = maker_ticks(side, float(px or mid), bb, ba)

        if last_target is None or target != last_target or args.heartbeat:
            payload = {
                "strategy_id": STRATEGY,
                "target": int(target),
                "reason": reason,
                "limit_price_ticks": int(limit_ticks),
                "ts_ms": int(time.time() * 1000),
            }
            try:
                res = send_intent(uds, payload)
                last_target = target
                _log(
                    f"SIGNAL target={target} reason={reason} wobi={wobi:.3f} ofi={ofi:.3f} "
                    f"-> required={res.get('required')} pending={res.get('pending')} "
                    f"actual={res.get('actual')} would_submit={res.get('would_submit_lots')} "
                    f"ok={res.get('ok')} rejected={res.get('rejected')} "
                    f"rej={res.get('reject_reason')}"
                )
            except Exception as exc:
                _log(f"UDS_ERR {exc}")

        time.sleep(float(args.interval))

    _log("SIGNAL_STOP")
    _assert_no_private_api()
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="WOBIMM4x2_PROT → gapcore UDS signal")
    ap.add_argument("--uds", default=DEFAULT_UDS)
    ap.add_argument("--state", default=DEFAULT_STATE)
    ap.add_argument("--duration", type=float, default=0.0, help="seconds (0=forever)")
    ap.add_argument("--interval", type=float, default=0.5)
    ap.add_argument("--demo", action="store_true", help="forced target burst for PAPER soak")
    ap.add_argument("--heartbeat", action="store_true", help="re-send target every loop")
    args = ap.parse_args()
    _assert_no_private_api()
    if args.demo:
        return run_demo_burst(args.uds, args.duration if args.duration > 0 else 70.0)
    return run_live_signal(args)


if __name__ == "__main__":
    raise SystemExit(main())
