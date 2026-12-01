#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TF LIVE runner (maker_exit_pfill_repeg_wide).

Separate process from agy-tf-dryrun. Default WIRE=NO — refuses real orders until
GO_TF_LIVE.flag status=ACTIVE + wire=YES + ENABLE_REAL_TRADING + confirm tokens.

On SIGTERM/SIGINT: cancel_all_child_orders then exit.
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
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.bitflyer_client import BitFlyerClient  # noqa: E402
from scripts.live.tf_pfill_live import PRODUCT, SIZE_BTC  # noqa: E402
from scripts.live.tf_pfill_live.gates import (  # noqa: E402
    CONFIRM_TOKEN,
    GO_FLAG,
    enabled_strategies,
    go_status,
    refuse_real_wire,
    wire_mode_label,
)
from scripts.live.tf_pfill_live import discord_notify as _discord  # noqa: E402
from scripts.live.tf_pfill_live.live_engine import TfLiveEngine  # noqa: E402
from scripts.live.tf_pfill_live.oms import TfLiveOms  # noqa: E402
from scripts.live.tf_pfill_live.ops_guards import (  # noqa: E402
    current_code_tag,
    eval_ops_pause,
)
from scripts.research.tf_dryrun.engine import (  # noqa: E402
    DEFAULT_TAPE_ROOT,
    compute_tf_features,
    load_recent_chunk,
    peak_rss_mb,
)

JST = timezone(timedelta(hours=9))
OUT_DIR = ROOT / "data" / "mm_research" / "tf_live"
DEFAULT_HEARTBEAT = OUT_DIR / "heartbeat.json"
DEFAULT_LEDGER = OUT_DIR / "tf_live_events.jsonl"

_STOP = False
_OMS: Optional[TfLiveOms] = None


def _on_signal(signum: int, _frame: object) -> None:
    global _STOP
    _STOP = True
    print(f"[tf_live] signal={signum} cancel_all then shutdown", flush=True)
    if _OMS is not None:
        try:
            res = _OMS.cancel_all()
            print(f"[tf_live] cancel_all={res}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[tf_live] cancel_all_error {exc}", flush=True)


