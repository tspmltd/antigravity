#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M1 (P1_MS1_CSR521 + P2_VR1_3STATE) signal → gapcore m1-live-bridge UDS.

Python owns brain only. Inventory / fills belong to Go (Private WS).
live_bridge_mode=True on LaneBMakerEngine → zero simulated QUEUE/BBO fills.

LIVE bridge contracts (3 principles — do not regress):
  1) Edge-trigger: 1 signal = 1 trade; after flat, wait signal-dark before re-entry
     (enforced in lane_b_maker need_signal_dark + cooldown).
  2) 1s bar sync: UDS intents emit only when a 1s bar is finalized (Shadow parity),
     not on every 100ms feeder tick.
  3) Non-cross limits: desired_limit_price_ticks / live quote_px pull inside book.

Market tip: FeederIpcClient(/tmp/agy_feeder_live.sock) + IncrementalM2Features.
Governance: never imports Private API. WIRE=NO LIVE=OFF AUTO_APPLY_LIVE=False.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Set, Tuple

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
AUTO_APPLY_LIVE = False
ENABLE_REAL_TRADING = False
assert (
    WIRE == "NO"
    and ENFORCE == 0
    and LIVE == "OFF"
    and AUTO_APPLY is False
    and AUTO_APPLY_LIVE is False
    and ENABLE_REAL_TRADING is False
), "GOVERNANCE_VIOLATION"

from scripts.portfolio_runtime.features_incremental import IncrementalM2Features  # noqa: E402
from scripts.portfolio_runtime.ipc_client import (  # noqa: E402
    DEFAULT_LIVE_SOCK,
    FeederIpcClient,
)
from scripts.portfolio_runtime.lane_b_maker import (  # noqa: E402
    SID_P1,
    SID_P2,
    LaneBMakerEngine,
)

DEFAULT_UDS = "/tmp/gapcore_m1.sock"
DEFAULT_STATE = "/tmp/gapcore_m1_state.json"
DEFAULT_FEEDER_SOCK = DEFAULT_LIVE_SOCK
JST = timezone(timedelta(hours=9))

_FORBIDDEN_MODS = (
    "core.bitflyer_client",
    "antigravity.quant_pipeline.run_wobimm_live",
)


def _iso() -> str:
    return datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S JST")


def _log(msg: str) -> None:
    print(f"[{_iso()}] {msg}", flush=True)


def _assert_no_private_api() -> None:
    for name in _FORBIDDEN_MODS:
        if name in sys.modules:
            raise RuntimeError(f"FORBIDDEN_IMPORT_LOADED: {name}")


