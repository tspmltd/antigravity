#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M2 portfolio LIVE runner — 0.001 BTC / daily -500 JPY / dup-cap / netting.

Arm only when GO_M2_LIVE.flag ACTIVE + ENABLE_REAL_TRADING + CONFIRM_GO + --confirm-go.
AUTO_APPLY_LIVE remains False.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.bitflyer_client import BitFlyerClient  # noqa: E402
from scripts.live.m2_portfolio_live import (  # noqa: E402
    AUTO_APPLY_LIVE,
    CONFIRM_TOKEN,
    FLAT_EPS,
    MAX_GROSS_EXPOSURE_BTC,
    MIN_COLLATERAL_REFUSE_JPY,
    MIN_COLLATERAL_START_JPY,
    ORDER_SIZE_BTC,
    PRODUCT,
    STRATEGIES,
)
from scripts.live.m2_portfolio_live.gates import (  # noqa: E402
    go_status,
    refuse_real_wire,
    write_go_flag,
)
from scripts.live.m2_portfolio_live.kill_switch import KillSwitch  # noqa: E402
from scripts.live.m2_portfolio_live.portfolio_gate import (  # noqa: E402
    OpenLeg,
    PortfolioState,
    decide_entry,
)
from scripts.research.tf_dryrun.engine import (  # noqa: E402
    DEFAULT_TAPE_ROOT,
    compute_tf_features,
    load_recent_chunk,
)
from scripts.research.tf_dryrun.strategies import specs_by_id  # noqa: E402
from scripts.live.tf_pfill_live.oms import net_from_positions  # noqa: E402

assert AUTO_APPLY_LIVE is False

JST = timezone(timedelta(hours=9))
OUT_DIR = ROOT / "data" / "live" / "m2_portfolio_live"
STATE_PATH = OUT_DIR / "state.json"
TRADES_PATH = OUT_DIR / "live_trades.jsonl"
HEARTBEAT_PATH = OUT_DIR / "heartbeat.json"
KILL_PATH = OUT_DIR / "kill_switch.json"
PREFLIGHT_CFG = ROOT / "data" / "config" / "m2_live_preflight.json"

_STOP = False


def _on_signal(signum: int, _frame: object) -> None:
    global _STOP
    _STOP = True
    print(f"[m2_live] signal={signum}", flush=True)


def _load_env() -> None:
    """Load .env without clobbering LIVE arm vars already set by systemd/ExecStart."""
    protect = {
        "ENABLE_REAL_TRADING",
        "CONFIRM_GO",
        "MAX_ORDER_SIZE_BTC",
    }
    env = ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        if key in protect and key in os.environ:
            continue
        os.environ.setdefault(key, v.strip().strip('"').strip("'"))


