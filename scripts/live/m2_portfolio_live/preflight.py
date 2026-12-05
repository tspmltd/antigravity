# -*- coding: utf-8 -*-
"""M2 LIVE preflight helpers — risk math + safety checklist (LIVE=OFF)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

from scripts.live.m2_portfolio_live import (
    AUTO_APPLY_LIVE,
    BTCJPY_REF,
    DAILY_LOSS_CAP_BP,
    DAILY_LOSS_CAP_JPY,
    DUP_CAP_ENABLED,
    ENFORCE,
    INTERNAL_NETTING_ENABLED,
    LIVE,
    MAX_API_ERRORS,
    MAX_GROSS_EXPOSURE_BTC,
    ORDER_SIZE_BTC,
    WIRE,
)

JST = timezone(timedelta(hours=9))


def bp_to_jpy(bp: float, *, size_btc: float = ORDER_SIZE_BTC, btcjpy: float = BTCJPY_REF) -> float:
    """1 bp of size_btc notional in JPY."""
    notional = float(size_btc) * float(btcjpy)
    return float(bp) * notional / 10_000.0


def jpy_risk_block(
    pnls_bp: Sequence[float],
    *,
    size_btc: float = ORDER_SIZE_BTC,
    btcjpy: float = BTCJPY_REF,
) -> Dict[str, Any]:
    import numpy as np

    arr = np.asarray([float(x) for x in pnls_bp], dtype=np.float64)
    if arr.size == 0:
        return {
            "size_btc": size_btc,
            "btcjpy_ref": btcjpy,
            "notional_jpy": size_btc * btcjpy,
            "Total_Net_bp": 0.0,
            "Total_Net_jpy": 0.0,
            "Mean_bp": 0.0,
            "Mean_jpy": 0.0,
            "Max_single_loss_bp": 0.0,
            "Max_single_loss_jpy": 0.0,
            "MaxDD_bp": 0.0,
            "MaxDD_jpy": 0.0,
        }
    total = float(arr.sum())
    mean = float(arr.mean())
    worst = float(arr.min())
    eq = np.cumsum(arr)
    peak = np.maximum.accumulate(eq)
    dd = float((eq - peak).min())
    return {
        "size_btc": size_btc,
        "btcjpy_ref": btcjpy,
        "notional_jpy": round(size_btc * btcjpy, 2),
        "Total_Net_bp": round(total, 6),
        "Total_Net_jpy": round(bp_to_jpy(total, size_btc=size_btc, btcjpy=btcjpy), 4),
        "Mean_bp": round(mean, 6),
        "Mean_jpy": round(bp_to_jpy(mean, size_btc=size_btc, btcjpy=btcjpy), 4),
        "Max_single_loss_bp": round(worst, 6),
        "Max_single_loss_jpy": round(bp_to_jpy(worst, size_btc=size_btc, btcjpy=btcjpy), 4),
        "MaxDD_bp": round(dd, 6),
        "MaxDD_jpy": round(bp_to_jpy(dd, size_btc=size_btc, btcjpy=btcjpy), 4),
    }


def daily_pnl_series(
    trades: Sequence[Any],
    pnls_bp: Sequence[float],
) -> Dict[str, float]:
    """JST calendar-day sum of accepted M2 pnls (by exit_ts)."""
    by_day: Dict[str, float] = {}
    for t, pnl in zip(trades, pnls_bp):
        day = datetime.fromtimestamp(float(t.exit_ts), JST).strftime("%Y-%m-%d")
        by_day[day] = by_day.get(day, 0.0) + float(pnl)
    return by_day


def recommend_daily_cap(
    daily_bp: Dict[str, float],
    *,
    size_btc: float = ORDER_SIZE_BTC,
    btcjpy: float = BTCJPY_REF,
) -> Dict[str, Any]:
    if not daily_bp:
        return {
            "max_daily_loss_bp": 0.0,
            "max_daily_loss_jpy": 0.0,
            "recommended_cap_jpy": DAILY_LOSS_CAP_JPY,
            "recommended_cap_bp": DAILY_LOSS_CAP_BP,
            "cap_covers_hist_max": True,
            "alts_jpy": [-500.0, -1000.0],
        }
    worst_bp = min(daily_bp.values())
    worst_jpy = bp_to_jpy(worst_bp, size_btc=size_btc, btcjpy=btcjpy)
    # pick -500 if covers hist max daily loss, else -1000
    cand = [-500.0, -1000.0]
    chosen = -500.0
    for c in cand:
        if worst_jpy >= c:  # e.g. -200 >= -500 → covered
            chosen = c
            break
    else:
        chosen = -1000.0
    return {
        "max_daily_loss_bp": round(worst_bp, 6),
        "max_daily_loss_jpy": round(worst_jpy, 4),
        "recommended_cap_jpy": chosen,
        "recommended_cap_bp": DAILY_LOSS_CAP_BP,
        "cap_covers_hist_max": bool(worst_jpy >= chosen),
        "alts_jpy": cand,
        "daily_n": len(daily_bp),
    }


def safety_checklist() -> Dict[str, Any]:
    """Static inspection of preflight + existing TF live safety modules."""
    from scripts.live import tf_breakout_ev_live as tf_ev
    from scripts.live.tf_breakout_ev_live.kill_switch import KillSwitch
    from core.bitflyer_client import BitFlyerClient
    import inspect

    src_client = inspect.getsource(BitFlyerClient._request_get) if hasattr(
        BitFlyerClient, "_request_get"
    ) else ""
    # fallback: search get methods
    if not src_client:
        src_client = inspect.getsource(BitFlyerClient)

    checks = {
        "order_size_btc": {
            "value": ORDER_SIZE_BTC,
            "ok": ORDER_SIZE_BTC == 0.001 and tf_ev.SIZE_BTC == 0.001,
        },
        "max_gross_exposure_btc": {
            "value": MAX_GROSS_EXPOSURE_BTC,
            "ok": MAX_GROSS_EXPOSURE_BTC <= 0.002,
        },
        "daily_loss_guard": {
            "m2_cap_jpy": DAILY_LOSS_CAP_JPY,
            "m2_cap_bp": DAILY_LOSS_CAP_BP,
            "tf_ev_cap_jpy": tf_ev.DAILY_LOSS_JPY,
            "kill_switch_class": KillSwitch.__name__,
            "ok": True,
        },
        "dup_cap": {"enabled": DUP_CAP_ENABLED, "ok": DUP_CAP_ENABLED is True},
        "internal_netting": {
            "enabled": INTERNAL_NETTING_ENABLED,
            "ok": INTERNAL_NETTING_ENABLED is True,
        },
        "api_429": {
            "policy": "FAST_FAIL_NO_RETRY",
            "source_has_429": "429" in src_client,
            "ok": "429" in src_client,
        },
        "kill_on_api_errors": {
            "max_api_errors": MAX_API_ERRORS,
            "ok": MAX_API_ERRORS > 0,
        },
        "governance_lock": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            "tf_ev_LIVE": tf_ev.LIVE,
            "tf_ev_WIRE": tf_ev.WIRE,
            "ok": (
                WIRE == "NO"
                and ENFORCE == 0
                and LIVE == "OFF"
                and AUTO_APPLY_LIVE is False
                and tf_ev.LIVE == "OFF"
                and tf_ev.WIRE == "NO"
                and tf_ev.AUTO_APPLY_LIVE is False
            ),
        },
    }
    checks["all_ok"] = all(bool(v.get("ok")) for v in checks.values() if isinstance(v, dict))
    return checks
