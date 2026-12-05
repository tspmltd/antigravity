#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""VR1 signal-only process → gapcore UDS Target bridge.

Parity with Unified DRYRUN `VR1` (non-PROT) in
`run_unified_dryrun_platform.decide_*`:
  ENTRY: spread_bp >= 2.0 AND ofi > 0 AND wobi >= 0.15 → BUY @ bb
  EXIT: MAX_HOLD 90s → TP 1.5bp → SL -4.0bp → soft/resting

Emits Target ∈ {-1,0,+1} to /tmp/gapcore_vr1.sock.
NEVER imports Private API / sendchildorder. Inventory belongs to gapcore.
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

# Signal process stays research-isolated; gapcore owns LIVE wire.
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

STRATEGY = "VR1"
DEFAULT_UDS = "/tmp/gapcore_vr1.sock"
DEFAULT_STATE = "/tmp/gapcore_vr1_state.json"
JST = timezone(timedelta(hours=9))

# Unified DRYRUN constants (run_unified_dryrun_platform.py)
MAX_HOLD_S = 90.0
TP_BP = 1.5
SL_BP = -4.0
ENTRY_SPREAD_BP = 2.0
ENTRY_WOBI = 0.15
EMERGENCY_CROSS_TICKS = 3

_FORBIDDEN_MODS = (
    "core.bitflyer_client",
    "antigravity.quant_pipeline.run_wobimm_live",
    "antigravity.quant_pipeline.run_wobimm4x2_prot_live",
)


@dataclass
class PosState:
    side: str
    entry_price: float
    entry_time: float
    mfe_bp: float = 0.0


def _iso() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")


def _log(msg: str) -> None:
    print(f"[{_iso()}] {msg}", flush=True)


def _assert_no_private_api() -> None:
    for name in _FORBIDDEN_MODS:
        if name in sys.modules:
            raise RuntimeError(f"FORBIDDEN_IMPORT_LOADED: {name}")


def _load_wobi_engine():
    from antigravity.quant_pipeline.run_dryrun_tf2b_wobi3 import (  # noqa: E402
        WOBIDirectionalEngine3,
    )

    return WOBIDirectionalEngine3()


def decide_vr1(
    *,
    pos: Optional[PosState],
    now: float,
    mid: float,
    bb: float,
    ba: float,
    wobi: float,
    ofi: float,
    spread_bp: float,
) -> Tuple[Optional[str], Optional[float], str, bool]:
    """Identical decision surface to Unified DRYRUN VR1 (non-PROT).

    Returns (side, px, reason, emergency_cross).
    emergency_cross → deep LIMIT cross (never MARKET).
    """
    if pos is not None:
        age = now - pos.entry_time
        if pos.side == "BUY":
            ret_bp = (
                ((mid - pos.entry_price) / pos.entry_price * 1e4)
                if pos.entry_price > 0
                else 0.0
            )
        else:
            ret_bp = (
                ((pos.entry_price - mid) / pos.entry_price * 1e4)
                if pos.entry_price > 0
                else 0.0
            )
        pos.mfe_bp = max(float(pos.mfe_bp), float(ret_bp))

        # A) MAX_HOLD first (strict90)
        if age >= MAX_HOLD_S:
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = bb if exit_side == "SELL" else ba
            return (
                exit_side,
                exit_px,
                f"MAX_HOLD_CROSS (ret={ret_bp:+.2f}bp age={age:.1f}s)",
                True,
            )

        # C) TP maker
        if ret_bp >= TP_BP and age < MAX_HOLD_S:
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = ba if exit_side == "SELL" else bb
            return exit_side, exit_px, f"TP (ret={ret_bp:+.2f}bp age={age:.1f}s)", False

        # D) SL
        if ret_bp <= SL_BP:
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = bb if exit_side == "SELL" else ba
            return exit_side, exit_px, f"SL (ret={ret_bp:+.2f}bp age={age:.1f}s)", True

        if age >= 25.0 and (
            (pos.side == "BUY" and ofi < -0.10) or (pos.side == "SELL" and ofi > 0.10)
        ):
            exit_side = "SELL" if pos.side == "BUY" else "BUY"
            exit_px = ba if exit_side == "SELL" else bb
            return (
                exit_side,
                exit_px,
                f"SOFT_EXIT (ret={ret_bp:+.2f}bp age={age:.1f}s)",
                False,
            )

        exit_side = "SELL" if pos.side == "BUY" else "BUY"
        exit_px = ba if exit_side == "SELL" else bb
        return exit_side, exit_px, "RESTING_EXIT", False

    # ENTRY — VR1 BUY-only vacuum/spread
    if spread_bp >= ENTRY_SPREAD_BP and ofi > 0 and wobi >= ENTRY_WOBI:
        return "BUY", bb, "VR1_SPREAD_BUY", False
    return None, None, "PULL", False