def _write_json(path: Path, obj: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _append_trade(row: Dict[str, Any]) -> None:
    TRADES_PATH.parent.mkdir(parents=True, exist_ok=True)
    row = dict(row)
    row.setdefault("ts_jst", datetime.now(JST).isoformat())
    with TRADES_PATH.open("a", encoding="utf-8") as fp:
        fp.write(json.dumps(row, ensure_ascii=False) + "\n")
    # LIVE trade notify → canonical LIVE Discord channel (never raises)
    try:
        _notify_live_trade(row)
    except Exception:
        pass


def _notify_live_trade(row: Dict[str, Any]) -> None:
    """Post ENTRY/EXIT/NETTED to LIVE webhook when armed."""
    if not row.get("armed"):
        return
    ev = str(row.get("event") or "").upper()
    if ev not in ("ENTRY", "EXIT", "NETTED"):
        return
    from antigravity.quant_pipeline.live_discord import live_trade_embed, post_live_discord

    sid = str(row.get("strategy_id") or "?")
    side = str(row.get("side") or "?")
    ts = str(row.get("ts_jst") or datetime.now(JST).isoformat())
    if ev == "ENTRY":
        desc = (
            f"side=`{side}` entry=`{float(row.get('entry_px') or 0):,.0f}` "
            f"oid=`{row.get('oid')}`"
        )
        kind = "ENTRY"
    elif ev == "EXIT":
        desc = (
            f"side=`{side}` entry=`{float(row.get('entry_px') or 0):,.0f}` "
            f"exit=`{float(row.get('exit_px') or 0):,.0f}` "
            f"pnl=`{float(row.get('pnl_bp') or 0):+.2f} bp` "
            f"(`{float(row.get('pnl_jpy') or 0):+.0f} JPY`) "
            f"reason=`{row.get('reason')}`"
        )
        kind = "EXIT"
    else:
        desc = (
            f"side=`{side}` vs=`{row.get('vs')}` "
            f"pnl=`{float(row.get('pnl_bp') or 0):+.2f} bp` "
            f"(`{float(row.get('pnl_jpy') or 0):+.0f} JPY`)"
        )
        kind = "NETTED"
    payload = live_trade_embed(
        lane=f"M2_LIVE · {sid}",
        kind=kind,
        description=desc,
        footer_ts=ts,
    )
    post_live_discord(payload, timeout=4.0)


def _pnl_bp(side: str, entry: float, exit_px: float) -> float:
    if entry <= 0 or exit_px <= 0:
        return 0.0
    if side.upper() in ("BUY", "LONG", "B"):
        return (exit_px - entry) / entry * 1e4
    return (entry - exit_px) / entry * 1e4


def _bp_to_jpy(bp: float, entry_px: float, size: float = ORDER_SIZE_BTC) -> float:
    notional = float(size) * float(entry_px)
    return float(bp) * notional / 10_000.0


def venue_snapshot(client: BitFlyerClient) -> Dict[str, Any]:
    collateral = client.get_collateral() or {}
    positions = client.get_positions(product_code=PRODUCT) or []
    orders = client.get_child_orders(product_code=PRODUCT, child_order_state="ACTIVE") or []
    if not isinstance(positions, list):
        positions = []
    if not isinstance(orders, list):
        orders = []
    net, avg = net_from_positions(positions)
    return {
        "collateral_jpy": float(collateral.get("collateral") or 0.0),
        "net_btc": float(net),
        "avg_entry": float(avg),
        "active_orders": len(orders),
        "positions_n": len(positions),
    }


def flatten_all(client: BitFlyerClient, *, armed: bool, bb: float, ba: float) -> None:
    """Cancel all + deep-cross LIMIT flatten (never MARKET)."""
    try:
        client.cancel_all_child_orders(product_code=PRODUCT)
    except Exception as exc:
        print(f"[m2_live] cancel_all_err={type(exc).__name__}", flush=True)
    if not armed:
        return
    snap = venue_snapshot(client)
    net = float(snap["net_btc"])
    if abs(net) < FLAT_EPS:
        return
    side = "SELL" if net > 0 else "BUY"
    # deep cross: sell below bb / buy above ba by ~5 ticks (~5 JPY if 1yen tick)
    px = int(round((bb - 50.0) if side == "SELL" else (ba + 50.0)))
    size = min(abs(net), ORDER_SIZE_BTC)
    try:
        if not armed:
            return
        client.send_order(
            product_code=PRODUCT,
            side=side,
            size=size,
            order_type="LIMIT",
            price=px,
        )
        print(f"[m2_live] flatten {side} size={size} px={px}", flush=True)
    except Exception as exc:
        print(f"[m2_live] flatten_err={type(exc).__name__}:{exc}", flush=True)


def load_state() -> PortfolioState:
    if not STATE_PATH.exists():
        return PortfolioState()
    try:
        return PortfolioState.from_dict(json.loads(STATE_PATH.read_text(encoding="utf-8")))
    except Exception:
        return PortfolioState()


def save_state(state: PortfolioState, extra: Optional[Dict[str, Any]] = None) -> None:
    obj = state.to_dict()
    if extra:
        obj.update(extra)
    _write_json(STATE_PATH, obj)


def detect_signals(
    chunk: Any, feats: Dict[str, Any]
) -> Dict[str, Optional[str]]:
    """Latest feature sign → BUY/SELL/None for each M2 strategy."""
    specs = specs_by_id()
    i = chunk.n - 1
    out: Dict[str, Optional[str]] = {}
    for sid in STRATEGIES:
        spec = specs.get(sid)
        if spec is None:
            out[sid] = None
            continue
        arr = feats.get(spec.feature)
        if arr is None:
            out[sid] = None
            continue
        v = float(arr[i]) if i < len(arr) else 0.0
        if not (v == v):  # NaN
            out[sid] = None
        elif v > 0:
            out[sid] = "BUY"
        elif v < 0:
            out[sid] = "SELL"
        else:
            out[sid] = None
    return out


def post_limit(
    client: BitFlyerClient,
    *,
    armed: bool,
    side: str,
    price: float,
    size: float = ORDER_SIZE_BTC,
    strategy_id: str,
) -> Optional[str]:
    if abs(size) > ORDER_SIZE_BTC + 1e-12:
        return None
    px = int(round(float(price)))
    if px <= 0:
        return None
    if not armed:
        oid = f"SIM-{strategy_id}-{side}-{int(time.time()*1000)}"
        print(f"[m2_live] SIM_POST {side} px={px} size={size} sid={strategy_id} oid={oid}", flush=True)
        return oid
    try:
        res = client.send_order(
            product_code=PRODUCT,
            side=side.upper(),
            size=float(size),
            order_type="LIMIT",
            price=px,
        )
        oid = str((res or {}).get("child_order_acceptance_id") or "")
        print(f"[m2_live] POST {side} px={px} size={size} sid={strategy_id} oid={oid}", flush=True)
        return oid or None
    except Exception as exc:
        print(f"[m2_live] post_err={type(exc).__name__}:{exc}", flush=True)
        raise


def main(argv: Optional[List[str]] = None) -> int:
    global _STOP
    ap = argparse.ArgumentParser(description="M2 portfolio LIVE")
    ap.add_argument("--tape-root", type=Path, default=DEFAULT_TAPE_ROOT)
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--ring-minutes", type=float, default=30.0)
    ap.add_argument("--real", action="store_true")
    ap.add_argument("--confirm-go", default="")
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--preflight-only", action="store_true")
    args = ap.parse_args(argv)

    _load_env()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    # load preflight caps (must match hardcodes)
    if PREFLIGHT_CFG.exists():
        cfg = json.loads(PREFLIGHT_CFG.read_text(encoding="utf-8"))
        assert float(cfg.get("order_size_btc") or 0) == ORDER_SIZE_BTC
        assert float(cfg.get("max_gross_exposure_btc") or 0) <= MAX_GROSS_EXPOSURE_BTC + 1e-12

    client_ro = BitFlyerClient(enable_real_trading=False, max_order_size=ORDER_SIZE_BTC)
    snap0 = venue_snapshot(client_ro)
    print(
        f"[m2_live] PREFLIGHT collateral={snap0['collateral_jpy']:.4f} "
        f"net={snap0['net_btc']:.8f} orders={snap0['active_orders']} "
        f"GO={go_status()}",
        flush=True,
    )
    if args.preflight_only:
        return 0

    refuse = refuse_real_wire(confirm_go=args.confirm_go)
    armed = bool(args.real and refuse is None)
    if refuse:
        print(f"[m2_live] wire_disarmed: {refuse}", flush=True)
    if args.real and not armed:
        print("[m2_live] --real requested but gates failed — staying disarmed", flush=True)

    if snap0["collateral_jpy"] < MIN_COLLATERAL_REFUSE_JPY:
        print(f"[m2_live] REFUSE collateral<{MIN_COLLATERAL_REFUSE_JPY}", flush=True)
        return 2
    if armed and snap0["collateral_jpy"] < MIN_COLLATERAL_START_JPY:
        print(f"[m2_live] REFUSE collateral<{MIN_COLLATERAL_START_JPY} for arm", flush=True)
        return 2

    client = BitFlyerClient(enable_real_trading=armed, max_order_size=ORDER_SIZE_BTC)
    kill = KillSwitch(KILL_PATH)
    if kill.state.stopped:
        print(f"[m2_live] REFUSE kill already stopped: {kill.state.stop_reason}", flush=True)
        return 2

    state = load_state()
    print(
        f"[m2_live] start strategies={list(STRATEGIES)} "
        f"WIRE={'YES' if armed else 'NO'} LIVE={'ON' if armed else 'OFF'} "
        f"size={ORDER_SIZE_BTC} max_gross={MAX_GROSS_EXPOSURE_BTC} "
        f"daily_cap={kill.daily_loss_jpy} api_err_max={kill.max_api_errors} "
        f"AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )

    # persist runtime arm intent in state (not auto-apply)
    save_state(
        state,
        {
            "armed": armed,
            "live": "ON" if armed else "OFF",
            "wire": "YES" if armed else "NO",
            "pid": os.getpid(),
            "ts_jst": datetime.now(JST).isoformat(),
        },
    )

    last_sig: Dict[str, Tuple[Optional[str], float]] = {s: (None, 0.0) for s in STRATEGIES}
    specs = specs_by_id()
    bb = ba = mid = 0.0

    while not _STOP:
        t0 = time.time()
        err = None
        try:
            kr = kill.check()
            if kr:
                print(f"[m2_live] KILL {kr}", flush=True)
                flatten_all(client, armed=armed, bb=bb or mid or 1.0, ba=ba or mid or 1.0)
                write_go_flag(status="STOPPED", wire="NO", live="OFF", extra={"reason": kr})
                armed = False
                client.enable_real_trading = False
                _STOP = True
                break

            if armed and refuse_real_wire(confirm_go=args.confirm_go) is not None:
                print("[m2_live] GO revoked — flatten+disarm", flush=True)
                flatten_all(client, armed=True, bb=bb or 1.0, ba=ba or 1.0)
                armed = False
                client.enable_real_trading = False

            try:
                snap = venue_snapshot(client)
            except Exception as exc:
                print(f"[m2_live] api_err={type(exc).__name__}", flush=True)
                reason = kill.record_api_error()
                if reason:
                    flatten_all(client, armed=armed, bb=bb or 1.0, ba=ba or 1.0)
                    write_go_flag(status="STOPPED", wire="NO", live="OFF", extra={"reason": reason})
                    _STOP = True
                    break
                time.sleep(args.interval)
                continue

            if snap["collateral_jpy"] < MIN_COLLATERAL_REFUSE_JPY and armed:
                kill.trip(f"collateral={snap['collateral_jpy']}")
                flatten_all(client, armed=True, bb=bb or 1.0, ba=ba or 1.0)
                write_go_flag(
                    status="STOPPED",
                    wire="NO",
                    live="OFF",
                    extra={"reason": "collateral"},
                )
                _STOP = True
                break

            # gross exposure hard stop
            if abs(snap["net_btc"]) > MAX_GROSS_EXPOSURE_BTC + 1e-6:
                print(f"[m2_live] gross/net over cap net={snap['net_btc']}", flush=True)
                flatten_all(client, armed=armed, bb=bb or 1.0, ba=ba or 1.0)

            chunk = load_recent_chunk(args.tape_root, ring_minutes=args.ring_minutes)
            if chunk is None or chunk.n < 100:
                err = f"tape_warmup n={0 if chunk is None else chunk.n}"
            else:
                feats = compute_tf_features(chunk)
                i = chunk.n - 1
                mid = float(chunk.mid[i])
                bb = float(chunk.bb[i]) if float(chunk.bb[i]) > 0 else mid
                ba = float(chunk.ba[i]) if float(chunk.ba[i]) > 0 else mid
                now = time.time()
                sigs = detect_signals(chunk, feats)

                # manage open legs: TP/SL/horizon
                for sid, leg in list(state.legs.items()):
                    spec = specs.get(sid)
                    if spec is None:
                        continue
                    unreal = _pnl_bp(leg.side, leg.entry_px, mid)
                    hold = now - float(leg.entry_ts)
                    exit_side = "SELL" if leg.side == "BUY" else "BUY"
                    exit_px = ba if exit_side == "SELL" else bb
                    force = unreal <= float(spec.sl_bp) or hold >= float(spec.horizon_s)
                    take = unreal >= float(spec.tp_bp)
                    if force:
                        # adverse cross
                        exit_px = (bb - 30.0) if exit_side == "SELL" else (ba + 30.0)
                    if force or take:
                        try:
                            oid = post_limit(
                                client,
                                armed=armed,
                                side=exit_side,
                                price=exit_px,
                                size=leg.size_btc,
                                strategy_id=sid,
                            )
                        except Exception:
                            kill.record_api_error()
                            oid = None
                        pnl = _pnl_bp(leg.side, leg.entry_px, float(exit_px))
                        jpy = _bp_to_jpy(pnl, leg.entry_px, leg.size_btc)
                        _append_trade(
                            {
                                "event": "EXIT",
                                "strategy_id": sid,
                                "side": exit_side,
                                "entry_px": leg.entry_px,
                                "exit_px": exit_px,
                                "pnl_bp": pnl,
                                "pnl_jpy": jpy,
                                "oid": oid,
                                "reason": "FORCE" if force else "TP",
                                "armed": armed,
                            }
                        )
                        kill.record_trade(pnl_jpy=jpy, pnl_bp=pnl)
                        del state.legs[sid]

                # entries
                for sid in STRATEGIES:
                    side = sigs.get(sid)
                    if side is None:
                        last_sig[sid] = (None, now)
                        continue
                    prev_side, prev_t = last_sig.get(sid, (None, 0.0))
                    quote_hold = float(specs[sid].quote_hold_s) if sid in specs else 60.0
                    if prev_side != side:
                        last_sig[sid] = (side, now)
                    elif (now - prev_t) > quote_hold:
                        # signal expired; refresh timestamp only when still active
                        last_sig[sid] = (side, now)
                    if sid in state.legs:
                        continue
                    # require signal still within quote_hold from last refresh
                    if last_sig[sid][0] != side or (now - last_sig[sid][1]) > quote_hold:
                        continue
                    decision, reason = decide_entry(state, strategy_id=sid, side=side)
                    if decision == "SKIP":
                        _append_trade(
                            {
                                "event": "SKIP",
                                "strategy_id": sid,
                                "side": side,
                                "reason": reason,
                                "armed": armed,
                            }
                        )
                        continue
                    if decision == "NET":
                        # close opposing leg
                        opp_id = reason.replace("net_vs_", "")
                        opp = state.legs.get(opp_id)
                        if opp is not None:
                            exit_side = "SELL" if opp.side == "BUY" else "BUY"
                            exit_px = ba if exit_side == "SELL" else bb
                            try:
                                oid = post_limit(
                                    client,
                                    armed=armed,
                                    side=exit_side,
                                    price=exit_px,
                                    size=opp.size_btc,
                                    strategy_id=opp_id,
                                )
                            except Exception:
                                kill.record_api_error()
                                oid = None
                            pnl = _pnl_bp(opp.side, opp.entry_px, float(exit_px))
                            jpy = _bp_to_jpy(pnl, opp.entry_px, opp.size_btc)
                            _append_trade(
                                {
                                    "event": "NETTED",
                                    "strategy_id": opp_id,
                                    "vs": sid,
                                    "side": exit_side,
                                    "pnl_bp": pnl,
                                    "pnl_jpy": jpy,
                                    "oid": oid,
                                    "armed": armed,
                                }
                            )
                            kill.record_trade(pnl_jpy=jpy, pnl_bp=pnl)
                            del state.legs[opp_id]
                        continue

                    entry_px = bb if side == "BUY" else ba
                    try:
                        oid = post_limit(
                            client,
                            armed=armed,
                            side=side,
                            price=entry_px,
                            size=ORDER_SIZE_BTC,
                            strategy_id=sid,
                        )
                    except Exception:
                        kill.record_api_error()
                        oid = None
                        continue
                    if oid is None:
                        continue
                    # optimistic fill tracking (venue reconcile next cycles)
                    state.legs[sid] = OpenLeg(
                        strategy_id=sid,
                        side=side,
                        size_btc=ORDER_SIZE_BTC,
                        entry_ts=now,
                        entry_px=float(entry_px),
                    )
                    _append_trade(
                        {
                            "event": "ENTRY",
                            "strategy_id": sid,
                            "side": side,
                            "entry_px": entry_px,
                            "oid": oid,
                            "armed": armed,
                        }
                    )

            save_state(
                state,
                {
                    "armed": armed,
                    "live": "ON" if armed else "OFF",
                    "err": err,
                    "ts_jst": datetime.now(JST).isoformat(),
                    "kill": kill.state.to_dict(),
                },
            )
            _write_json(
                HEARTBEAT_PATH,
                {
                    "ts_jst": datetime.now(JST).isoformat(),
                    "pid": os.getpid(),
                    "armed": armed,
                    "live": "ON" if armed else "OFF",
                    "GO": go_status(),
                    "legs_n": len(state.legs),
                    "skipped_n": state.skipped_n,
                    "netted_n": state.netted_n,
                    "venue": snap,
                    "err": err,
                    "cycle_ms": int((time.time() - t0) * 1000),
                },
            )
        except Exception as exc:  # noqa: BLE001
            print(f"[m2_live] cycle_err={type(exc).__name__}:{exc}", flush=True)
            kill.record_api_error()

        if args.once:
            break
        dt = args.interval - (time.time() - t0)
        if dt > 0:
            time.sleep(dt)

    print("[m2_live] stopped", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
