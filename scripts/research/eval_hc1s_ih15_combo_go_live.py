#!/usr/bin/env python3
"""Offline combo CF: HIGH_CANCEL(1s) entry veto + IH15 exit on Go LIVE telemetry.

Governance: WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY=False. No LIVE start.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path

import numpy as np
import pandas as pd

WIRE, ENFORCE, LIVE, AUTO_APPLY = "NO", 0, "OFF", False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False

JST = timezone(timedelta(hours=9))
TELEM = Path("/home/azureuser/gapcore-platform/logs/wobimm4x2-prot/trades_telemetry.jsonl")
FL_DIR = Path("/home/azureuser/antigravity/data/feature_lake")
OUT = Path("/home/azureuser/antigravity/data/mm_research/wobimm4x2_prot_live/hc1s_ih15_combo_eval.json")
LEDGER = Path("/home/azureuser/antigravity/data/audit/experiment_ledger.jsonl")

HC_MAX = 1.39576
IH_HOLD, IH_DD, IH_MFE, IH_VIRT = 15.0, 2.0, 0.5, -2.0
_LEAK_PREFIX = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_")


def main() -> None:
    rows = [json.loads(l) for l in TELEM.read_text().splitlines() if l.strip()]
    df = pd.DataFrame(rows)
    n = len(df)
    df["entry_ts"] = pd.to_datetime(df["entry_ts_jst"])
    df["pnl"] = df["realized_bp"].astype(float)
    df["hold"] = df["hold_sec"].astype(float)
    df["mfe"] = df["mfe_bp"].astype(float)
    df["mae"] = df["mae_bp"].astype(float)
    df["entry_epoch_ms"] = df["entry_ts"].map(lambda t: int(t.timestamp() * 1000)).astype(np.int64)

    X_cols = ["cancel_velocity_qty_1s"]
    for c in X_cols:
        assert not any(c.startswith(p) for p in _LEAK_PREFIX), c

    hours = pd.date_range(df["entry_ts"].min().floor("h"), df["entry_ts"].max().ceil("h"), freq="h")
    parts = [
        FL_DIR / f"date={h.strftime('%Y-%m-%d')}/hour={h.strftime('%H')}.parquet" for h in hours
    ]
    parts = [p for p in parts if p.exists()]
    fl_frames = []
    for p in parts:
        t = pd.read_parquet(p, columns=["timestamp", "cancel_velocity_qty_1s"])
        t["_ts"] = t["timestamp"].astype(np.int64)
        fl_frames.append(t[["_ts", "cancel_velocity_qty_1s"]])
    fl = pd.concat(fl_frames, ignore_index=True).drop_duplicates("_ts").sort_values("_ts")
    merged = pd.merge_asof(
        df.sort_values("entry_epoch_ms"),
        fl.rename(columns={"_ts": "entry_epoch_ms"}),
        on="entry_epoch_ms",
        direction="backward",
        tolerance=5000,
    )
    joined = int(merged["cancel_velocity_qty_1s"].notna().sum())

    def hc_trig(r):
        v = r["cancel_velocity_qty_1s"]
        return pd.notna(v) and float(v) > HC_MAX

    def ih_trig(r):
        if float(r["hold"]) < IH_HOLD:
            return False
        dd = -float(r["mae"]) if pd.notna(r["mae"]) else 0.0
        mfe = float(r["mfe"]) if pd.notna(r["mfe"]) else 0.0
        pnl = float(r["pnl"])
        mfe_rec = max(0.0, mfe + min(0.0, pnl))
        return dd >= IH_DD and mfe_rec <= IH_MFE

    def metrics_entry(mask):
        pnls = merged.loc[mask, "pnl"].astype(float)
        saved = float((-pnls[pnls < 0]).sum())
        wins = pnls[pnls > 0]
        return {
            "trig": int(mask.sum()),
            "saved_bp": round(saved, 4),
            "badskip_n": int(len(wins)),
            "badskip_bp": round(float(wins.sum()), 4),
            "net_delta_bp": round(float((-pnls).sum()), 4),
        }

    def metrics_ih(mask):
        pnls = merged.loc[mask, "pnl"].astype(float)
        benefits = IH_VIRT - pnls
        saved = float(benefits[benefits > 0].sum())
        bad_n = int((pnls > IH_VIRT).sum())
        bad_bp = float((pnls[pnls > IH_VIRT] - IH_VIRT).sum())
        return {
            "trig": int(mask.sum()),
            "saved_bp": round(saved, 4),
            "badskip_n": bad_n,
            "badskip_bp": round(bad_bp, 4),
            "net_delta_bp": round(float(benefits.sum()), 4),
        }

    hc_mask = merged.apply(hc_trig, axis=1)
    ih_mask = merged.apply(ih_trig, axis=1)
    m_hc = metrics_entry(hc_mask)
    m_ih = metrics_ih(ih_mask)
    m_ih_surv = metrics_ih(ih_mask & ~hc_mask)

    baseline = float(merged["pnl"].sum())
    final = []
    n_hc = n_ih = 0
    for _, r in merged.iterrows():
        if hc_trig(r):
            final.append(0.0)
            n_hc += 1
        elif ih_trig(r):
            final.append(IH_VIRT)
            n_ih += 1
        else:
            final.append(float(r["pnl"]))
    final_net = float(np.sum(final))
    combo_net_delta = final_net - baseline
    if joined < 30:
        verdict = "NEED_MORE_DATA"
    elif combo_net_delta > 0:
        verdict = "PASS"
    else:
        verdict = "FAIL"

    payload = {
        "ts_jst": datetime.now(JST).isoformat(),
        "n_trades": n,
        "fl_joined": joined,
        "baseline_net_bp": round(baseline, 4),
        "solo": {"HIGH_CANCEL_1S": m_hc, "IH15": m_ih},
        "combo": {
            "hc_trig": n_hc,
            "ih_trig_on_survivors": n_ih,
            "trig_total": n_hc + n_ih,
            "saved_bp": round(m_hc["saved_bp"] + m_ih_surv["saved_bp"], 4),
            "badskip_n": m_hc["badskip_n"] + m_ih_surv["badskip_n"],
            "badskip_bp": round(m_hc["badskip_bp"] + m_ih_surv["badskip_bp"], 4),
            "net_delta_bp": round(combo_net_delta, 4),
            "remaining_trades": n - n_hc,
            "final_net_bp": round(final_net, 4),
            "ih_surv": m_ih_surv,
        },
        "vs_solo": {
            "hc_net": m_hc["net_delta_bp"],
            "ih_net": m_ih["net_delta_bp"],
            "combo_better_than_hc": round(combo_net_delta, 4) > m_hc["net_delta_bp"],
            "combo_better_than_ih": round(combo_net_delta, 4) > m_ih["net_delta_bp"],
            "residual_final_net_bp": round(final_net, 4),
        },
        "verdict": verdict,
        "governance": {"WIRE": "NO", "LIVE": "OFF", "AUTO_APPLY_LIVE": False},
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    sha = hashlib.sha256(raw.encode()).hexdigest()[:8]
    payload["stdout_sha256_8"] = sha
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n")
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    with LEDGER.open("a") as f:
        f.write(
            json.dumps(
                {
                    "ts_jst": payload["ts_jst"],
                    "hypothesis_id": "HC1S_IH15_COMBO_GO_LIVE_176",
                    "features": [
                        "cancel_velocity_qty_1s",
                        "hold_sec",
                        "drawdown_from_mae",
                        "mfe_rec_proxy",
                    ],
                    "oos_n": n,
                    "fl_joined": joined,
                    "p_value": None,
                    "net_delta_bp": payload["combo"]["net_delta_bp"],
                    "stdout_sha256": sha,
                    "verdict": verdict,
                },
                ensure_ascii=False,
            )
            + "\n"
        )
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    print("SHA8", sha)
    print("SAVED", OUT)


if __name__ == "__main__":
    main()
