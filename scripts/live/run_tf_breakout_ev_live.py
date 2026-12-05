#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TF_BREAKOUT_FLOW_EV_900 LIVE runner — 0.001 BTC, never MARKET.

Gates: GO_TF_EV_LIVE.flag ACTIVE + wire=YES + live=ON + auto_apply_live=false
       + CONFIRM_GO + ENABLE_REAL_TRADING + --confirm-go TF_BREAKOUT_FLOW_EV_900

SIGTERM/SIGINT → cancel_all + deep-cross flatten until venue_net≈0.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.bitflyer_client import BitFlyerClient  # noqa: E402
from scripts.live.tf_breakout_ev_live import (  # noqa: E402
    AUTO_APPLY_LIVE,
    FLAT_EPS,
    MIN_COLLATERAL_REFUSE_JPY,
    MIN_COLLATERAL_START_JPY,
    PRODUCT,
    SIZE_BTC,
    STRATEGY_ID,
)
from scripts.live.tf_breakout_ev_live.engine import TfBreakoutEvEngine  # noqa: E402
from scripts.live.tf_breakout_ev_live.gates import (  # noqa: E402
    CONFIRM_TOKEN,
    GO_FLAG,
    go_status,
    refuse_real_wire,
    wire_mode_label,
    write_go_flag,
)
from scripts.live.tf_breakout_ev_live.kill_switch import KillSwitch  # noqa: E402
from scripts.live.tf_breakout_ev_live.oid_ledger import ClaimedOidLedger  # noqa: E402
from scripts.live.tf_pfill_live import discord_notify as _discord  # noqa: E402
from scripts.live.tf_pfill_live.oms import TfLiveOms  # noqa: E402
from scripts.research.tf_dryrun.engine import (  # noqa: E402
    DEFAULT_TAPE_ROOT,
    compute_tf_features,
    load_recent_chunk,
    peak_rss_mb,
)

assert AUTO_APPLY_LIVE is False, "AUTO_APPLY_LIVE must stay false"

JST = timezone(timedelta(hours=9))
OUT_DIR = ROOT / "data" / "mm_research" / "tf_breakout_ev_live"
DEFAULT_HEARTBEAT = OUT_DIR / "heartbeat.json"
DEFAULT_LEDGER = OUT_DIR / "events.jsonl"
DEFAULT_OID = OUT_DIR / "claimed_oids.json"
DEFAULT_KILL = OUT_DIR / "kill_switch.json"
AUDIT_LEDGER = ROOT / "data" / "audit" / "live_execution_ledger.jsonl"

_STOP = False
_OMS: Optional[TfLiveOms] = None
_ENGINE: Optional[TfBreakoutEvEngine] = None
_KILL: Optional[KillSwitch] = None