def _write_json(path: Path, obj: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _append_events(path: Path, events: List[Dict[str, Any]]) -> None:
    if not events:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fp:
        for ev in events:
            row = dict(ev)
            row["ts_jst"] = datetime.now(JST).isoformat()
            fp.write(json.dumps(row, ensure_ascii=False) + "\n")


def main(argv: List[str] | None = None) -> int:
    global _OMS
    ap = argparse.ArgumentParser(description="TF LIVE (exit P_fill re-peg) — gated")
    ap.add_argument("--tape-root", type=Path, default=DEFAULT_TAPE_ROOT)
    ap.add_argument("--heartbeat", type=Path, default=DEFAULT_HEARTBEAT)
    ap.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--ring-minutes", type=float, default=30.0)
    ap.add_argument("--once", action="store_true")
    ap.add_argument(
        "--confirm-go",
        default="",
        help=f"Must equal {CONFIRM_TOKEN} together with GO flag ACTIVE to arm wire",
    )
    ap.add_argument(
        "--dry-run-loop",
        action="store_true",
        help="Force wire_armed=False even if gates would pass (safe soak)",
    )
    args = ap.parse_args(argv)

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    refuse = refuse_real_wire(confirm_go=args.confirm_go)
    armed = refuse is None and not args.dry_run_loop
    if refuse:
        print(f"[tf_live] wire_disarmed: {refuse}", flush=True)
    if args.dry_run_loop:
        print("[tf_live] --dry-run-loop: wire forced OFF", flush=True)

    # BitFlyerClient: enable_real_trading only when fully armed
    client = BitFlyerClient(
        enable_real_trading=armed,
        max_order_size=SIZE_BTC,
    )
    oms = TfLiveOms(client, product=PRODUCT, size_btc=SIZE_BTC, wire_armed=armed)
    _OMS = oms

    sids = enabled_strategies()
    engine = TfLiveEngine(oms=oms, strategy_ids=sids)
    wire = wire_mode_label(armed=armed)
    print(
        f"[tf_live] start strategies={sids} GO={go_status()} "
        f"WIRE={wire} LIVE={'ON' if armed else 'OFF'} size={SIZE_BTC} "
        f"product={PRODUCT} tape={args.tape_root}",
        flush=True,
    )
    if armed:
        # hard start flat check
        snap = oms.reconcile()
        if snap.n_active != 0 or not snap.is_flat:
            print(
                f"[tf_live] REFUSE_START active={snap.n_active} net={snap.net_btc} "
                f"— flatten venue before LIVE",
                flush=True,
            )
            return 2

    # Boot notify (non-blocking); blocking once for startup verification status log
    try:
        col0 = _discord.fetch_collateral_jpy(client)
        boot_msg = _discord.format_boot_message(
            strategies=sids,
            wire=wire,
            live="ON" if armed else "OFF",
            size_btc=SIZE_BTC,
            collateral_jpy=col0,
        )
        boot_status = _discord.post_discord(boot_msg, blocking=True)
        print(f"[tf_live] discord_boot_http={boot_status}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[tf_live] discord_boot_error {exc}", flush=True)

    cycles = 0
    last_hourly_key: Optional[str] = None
    while not _STOP:
        t0 = time.time()
        err = None
        n_ev = 0
        try:
            chunk = load_recent_chunk(args.tape_root, ring_minutes=args.ring_minutes)
            if chunk is None or chunk.n < 100:
                err = f"tape_warmup n={0 if chunk is None else chunk.n}"
            else:
                # Re-check GO each cycle — drop to disarm if STOPPED mid-run
                if armed and refuse_real_wire(confirm_go=args.confirm_go) is not None:
                    print("[tf_live] GO revoked mid-run — cancel_all and disarm", flush=True)
                    oms.cancel_all()
                    oms.wire_armed = False
                    armed = False
                    wire = "NO"
                feats = compute_tf_features(chunk)
                tip_ms = int(chunk.wall_ms[-1]) if chunk.n else 0
                ops_state, ops_meta = eval_ops_pause(
                    tip_wall_ms=tip_ms,
                    prev_state=engine.ops_state,
                )
                if ops_state != engine.ops_state:
                    prev_ops = engine.ops_state
                    ops_events = engine.set_ops_pause(ops_state)
                    _append_events(args.ledger, ops_events)
                    try:
                        _discord.notify_ops_state(
                            prev=prev_ops,
                            state=ops_state,
                            meta=ops_meta,
                        )
                    except Exception as exc:  # noqa: BLE001
                        print(f"[tf_live] discord_ops_error {exc}", flush=True)
                else:
                    engine.entries_paused = ops_state != "OK"
                    engine.ops_state = ops_state
                events = engine.step_latest(chunk, feats)
                n_ev = len(events)
                _append_events(args.ledger, events)
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}"
            print(f"[tf_live] cycle_error {err}", flush=True)

        # Hourly summary near :00 JST (non-blocking; never affects trade path)
        try:
            now_dt = datetime.now(JST)
            hour_key = now_dt.strftime("%Y%m%d%H")
            if (
                cycles >= 2
                and now_dt.minute < 2
                and hour_key != last_hourly_key
            ):
                last_hourly_key = hour_key
                since = _discord.hour_floor_ts(now_dt.timestamp()) - 3600.0
                lifetime = _discord.summarize_trades(
                    engine.closed_trades, strategy_ids=sids
                )
                window = _discord.summarize_trades(
                    engine.closed_trades, strategy_ids=sids, since_ts=since
                )
                pos_blob = None
                if engine.pos is not None:
                    pos_blob = {
                        "strategy_id": engine.pos.strategy_id,
                        "side": engine.pos.side,
                        "entry_px": engine.pos.entry_px,
                    }
                _discord.notify_hourly(
                    lifetime=lifetime,
                    window=window,
                    window_label=f"{datetime.fromtimestamp(since, JST).strftime('%H:%M')}"
                    f"–{datetime.fromtimestamp(since + 3600, JST).strftime('%H:%M')} JST",
                    pos=pos_blob,
                    collateral_jpy=_discord.fetch_collateral_jpy(client),
                    err=err,
                    n_exit_repeg_total=engine.n_exit_repeg_total,
                )
        except Exception as exc:  # noqa: BLE001
            print(f"[tf_live] discord_hourly_error {exc}", flush=True)

        cycles += 1
        hb = {
            "ts_jst": datetime.now(JST).isoformat(),
            "cycles": cycles,
            "error": err,
            "WIRE": wire,
            "LIVE": "ON" if oms.wire_armed else "OFF",
            "GO_status": go_status(),
            "ops_state": engine.ops_state,
            "code_tag": current_code_tag(),
            "peak_rss_mb": peak_rss_mb(),
            "n_events": n_ev,
            "n_rows": engine.n_rows,
            "tip_wall_ms": engine.tip_wall_ms,
            "last_wall_ms": engine.last_wall_ms,
            "engine": engine.heartbeat_blob(),
        }
        _write_json(args.heartbeat, hb)
        if cycles == 1 or cycles % 30 == 0 or n_ev or err:
            print(
                f"[tf_live] cycle={cycles} events={n_ev} WIRE={wire} "
                f"rss={hb['peak_rss_mb']:.1f}MB err={err}",
                flush=True,
            )
        if args.once:
            break
        time.sleep(max(0.05, float(args.interval) - (time.time() - t0)))

    if _OMS is not None:
        try:
            _OMS.cancel_all()
        except Exception:
            pass
    print("[tf_live] exit clean", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