def side_price_to_target(side: Optional[str], pos: Optional[PosState]) -> int:
    if side is None:
        if pos is None:
            return 0
        return 1 if pos.side == "BUY" else -1
    side_u = side.upper()
    if pos is None:
        if side_u == "BUY":
            return 1
        if side_u == "SELL":
            return -1
        return 0
    return 0  # exit → flatten


def deep_cross_ticks(side: str, bb: float, ba: float, ticks: int = EMERGENCY_CROSS_TICKS) -> int:
    t = max(1, min(5, int(ticks)))
    if side.upper() == "SELL":
        return int(bb) - t
    return int(ba) + t


def maker_ticks(side: str, px: float, bb: float, ba: float) -> int:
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


def sync_pos_from_bridge(
    state: Dict[str, Any], pos: Optional[PosState], mid: float, now: float
) -> Optional[PosState]:
    actual = int(state.get("actual") or 0)
    if actual == 0:
        return None
    side = "BUY" if actual > 0 else "SELL"
    if pos is not None and pos.side == side:
        return pos
    return PosState(side=side, entry_price=float(mid or 1.0), entry_time=now)


def fetch_public_board(product: str = "FX_BTC_JPY") -> Tuple[float, float, float]:
    url = f"https://api.bitflyer.com/v1/getboard?product_code={product}"
    req = urllib.request.Request(url, headers={"User-Agent": "vr1-gapcore-signal/1.0"})
    with urllib.request.urlopen(req, timeout=3) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    bb = float(data["bids"][0]["price"])
    ba = float(data["asks"][0]["price"])
    mid = (bb + ba) / 2.0
    return bb, ba, mid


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
    _log(
        f"SIGNAL_START strategy={STRATEGY} uds={uds} feeder={FEEDER_LATEST} "
        f"lot=0.001 private_api=FORBIDDEN never_MARKET=1 "
        f"entry=spread>={ENTRY_SPREAD_BP}&ofi>0&wobi>={ENTRY_WOBI} "
        f"max_hold={MAX_HOLD_S}s tp={TP_BP} sl={SL_BP}"
    )

    t0 = time.time()
    while not stop["flag"] and (args.duration <= 0 or time.time() - t0 < args.duration):
        now = time.time()
        bb = ba = mid = 0.0
        wobi = ofi = 0.0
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

        spread_bp = (ba - bb) / bb * 1e4 if bb > 0 else 0.0
        bridge_st = read_bridge_state(state_path)
        pos = sync_pos_from_bridge(bridge_st, pos, mid, now)

        side, px, reason, emergency = decide_vr1(
            pos=pos,
            now=now,
            mid=mid,
            bb=bb,
            ba=ba,
            wobi=wobi,
            ofi=ofi,
            spread_bp=spread_bp,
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
            # Hard lock: never emit MARKET
            assert "MARKET" not in reason.upper() or "CROSS" in reason.upper()
            try:
                res = send_intent(uds, payload)
                last_target = target
                _log(
                    f"SIGNAL target={target} reason={reason} "
                    f"spread={spread_bp:.2f} wobi={wobi:.3f} ofi={ofi:.3f} "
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
    ap = argparse.ArgumentParser(description="VR1 → gapcore UDS signal")
    ap.add_argument("--uds", default=DEFAULT_UDS)
    ap.add_argument("--state", default=DEFAULT_STATE)
    ap.add_argument("--duration", type=float, default=0.0)
    ap.add_argument("--interval", type=float, default=0.5)
    ap.add_argument("--heartbeat", action="store_true")
    args = ap.parse_args()
    _assert_no_private_api()
    return run_live_signal(args)


if __name__ == "__main__":
    raise SystemExit(main())