def _load_env() -> None:
    env = ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _write_json(path: Path, obj: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _append_jsonl(path: Path, rows: List[Dict[str, Any]]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fp:
        for row in rows:
            r = dict(row)
            r.setdefault("ts_jst", datetime.now(JST).isoformat())
            fp.write(json.dumps(r, ensure_ascii=False) + "\n")


def _audit(event: str, **kwargs: Any) -> None:
    row = {"event": event, "strategy": STRATEGY_ID, **kwargs}
    _append_jsonl(AUDIT_LEDGER, [row])


def _collateral_jpy(client: BitFlyerClient) -> float:
    try:
        col = client.get_collateral() or {}
        return float(col.get("collateral") or 0.0)
    except Exception:
        return 0.0


def _competing_live_procs() -> List[str]:
    out = subprocess.check_output(
        [
            "bash",
            "-lc",
            "pgrep -af 'run_tf_live|run_tf_breakout_ev_live|run_wobimm_live|"
            "run_wobimm4x2_prot_live|run_ms1_wobi_live|run_tf2b_wobi3_live|"
            "vr1-live-bridge|wobimm-live-bridge|inventory_hazard_bridge' || true",
        ],
        text=True,
    )
    me = str(os.getpid())
    filtered: List[str] = []
    for ln in out.splitlines():
        if not ln.strip() or "pgrep" in ln:
            continue
        parts = ln.split(None, 1)
        if parts and parts[0] == me:
            continue  # self
        filtered.append(ln)
    return filtered


def flatten_venue(oms: TfLiveOms, *, bb: float, ba: float, max_rounds: int = 5) -> float:
    """Cancel all + deep-cross until flat (or rounds exhausted). Returns final net."""
    for _ in range(max_rounds):
        oms.cancel_all()
        snap = oms.reconcile()
        if abs(snap.net_btc) < FLAT_EPS:
            return float(snap.net_btc)
        side = "SELL" if snap.net_btc > 0 else "BUY"
        oms.deep_cross_close(side=side, bb=bb, ba=ba, ticks=5)
        time.sleep(0.5)
        snap = oms.reconcile()
        if abs(snap.net_btc) < FLAT_EPS:
            return float(snap.net_btc)
    return float((oms.last_snap or oms.reconcile()).net_btc)


def _on_signal(signum: int, _frame: object) -> None:
    global _STOP
    _STOP = True
    print(f"[tf_ev_live] signal={signum} cancel_all+flatten", flush=True)
    if _OMS is not None:
        try:
            # best-effort book from last heartbeat mid
            bb = ba = 0.0
            try:
                hb = json.loads(DEFAULT_HEARTBEAT.read_text()) if DEFAULT_HEARTBEAT.exists() else {}
                bb = float(hb.get("bb") or 0.0)
                ba = float(hb.get("ba") or 0.0)
            except Exception:
                pass
            if bb <= 0 or ba <= 0:
                snap = _OMS.reconcile()
                # use avg as proxy
                px = float(snap.avg_entry_px or 0.0) or 1.0
                bb, ba = px, px
            net = flatten_venue(_OMS, bb=bb, ba=ba)
            print(f"[tf_ev_live] flatten_net={net:.8f}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[tf_ev_live] flatten_error {exc}", flush=True)


def _p_hardstop_contev(
    *,
    hold_sec: float = 0.0,
    drawdown_bp: float = 0.0,
    mfe_recovery_bp: float = 0.0,
) -> tuple[float, float]:
    """LUT p_hardstop + ContEV. Invalid LUT → (0,0) so TF SL/surge remain primary."""
    try:
        from antigravity.quant_pipeline.distilled_policy import (
            continuation_ev_bp,
            get_policy_lut,
        )

        lut = get_policy_lut()
        ev = lut.evaluate_inventory_hazard(hold_sec, drawdown_bp, mfe_recovery_bp)
        if not ev.get("hazard_valid"):
            return 0.0, 0.0
        p_h = float(ev.get("p_hardstop") or 0.0)
        cev = continuation_ev_bp(p_h, max(0.0, float(mfe_recovery_bp)))
        if cev != cev:  # NaN
            cev = 0.0
        return p_h, float(cev)
    except Exception:
        return 0.0, 0.0


def preflight(*, require_start_col: bool = True) -> Dict[str, Any]:
    _load_env()
    client = BitFlyerClient(enable_real_trading=False, max_order_size=SIZE_BTC)
    collateral = client.get_collateral() or {}
    positions = client.get_positions(product_code=PRODUCT) or []
    orders = client.get_child_orders(product_code=PRODUCT, child_order_state="ACTIVE") or []
    if not isinstance(positions, list):
        positions = []
    if not isinstance(orders, list):
        orders = []
    from scripts.live.tf_pfill_live.oms import net_from_positions

    net, avg = net_from_positions(positions)
    col = float(collateral.get("collateral") or 0.0)
    competing = _competing_live_procs()
    # exclude this process name when checking from outside
    competing = [c for c in competing if "run_tf_breakout_ev_live.py" not in c or "preflight" in c]
    ok = {
        "orders_0": len(orders) == 0,
        "flat": abs(net) < FLAT_EPS,
        "collateral": col >= (MIN_COLLATERAL_START_JPY if require_start_col else MIN_COLLATERAL_REFUSE_JPY),
        "no_compete": len(competing) == 0,
    }
    return {
        "collateral_jpy": col,
        "net_btc": net,
        "avg_entry": avg,
        "active_orders": len(orders),
        "competing": competing,
        "ok": ok,
        "pass": all(ok.values()),
    }


def main(argv: Optional[List[str]] = None) -> int:
    global _OMS, _ENGINE, _KILL, _STOP
    ap = argparse.ArgumentParser(description="TF_BREAKOUT_FLOW_EV_900 LIVE")
    ap.add_argument("--tape-root", type=Path, default=DEFAULT_TAPE_ROOT)
    ap.add_argument("--heartbeat", type=Path, default=DEFAULT_HEARTBEAT)
    ap.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    ap.add_argument("--oid-ledger", type=Path, default=DEFAULT_OID)
    ap.add_argument("--kill-path", type=Path, default=DEFAULT_KILL)
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--ring-minutes", type=float, default=30.0)
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--real", action="store_true", help="Attempt real wire (still gated)")
    ap.add_argument("--confirm-go", default="", help=f"Must equal {CONFIRM_TOKEN}")
    ap.add_argument("--preflight-only", action="store_true")
    ap.add_argument("--dry-run-loop", action="store_true")
    args = ap.parse_args(argv)

    _load_env()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    pf = preflight(require_start_col=True)
    print(
        f"[tf_ev_live] PREFLIGHT collateral={pf['collateral_jpy']:.4f} "
        f"net={pf['net_btc']:.8f} orders={pf['active_orders']} "
        f"compete={len(pf['competing'])} pass={pf['pass']}",
        flush=True,
    )
    for c in pf["competing"]:
        print(f"[tf_ev_live] COMPETE {c}", flush=True)
    if args.preflight_only:
        return 0 if pf["pass"] else 2

    if pf["collateral_jpy"] < MIN_COLLATERAL_REFUSE_JPY:
        print(
            f"[tf_ev_live] REFUSE collateral<{MIN_COLLATERAL_REFUSE_JPY}",
            flush=True,
        )
        return 2

    refuse = refuse_real_wire(confirm_go=args.confirm_go)
    armed = (
        args.real
        and refuse is None
        and not args.dry_run_loop
        and pf["pass"]
        and pf["collateral_jpy"] >= MIN_COLLATERAL_START_JPY
    )
    if refuse:
        print(f"[tf_ev_live] wire_disarmed: {refuse}", flush=True)
    if args.dry_run_loop:
        print("[tf_ev_live] --dry-run-loop: wire forced OFF", flush=True)
    if args.real and not armed:
        print("[tf_ev_live] --real requested but gates failed — staying disarmed", flush=True)

    client = BitFlyerClient(enable_real_trading=armed, max_order_size=SIZE_BTC)
    oms = TfLiveOms(client, product=PRODUCT, size_btc=SIZE_BTC, wire_armed=armed)
    # OMS FLAT_EPS is tighter; EV uses 0.0005 for dust — OK
    _OMS = oms
    oid_ledger = ClaimedOidLedger(args.oid_ledger)
    kill = KillSwitch(args.kill_path)
    _KILL = kill
    if kill.state.stopped:
        print(f"[tf_ev_live] REFUSE kill_switch already stopped: {kill.state.stop_reason}", flush=True)
        return 2

    engine = TfBreakoutEvEngine(oms=oms, oid_ledger=oid_ledger)
    _ENGINE = engine
    wire = wire_mode_label(armed=armed)
    print(
        f"[tf_ev_live] start strategy={STRATEGY_ID} GO={go_status()} "
        f"WIRE={wire} LIVE={'ON' if armed else 'OFF'} size={SIZE_BTC} "
        f"product={PRODUCT} never_MARKET=1 auto_apply_live=false",
        flush=True,
    )
    _audit(
        "LIVE_START",
        wire=wire,
        live="ON" if armed else "OFF",
        go=go_status(),
        collateral_jpy=pf["collateral_jpy"],
        confirm_go=args.confirm_go,
        pid=os.getpid(),
    )

    if armed:
        snap = oms.reconcile()
        if snap.n_active != 0 or abs(snap.net_btc) >= FLAT_EPS:
            print(
                f"[tf_ev_live] REFUSE_START active={snap.n_active} net={snap.net_btc}",
                flush=True,
            )
            return 2

    try:
        col0 = _collateral_jpy(client)
        boot = _discord.format_boot_message(
            strategies=[STRATEGY_ID],
            wire=wire,
            live="ON" if armed else "OFF",
            size_btc=SIZE_BTC,
            collateral_jpy=col0,
        )
        st = _discord.post_discord(boot, blocking=True)
        print(f"[tf_ev_live] discord_boot_http={st}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[tf_ev_live] discord_boot_error {exc}", flush=True)

    cycles = 0
    bb = ba = 0.0
    while not _STOP:
        t0 = time.time()
        err = None
        n_ev = 0
        try:
            # kill / GO re-check
            kr = kill.check()
            if kr:
                print(f"[tf_ev_live] KILL {kr} — flatten+STOPPED", flush=True)
                flatten_venue(oms, bb=bb or 1.0, ba=ba or 1.0)
                write_go_flag(status="STOPPED", wire="NO", live="OFF", extra={"reason": kr})
                oms.wire_armed = False
                armed = False
                _audit("KILL_STOP", reason=kr)
                _STOP = True
                break
            if armed and refuse_real_wire(confirm_go=args.confirm_go) is not None:
                print("[tf_ev_live] GO revoked — flatten+disarm", flush=True)
                flatten_venue(oms, bb=bb or 1.0, ba=ba or 1.0)
                oms.wire_armed = False
                armed = False
                wire = "NO"

            col = _collateral_jpy(client)
            if col < MIN_COLLATERAL_REFUSE_JPY and armed:
                print(f"[tf_ev_live] collateral<{MIN_COLLATERAL_REFUSE_JPY} — kill", flush=True)
                kill.trip(f"collateral={col}")
                flatten_venue(oms, bb=bb or 1.0, ba=ba or 1.0)
                write_go_flag(
                    status="STOPPED",
                    wire="NO",
                    live="OFF",
                    extra={"reason": f"collateral={col}"},
                )
                _STOP = True
                break

            chunk = load_recent_chunk(args.tape_root, ring_minutes=args.ring_minutes)
            if chunk is None or chunk.n < 100:
                err = f"tape_warmup n={0 if chunk is None else chunk.n}"
            else:
                feats = compute_tf_features(chunk)
                feat = feats.get("breakout_flow_900s")
                if feat is None:
                    err = "missing_breakout_flow_900s"
                else:
                    i = chunk.n - 1
                    bb = float(chunk.bb[i]) if float(chunk.bb[i]) > 0 else float(chunk.mid[i])
                    ba = float(chunk.ba[i]) if float(chunk.ba[i]) > 0 else float(chunk.mid[i])
                    hold_s = 0.0
                    dd_bp = 0.0
                    mfe_rec = 0.0
                    if engine.pos is not None:
                        hold_s = max(0.0, time.time() - float(engine.pos.entry_t))
                        mid_i = float(chunk.mid[i])
                        from scripts.live.tf_breakout_ev_live.engine import pnl_bp as _pnl_bp

                        dd_bp = min(
                            0.0,
                            _pnl_bp(engine.pos.side, engine.pos.entry_px, mid_i),
                        )
                        mfe_rec = float(engine.pos.mfe_bp)
                    p_h, c_ev = _p_hardstop_contev(
                        hold_sec=hold_s,
                        drawdown_bp=dd_bp,
                        mfe_recovery_bp=mfe_rec,
                    )
                    before = len(engine.closed_trades)
                    events = engine.step_from_chunk(chunk, feat, p_hardstop=p_h, contev=c_ev)
                    n_ev = len(events)
                    _append_jsonl(args.ledger, events)
                    # kill on new closed trades
                    for tr in engine.closed_trades[before:]:
                        entry = float(tr.get("entry_px") or 0.0)
                        bp = float(tr.get("pnl_bp") or 0.0)
                        jpy = _discord.pnl_jpy(bp, entry, SIZE_BTC)
                        reason = kill.record_trade(pnl_jpy=jpy, pnl_bp=bp)
                        if reason:
                            print(f"[tf_ev_live] KILL_AFTER_TRADE {reason}", flush=True)
                            flatten_venue(oms, bb=bb, ba=ba)
                            write_go_flag(
                                status="STOPPED",
                                wire="NO",
                                live="OFF",
                                extra={"reason": reason},
                            )
                            _STOP = True
                            break
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}"
            print(f"[tf_ev_live] cycle_error {err}", flush=True)
            # Only BitFlyer/venue transport failures count toward MAX_API_ERRORS
            is_api = any(
                tok in err
                for tok in (
                    "BitFlyer",
                    "HTTPError",
                    "URLError",
                    "Timeout",
                    "Connection",
                    "get_collateral",
                    "get_positions",
                    "get_child",
                    "send_order",
                    "RequestException",
                )
            )
            if is_api:
                reason = kill.record_api_error()
                if reason:
                    print(f"[tf_ev_live] KILL_API {reason}", flush=True)
                    try:
                        flatten_venue(oms, bb=bb or 1.0, ba=ba or 1.0)
                    except Exception:
                        pass
                    write_go_flag(
                        status="STOPPED",
                        wire="NO",
                        live="OFF",
                        extra={"reason": reason},
                    )
                    _STOP = True

        cycles += 1
        hb = {
            "ts_jst": datetime.now(JST).isoformat(),
            "cycles": cycles,
            "error": err,
            "WIRE": wire_mode_label(armed=oms.wire_armed),
            "LIVE": "ON" if oms.wire_armed else "OFF",
            "GO_status": go_status(),
            "peak_rss_mb": peak_rss_mb(),
            "n_events": n_ev,
            "bb": bb,
            "ba": ba,
            "collateral_jpy": _collateral_jpy(client),
            "engine": engine.heartbeat_blob(),
            "kill": kill.state.to_dict(),
            "market_orders": engine.market_orders,
        }
        _write_json(args.heartbeat, hb)
        if cycles == 1 or cycles % 15 == 0 or n_ev or err:
            print(
                f"[tf_ev_live] cycle={cycles} events={n_ev} WIRE={hb['WIRE']} "
                f"LIVE={hb['LIVE']} col={hb['collateral_jpy']:.2f} "
                f"rss={hb['peak_rss_mb']:.1f}MB err={err}",
                flush=True,
            )
        if args.once or _STOP:
            break
        time.sleep(max(0.05, float(args.interval) - (time.time() - t0)))

    if _OMS is not None:
        try:
            net = flatten_venue(_OMS, bb=bb or 1.0, ba=ba or 1.0)
            print(f"[tf_ev_live] exit flatten_net={net:.8f}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[tf_ev_live] exit_flatten_error {exc}", flush=True)
    print("[tf_ev_live] exit clean", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