def _read_bridge_state(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _uds_send(uds: str, payload: Dict[str, Any], timeout: float = 1.0) -> Dict[str, Any]:
    raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(uds)
        sock.sendall(raw)
        buf = b""
        while b"\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf += chunk
    if not buf:
        return {}
    return json.loads(buf.split(b"\n", 1)[0].decode())


def _urgency_for_actions(actions: list) -> Tuple[str, str]:
    joined = " ".join(actions)
    if "FLATTEN_HARD" in joined:
        return "EMERGENCY_MARKET", "FLATTEN_HARD"
    if "SOFT_60S_TAKER" in joined:
        return "EMERGENCY_MARKET", "SOFT_60S_TAKER"
    if "L0_EARLY_ADVERSE" in joined:
        return "PASSIVE_BBO", "L0_EARLY_ADVERSE"
    if ":TP:" in joined or joined.endswith(":TP") or ":TP@" in joined or "reason=TP" in joined:
        return "PASSIVE_BBO", "TP"
    if "EDGE_GONE" in joined:
        return "PASSIVE_BBO", "EDGE_GONE"
    if "FLATTEN_SOFT" in joined or "CSR521_SOFT" in joined:
        return "PASSIVE_BBO", "FLATTEN_SOFT"
    if "ENTRY" in joined or "REPEG" in joined:
        return "PASSIVE_BBO", "ENTRY"
    return "PASSIVE_BBO", "m1_target"


def intent_from_engine(
    eng: LaneBMakerEngine,
    sid: str,
    *,
    bb: float,
    ba: float,
    actions: list,
) -> Dict[str, Any]:
    target = int(eng.desired_target_lots(sid))
    sid_actions = [a for a in actions if sid in a]
    urg, reason = _urgency_for_actions(sid_actions or actions)
    slot = eng._slots[sid]
    if target == 0 and slot.pos != 0.0:
        if slot.exit_quoting and getattr(slot, "exit_kind_soft", ""):
            reason = str(slot.exit_kind_soft)
            urg = "EMERGENCY_MARKET" if reason in ("FLATTEN_HARD", "SOFT_60S_TAKER") else "PASSIVE_BBO"
        elif reason not in (
            "FLATTEN_HARD",
            "SOFT_60S_TAKER",
            "FLATTEN_SOFT",
            "TP",
            "L0_EARLY_ADVERSE",
            "EDGE_GONE",
        ):
            reason = "FLATTEN_SOFT"
    if target != 0 and slot.quoting and reason == "m1_target":
        reason = "MS1_CSR521_ENTRY" if sid == SID_P1 else "VR1_3STATE_ENTRY"
        urg = "PASSIVE_BBO"
    px = int(eng.desired_limit_price_ticks(sid, bb=bb, ba=ba))
    return {
        "strategy_id": sid,
        "target": target,
        "reason": reason,
        "limit_price_ticks": px,
        "ts_ms": int(time.time() * 1000),
        "urgency": urg,
        "type": "intent",
    }


def sync_venue(eng: LaneBMakerEngine, state: Dict[str, Any], now: float) -> None:
    for key, sid in (("p1", SID_P1), ("p2", SID_P2)):
        slot = state.get(key) or {}
        eng.apply_venue_snapshot(
            sid,
            actual_lots=int(slot.get("actual") or 0),
            avg_entry=float(slot.get("avg_entry_px") or 0.0),
            pending_lots=int(slot.get("pending") or 0),
            now=now,
        )


def parse_enabled_slots(raw: str) -> Set[str]:
    text = (raw or "").strip()
    if not text:
        return {SID_P1, SID_P2}
    out: Set[str] = set()
    for part in text.replace("|", ",").replace(" ", ",").split(","):
        sid = part.strip()
        if not sid:
            continue
        if sid not in (SID_P1, SID_P2):
            raise ValueError(f"unknown slot id {sid!r}")
        out.add(sid)
    if not out:
        raise ValueError("enabled_slots empty")
    return out


def tip_from_frame(
    feats: IncrementalM2Features, fr: Any
) -> Tuple[Dict[str, float], float, float, float, float, float, float]:
    tip = feats.on_tick(fr)
    bb = float(fr.bb)
    ba = float(fr.ba)
    mid = float(fr.mid) if float(fr.mid) > 0 else ((bb + ba) / 2.0 if bb > 0 and ba > bb else 0.0)
    now = float(fr.wall_ms) / 1000.0
    buy = float(fr.print_buy_qty)
    sell = float(fr.print_sell_qty)
    if float(tip.get("spread_bp") or 0.0) <= 0 and bb > 0 and ba > bb:
        tip["spread_bp"] = (ba - bb) / bb * 1e4
    tip.setdefault("cancel_spike_no_taker", float(tip.get("cancel_spike_no_taker") or 0.0))
    tip.setdefault("book_replenish_ratio", float(tip.get("book_replenish_ratio") or 0.0))
    tip.setdefault("recent_ofi", float(tip.get("recent_ofi") or 0.0))
    tip.setdefault("wobi", float(tip.get("wobi") or 0.0))
    return tip, now, bb, ba, mid, buy, sell


def run_loop(
    *,
    uds: str,
    state_path: Path,
    poll_ms: int = 100,
    enabled_slots: Optional[Set[str]] = None,
    feeder_sock: str = DEFAULT_FEEDER_SOCK,
) -> None:
    _assert_no_private_api()
    eng = LaneBMakerEngine(live_bridge_mode=True)
    assert eng.live_bridge_mode is True
    assert ENABLE_REAL_TRADING is False
    enabled = enabled_slots or {SID_P1, SID_P2}
    client = FeederIpcClient(feeder_sock)
    feats = IncrementalM2Features()
    stop = {"flag": False}
    last_hb = 0.0
    frames = 0
    bar_emits = 0
    nonzero_n = 0
    last_sent: Dict[str, Tuple[int, int, str]] = {}

    def _stop(*_a):
        stop["flag"] = True

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    _log(
        f"M1_SIGNAL_START uds={uds} feeder_sock={feeder_sock} live_bridge_mode=1 "
        f"bar_sync=1s edge_trigger=1 non_cross=1 enabled_slots="
        f"{'|'.join(s for s in (SID_P1, SID_P2) if s in enabled)} WIRE=NO LIVE=OFF"
    )

    try:
        while not stop["flag"]:
            _assert_no_private_api()
            fr = client.drain(max_n=32)
            if fr is None:
                fr = client.recv(timeout_ms=float(poll_ms))
            if fr is None:
                time.sleep(0.001)
                continue
            frames += 1
            try:
                tip, now, bb, ba, mid, buy, sell = tip_from_frame(feats, fr)
            except Exception as e:
                _log(f"FEED_PARSE_ERR {e}")
                continue

            if bb <= 0 or ba <= bb:
                continue

            sync_venue(eng, _read_bridge_state(state_path), now)

            # Principle 2: detect 1s bar finalize (Shadow uses int(signal_ts) roll).
            sec_before = int(getattr(eng, "_sec_id", int(now)))
            bucket_open_before = bool(getattr(eng, "_bucket_open", False))

            res = eng.step(
                tip,
                now=now,
                bb=bb,
                ba=ba,
                mid=mid if mid > 0 else (bb + ba) / 2.0,
                print_buy=buy,
                print_sell=sell,
                tf_paused=False,
            )
            sec_after = int(getattr(eng, "_sec_id", int(now)))
            bar_finalized = bucket_open_before and sec_after != sec_before
            # Also treat explicit entry/exit intents as bar-eval outputs.
            bar_finalized = bar_finalized or bool(res.actions or res.intents or res.entries or res.exits)

            for a in res.actions:
                if "FILL_ENTRY" in a or (a.startswith("LB:") and ":FILL_EXIT:" in a and "LIVE_" not in a):
                    if "LIVE_" not in a and eng.live_bridge_mode:
                        raise RuntimeError(f"SIM_FILL_CONTAMINATION {a}")

            # Principle 2: UDS only on 1s bar finalize (no 100ms level spam).
            if not bar_finalized:
                now_wall = time.time()
                if now_wall - last_hb >= 5.0:
                    last_hb = now_wall
                    micro = eng.micro_telemetry()
                    _log(
                        f"M1_SIGNAL_HB frames={frames} bar_emits={bar_emits} gaps={client.gaps} "
                        f"wobi_1s={micro.get('wobi_1s')} ofi_1s={micro.get('ofi_1s')} "
                        f"spread_bp={micro.get('spread_bp')} "
                        f"P1_target={eng.desired_target_lots(SID_P1) if SID_P1 in enabled else 0} "
                        f"nonzero_bar_intents={nonzero_n} "
                        f"need_dark_p1={eng._slots[SID_P1].need_signal_dark}"
                    )
                continue

            bar_emits += 1
            for sid in (SID_P1, SID_P2):
                if sid not in enabled:
                    payload = {
                        "strategy_id": sid,
                        "target": 0,
                        "reason": "slot_disabled",
                        "limit_price_ticks": int(bb),
                        "ts_ms": int(time.time() * 1000),
                        "urgency": "PASSIVE_BBO",
                        "type": "intent",
                    }
                else:
                    payload = intent_from_engine(eng, sid, bb=bb, ba=ba, actions=list(res.actions))
                    if int(payload.get("target") or 0) != 0:
                        nonzero_n += 1
                key = (
                    int(payload.get("target") or 0),
                    int(payload.get("limit_price_ticks") or 0),
                    str(payload.get("reason") or ""),
                )
                # Skip duplicate level re-send of identical target/px/reason.
                if last_sent.get(sid) == key and sid in enabled:
                    continue
                last_sent[sid] = key
                try:
                    resp = _uds_send(uds, payload)
                    if resp.get("reject_reason") in ("staged_no_submit", "slot_disabled"):
                        pass
                except FileNotFoundError:
                    _log("UDS_MISSING (bridge not listening)")
                except Exception as e:
                    _log(f"UDS_ERR {e}")

            now_wall = time.time()
            if now_wall - last_hb >= 5.0:
                last_hb = now_wall
                micro = eng.micro_telemetry()
                _log(
                    f"M1_SIGNAL_HB frames={frames} bar_emits={bar_emits} gaps={client.gaps} "
                    f"wobi_1s={micro.get('wobi_1s')} ofi_1s={micro.get('ofi_1s')} "
                    f"spread_bp={micro.get('spread_bp')} "
                    f"P1_target={eng.desired_target_lots(SID_P1) if SID_P1 in enabled else 0} "
                    f"nonzero_bar_intents={nonzero_n} "
                    f"need_dark_p1={eng._slots[SID_P1].need_signal_dark}"
                )
    finally:
        client.close()
        _log("M1_SIGNAL_STOP")


def main() -> int:
    ap = argparse.ArgumentParser(description="M1 gapcore signal (STAGED-safe; 3 principles)")
    ap.add_argument("--uds", default=DEFAULT_UDS)
    ap.add_argument("--state", default=DEFAULT_STATE)
    ap.add_argument("--poll-ms", type=int, default=100)
    ap.add_argument("--feeder-sock", default=DEFAULT_FEEDER_SOCK)
    ap.add_argument("--slots", default="", help="enabled slots e.g. P1_MS1_CSR521")
    args = ap.parse_args()
    if Path(args.feeder_sock).resolve() == Path("/tmp/agy_feeder_shadow.sock").resolve():
        raise SystemExit("REFUSE: must not bind shadow feeder sock")
    enabled = parse_enabled_slots(args.slots)
    run_loop(
        uds=args.uds,
        state_path=Path(args.state),
        poll_ms=args.poll_ms,
        enabled_slots=enabled,
        feeder_sock=args.feeder_sock,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
