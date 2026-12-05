#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/research/strategy_postmortem_pruner.py — Auto-prune + post-mortem.

Prune Criteria (DRYRUN/SHADOW only):
  - Trades >= 100 AND (Net_bp < -20 OR (WinRate < 42% AND Net_bp < 0))
Protected:
  - Trades < 100
  - Top-6 by Net_bp among scored strategies
  - Lane A frozen baselines (MS1x2_PROT / WOBIMM4x2_PROT)

Append-only artifacts:
  docs/fix/FIX_PRUNE_<ts>_<ID>.md
  docs/csr/CSR_PRUNE_POSTMORTEM.jsonl
  data/audit/experiment_ledger.jsonl
  data/strategies/pruned_registry.json
  data/audit/failed_structure_signatures.jsonl

Governance: LIVE=OFF / WIRE=NO / ENFORCE=0 / AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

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
UNIFIED_LEDGER = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
FEATURE_LAKE = ROOT / "data" / "feature_lake"
EXPERIMENT_LEDGER = ROOT / "data" / "audit" / "experiment_ledger.jsonl"
PRUNED_REGISTRY = ROOT / "data" / "strategies" / "pruned_registry.json"
FAILED_SIG_LEDGER = ROOT / "data" / "audit" / "failed_structure_signatures.jsonl"
LIFECYCLE_LEDGER = ROOT / "data" / "audit" / "strategy_lifecycle.jsonl"
CHALLENGERS_DIR = ROOT / "data" / "strategies" / "challengers"
ARENA_REGISTRY = CHALLENGERS_DIR / "arena_registry.json"
FIX_DIR = ROOT / "docs" / "fix"
CSR_DIR = ROOT / "docs" / "csr"
CSR_JSONL = CSR_DIR / "CSR_PRUNE_POSTMORTEM.jsonl"

PRUNE_TRADES_MIN = 100
PRUNE_NET_BP = -20.0
PRUNE_WR_PCT = 42.0
TOP_PROTECT_N = 6
LANE_A_FROZEN = ("MS1x2_PROT", "WOBIMM4x2_PROT")
TOXICITY_FEATURES = (
    "cancel_velocity_qty_1s",
    "spread_bp",
    "micro_dev",
    "l1_ratio",
)


def _now() -> datetime:
    return datetime.now(JST)


def _assert_gov() -> None:
    assert (
        WIRE == "NO"
        and ENFORCE == 0
        and LIVE == "OFF"
        and AUTO_APPLY is False
        and AUTO_APPLY_LIVE is False
    ), "GOVERNANCE_VIOLATION"


def append_jsonl(path: Path, record: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def load_pruned_ids(path: Path = PRUNED_REGISTRY) -> Set[str]:
    if not path.exists():
        return set()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return set()
    out: Set[str] = set()
    for row in data.get("pruned") or []:
        if str(row.get("status") or "") == "PRUNED":
            sid = str(row.get("strategy_id") or "")
            if sid:
                out.add(sid)
    return out


def save_pruned_registry(
    entries: List[Dict[str, Any]],
    path: Path = PRUNED_REGISTRY,
) -> Dict[str, Any]:
    """Append-only merge into pruned_registry.json (never delete prior rows)."""
    _assert_gov()
    existing: Dict[str, Any] = {
        "schema_version": "1.0",
        "governance_lock": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "pruned": [],
    }
    if path.exists():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            pass
    pruned = list(existing.get("pruned") or [])
    known = {str(r.get("strategy_id")) for r in pruned}
    for e in entries:
        sid = str(e.get("strategy_id") or "")
        if not sid or sid in known:
            # Allow re-append of new postmortem for same id as new record
            if sid and e.get("allow_reappend"):
                pruned.append({k: v for k, v in e.items() if k != "allow_reappend"})
                known.add(sid)
            continue
        pruned.append(e)
        known.add(sid)
    existing["pruned"] = pruned
    existing["governance_lock"] = {
        "WIRE": WIRE,
        "ENFORCE": ENFORCE,
        "LIVE": LIVE,
        "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
    }
    existing["updated_jst"] = _now().isoformat()
    assert existing["governance_lock"]["LIVE"] == "OFF"
    assert existing["governance_lock"]["AUTO_APPLY_LIVE"] is False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")
    return existing


def load_strategy_trades(
    ledger_path: Path = UNIFIED_LEDGER,
    strategies: Optional[Sequence[str]] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    want = set(strategies) if strategies else None
    out: Dict[str, List[Dict[str, Any]]] = {}
    if not ledger_path.exists():
        return out
    with ledger_path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
            except Exception:
                continue
            sid = str(r.get("strategy") or "")
            if not sid:
                continue
            if want is not None and sid not in want:
                continue
            out.setdefault(sid, []).append(r)
    return out


def compute_strategy_scorecard(trades: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    rets: List[float] = []
    holds: List[float] = []
    for t in trades:
        try:
            rets.append(float(t.get("ret_bp") or 0.0))
        except (TypeError, ValueError):
            continue
        try:
            holds.append(float(t.get("hold_s") or t.get("hold_sec") or 0.0))
        except (TypeError, ValueError):
            pass
    n = len(rets)
    wins = [x for x in rets if x > 0]
    losses = [x for x in rets if x < 0]
    net = float(sum(rets)) if rets else 0.0
    wr = (100.0 * len(wins) / n) if n else 0.0
    avg_win = float(statistics.mean(wins)) if wins else 0.0
    avg_loss = float(statistics.mean(losses)) if losses else 0.0
    payoff = (avg_win / abs(avg_loss)) if avg_loss < 0 else (99.0 if avg_win > 0 else 0.0)
    # breakeven WR = 1 / (1 + payoff)
    be_wr = (100.0 / (1.0 + payoff)) if payoff > 0 else 100.0
    gross_win = float(sum(wins)) if wins else 0.0
    gross_loss = float(abs(sum(losses))) if losses else 0.0
    pf = (gross_win / gross_loss) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
    if math.isinf(pf):
        pf = 99.0
    return {
        "trades": n,
        "net_bp": round(net, 4),
        "win_rate_pct": round(wr, 4),
        "avg_win_bp": round(avg_win, 4),
        "avg_loss_bp": round(avg_loss, 4),
        "payoff_ratio": round(payoff, 4),
        "breakeven_wr_pct": round(be_wr, 4),
        "wr_gap_pp": round(wr - be_wr, 4),
        "pf": round(pf, 4),
        "avg_hold_s": round(float(statistics.mean(holds)) if holds else 0.0, 4),
        "n_wins": len(wins),
        "n_losses": len(losses),
    }


def meets_prune_criteria(score: Dict[str, Any]) -> bool:
    trades = int(score.get("trades") or 0)
    net = float(score.get("net_bp") or 0.0)
    wr = float(score.get("win_rate_pct") or 0.0)
    if trades < PRUNE_TRADES_MIN:
        return False
    if net < PRUNE_NET_BP:
        return True
    if wr < PRUNE_WR_PCT and net < 0.0:
        return True
    return False


def protected_ids(
    scorecards: Dict[str, Dict[str, Any]],
    *,
    top_n: int = TOP_PROTECT_N,
    lane_a: Sequence[str] = LANE_A_FROZEN,
) -> Set[str]:
    prot: Set[str] = set(lane_a)
    # Always protect low-sample strategies
    for sid, sc in scorecards.items():
        if int(sc.get("trades") or 0) < PRUNE_TRADES_MIN:
            prot.add(sid)
    # Top-N by net_bp (then trades)
    ranked = sorted(
        scorecards.items(),
        key=lambda kv: (float(kv[1].get("net_bp") or 0.0), int(kv[1].get("trades") or 0)),
        reverse=True,
    )
    for sid, _ in ranked[: max(0, int(top_n))]:
        prot.add(sid)
    return prot


def _mean_safe(vals: List[float]) -> Optional[float]:
    if not vals:
        return None
    return float(statistics.mean(vals))


def _attach_feature_snapshot(
    trades: Sequence[Dict[str, Any]],
    feature_lake_dir: Path = FEATURE_LAKE,
) -> Tuple[List[Dict[str, Any]], str]:
    """Best-effort nearest-hour Feature Lake join on entry_time.

    Returns (enriched_trades, status) where status is OK|INSUFFICIENT_DATA.
    Never uses fwd_/label_ columns.
    """
    if not trades or not feature_lake_dir.exists():
        return list(trades), "INSUFFICIENT_DATA"
    try:
        import duckdb  # noqa: WPS433
    except ImportError:
        return list(trades), "INSUFFICIENT_DATA"

    # Collect distinct date/hour folders needed
    hours: Set[Tuple[str, str]] = set()
    parsed: List[Tuple[Dict[str, Any], Optional[datetime]]] = []
    for t in trades:
        ts_raw = t.get("entry_time") or t.get("time")
        dt: Optional[datetime] = None
        if ts_raw:
            try:
                dt = datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=JST)
                dt = dt.astimezone(JST)
                hours.add((dt.strftime("%Y-%m-%d"), dt.strftime("%H")))
            except Exception:
                dt = None
        parsed.append((t, dt))
    paths = []
    for d, h in sorted(hours):
        p = feature_lake_dir / f"date={d}" / f"hour={h}.parquet"
        if p.exists():
            paths.append(str(p))
    if not paths:
        return list(trades), "INSUFFICIENT_DATA"

    try:
        con = duckdb.connect()
        con.execute("SET threads TO 1")
        con.execute("SET memory_limit = '1GB'")
        # Only non-leak columns
        cols = ["timestamp"] + [c for c in TOXICITY_FEATURES]
        col_sql = ", ".join(cols)
        glob = "[" + ", ".join("'" + p.replace("'", "''") + "'" for p in paths) + "]"
        df = con.execute(
            f"SELECT {col_sql} FROM read_parquet({glob}) ORDER BY timestamp"
        ).fetchdf()
    except Exception:
        return list(trades), "INSUFFICIENT_DATA"
    if df is None or len(df) == 0:
        return list(trades), "INSUFFICIENT_DATA"

    # Convert timestamps
    try:
        import pandas as pd  # noqa: WPS433

        ts_series = pd.to_datetime(df["timestamp"], utc=True).dt.tz_convert("Asia/Tokyo")
        df = df.copy()
        df["_ts"] = ts_series
    except Exception:
        return list(trades), "INSUFFICIENT_DATA"

    enriched: List[Dict[str, Any]] = []
    for t, dt in parsed:
        row = dict(t)
        if dt is None:
            enriched.append(row)
            continue
        # nearest within 2s
        try:
            deltas = (df["_ts"] - dt).abs()
            idx = int(deltas.idxmin())
            if float(deltas.loc[idx].total_seconds()) <= 2.0:
                for feat in TOXICITY_FEATURES:
                    if feat in df.columns:
                        val = df.loc[idx, feat]
                        try:
                            row[feat] = float(val)
                        except (TypeError, ValueError):
                            pass
        except Exception:
            pass
        enriched.append(row)
    # Mark if any feature attached
    attached = any(any(f in r for f in TOXICITY_FEATURES) for r in enriched)
    return enriched, ("OK" if attached else "INSUFFICIENT_DATA")


def diagnose_payoff(score: Dict[str, Any]) -> Dict[str, Any]:
    payoff = float(score.get("payoff_ratio") or 0.0)
    avg_win = float(score.get("avg_win_bp") or 0.0)
    avg_loss = float(score.get("avg_loss_bp") or 0.0)
    wr_gap = float(score.get("wr_gap_pp") or 0.0)
    tags: List[str] = []
    if payoff < 1.0 and avg_loss < 0:
        tags.append("PAYOFF_COLLAPSE_KOTSUKOTSU_DOKAN")
    if abs(avg_loss) > max(avg_win * 1.5, 1e-9) and avg_loss < 0:
        tags.append("AVG_LOSS_DOMINATES")
    if wr_gap < -5.0:
        tags.append("BELOW_BREAKEVEN_WR")
    if avg_win > 0 and abs(avg_loss) > 0 and abs(avg_loss) < avg_win * 0.5 and float(score.get("win_rate_pct") or 0) < 45:
        tags.append("SPREAD_FRICTION_UNDERWATER")
    return {
        "avg_win_bp": avg_win,
        "avg_loss_bp": avg_loss,
        "payoff_ratio": payoff,
        "breakeven_wr_pct": score.get("breakeven_wr_pct"),
        "wr_gap_pp": wr_gap,
        "tags": tags,
    }


def diagnose_toxicity(
    trades: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    wins = [t for t in trades if float(t.get("ret_bp") or 0.0) > 0]
    losses = [t for t in trades if float(t.get("ret_bp") or 0.0) < 0]
    feat_status = "OK"
    comps: Dict[str, Any] = {}
    tags: List[str] = []
    for feat in TOXICITY_FEATURES:
        w_vals = [float(t[feat]) for t in wins if feat in t and t[feat] is not None]
        l_vals = [float(t[feat]) for t in losses if feat in t and t[feat] is not None]
        if not w_vals and not l_vals:
            continue
        w_m = _mean_safe(w_vals)
        l_m = _mean_safe(l_vals)
        comps[feat] = {
            "win_mean": None if w_m is None else round(w_m, 6),
            "loss_mean": None if l_m is None else round(l_m, 6),
            "delta_loss_minus_win": (
                None
                if w_m is None or l_m is None
                else round(l_m - w_m, 6)
            ),
        }
        if w_m is not None and l_m is not None:
            if feat == "cancel_velocity_qty_1s" and l_m > w_m * 1.25:
                tags.append("LOSS_CANCEL_VELOCITY_SPIKE")
            if feat == "spread_bp" and l_m > w_m * 1.15:
                tags.append("LOSS_SPREAD_WIDE")
            if feat == "micro_dev" and abs(l_m) > abs(w_m) * 1.2:
                tags.append("LOSS_MICRO_DEV_SKEW")
    # hold time from ledger always available
    w_hold = [float(t.get("hold_s") or 0.0) for t in wins]
    l_hold = [float(t.get("hold_s") or 0.0) for t in losses]
    wh = _mean_safe(w_hold)
    lh = _mean_safe(l_hold)
    comps["hold_sec"] = {
        "win_mean": None if wh is None else round(wh, 4),
        "loss_mean": None if lh is None else round(lh, 4),
        "delta_loss_minus_win": None if wh is None or lh is None else round(lh - wh, 4),
    }
    if wh is not None and lh is not None and lh > wh * 1.3:
        tags.append("LOSS_HOLD_OVEREXTEND")
    if not any(f in next(iter(trades), {}) for f in TOXICITY_FEATURES) if trades else True:
        # check if any trade has features
        if not any(any(f in t for f in TOXICITY_FEATURES) for t in trades):
            feat_status = "INSUFFICIENT_DATA"
            if "ofi" not in comps:
                comps["ofi"] = {"status": "INSUFFICIENT_DATA"}
    else:
        comps["ofi"] = {"status": "INSUFFICIENT_DATA", "note": "ofi_column_absent_use_micro_dev"}
    return {"feature_join": feat_status, "comparisons": comps, "tags": tags}


def diagnose_prot_inverse(
    strategy_id: str,
    scorecards: Dict[str, Dict[str, Any]],
    trades_by_sid: Dict[str, List[Dict[str, Any]]],
) -> Dict[str, Any]:
    if not strategy_id.endswith("_PROT") or strategy_id.endswith("_PROT_MLB"):
        return {"applicable": False}
    base = strategy_id[: -len("_PROT")]
    if base not in scorecards:
        return {"applicable": True, "status": "NO_NORMAL_PAIR", "tags": []}
    prot = scorecards[strategy_id]
    norm = scorecards[base]
    tags: List[str] = []
    delta = float(prot.get("net_bp") or 0.0) - float(norm.get("net_bp") or 0.0)
    if delta >= 0:
        return {
            "applicable": True,
            "normal_id": base,
            "prot_net_bp": prot.get("net_bp"),
            "normal_net_bp": norm.get("net_bp"),
            "delta_bp": round(delta, 4),
            "verdict": "PROT_NOT_WORSE",
            "tags": [],
        }
    # Early exit / opportunity cost vs late guard
    p_trades = trades_by_sid.get(strategy_id) or []
    n_trades = trades_by_sid.get(base) or []
    p_hold = _mean_safe([float(t.get("hold_s") or 0.0) for t in p_trades]) or 0.0
    n_hold = _mean_safe([float(t.get("hold_s") or 0.0) for t in n_trades]) or 0.0
    p_mfe = _mean_safe([float(t.get("mfe_bp") or 0.0) for t in p_trades]) or 0.0
    n_mfe = _mean_safe([float(t.get("mfe_bp") or 0.0) for t in n_trades]) or 0.0
    if p_hold + 1e-9 < n_hold * 0.85 and p_mfe + 1e-9 < n_mfe:
        tags.append("PROT_EARLY_EXIT_OPPORTUNITY_LOSS")
        verdict = "EARLY_EXIT_OPPORTUNITY_LOSS"
    elif p_hold > n_hold * 1.1:
        tags.append("PROT_GUARD_DELAY")
        verdict = "GUARD_ACTIVATION_DELAY"
    else:
        tags.append("PROT_NET_INFERIOR")
        verdict = "PROT_NET_INFERIOR"
    return {
        "applicable": True,
        "normal_id": base,
        "prot_net_bp": prot.get("net_bp"),
        "normal_net_bp": norm.get("net_bp"),
        "delta_bp": round(delta, 4),
        "prot_avg_hold_s": round(p_hold, 4),
        "normal_avg_hold_s": round(n_hold, 4),
        "prot_avg_mfe_bp": round(p_mfe, 4),
        "normal_avg_mfe_bp": round(n_mfe, 4),
        "verdict": verdict,
        "tags": tags,
    }


def extract_failed_signature(
    strategy_id: str,
    score: Dict[str, Any],
    payoff: Dict[str, Any],
    toxicity: Dict[str, Any],
    prot_inv: Dict[str, Any],
) -> Dict[str, Any]:
    tags = []
    tags.extend(payoff.get("tags") or [])
    tags.extend(toxicity.get("tags") or [])
    tags.extend(prot_inv.get("tags") or [])
    if float(score.get("payoff_ratio") or 0.0) < 1.0:
        tags.append("STRUCTURE_ASYMMETRIC_LOSS")
    if float(score.get("avg_hold_s") or 0.0) > 60:
        tags.append("STRUCTURE_LONG_HOLD")
    # Stable signature string for factory blocklist
    key_tags = sorted(set(tags)) or ["GENERIC_UNDERWATER"]
    sig = f"{strategy_id.split('_')[0] if '_' in strategy_id else strategy_id}|{'+'.join(key_tags[:4])}"
    return {
        "failed_signature": sig,
        "failure_tags": key_tags,
        "strategy_id": strategy_id,
    }


def render_fix_markdown(
    strategy_id: str,
    score: Dict[str, Any],
    payoff: Dict[str, Any],
    toxicity: Dict[str, Any],
    prot_inv: Dict[str, Any],
    signature: Dict[str, Any],
    ts: datetime,
) -> str:
    lines = [
        f"# FIX_PRUNE Post-Mortem — `{strategy_id}`",
        "",
        f"- **pruned_jst**: `{ts.isoformat()}`",
        f"- **status**: `PRUNED`",
        f"- **governance**: LIVE={LIVE} WIRE={WIRE} ENFORCE={ENFORCE} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        "",
        "## Final Scorecard",
        f"- Trades={score.get('trades')}",
        f"- WinRate={score.get('win_rate_pct')}%",
        f"- Net_bp={score.get('net_bp')}",
        f"- PF={score.get('pf')}",
        f"- AvgHold_s={score.get('avg_hold_s')}",
        "",
        "## Payoff Structure",
        f"- avg_win_bp={payoff.get('avg_win_bp')}",
        f"- avg_loss_bp={payoff.get('avg_loss_bp')}",
        f"- payoff_ratio={payoff.get('payoff_ratio')}",
        f"- breakeven_wr_pct={payoff.get('breakeven_wr_pct')}",
        f"- wr_gap_pp={payoff.get('wr_gap_pp')}",
        f"- tags={payoff.get('tags')}",
        "",
        "## Toxicity / Regime (Loss vs Win)",
        f"- feature_join={toxicity.get('feature_join')}",
        f"- comparisons={json.dumps(toxicity.get('comparisons') or {}, ensure_ascii=False)}",
        f"- tags={toxicity.get('tags')}",
        "",
        "## PROT Inverse Effect",
        f"- {json.dumps(prot_inv, ensure_ascii=False)}",
        "",
        "## Failed Signature (factory block)",
        f"- failed_signature=`{signature.get('failed_signature')}`",
        f"- failure_tags={signature.get('failure_tags')}",
        "",
        "## Lesson (fact)",
        (
            f"- Strategy `{strategy_id}` met prune gate "
            f"(Trades>={PRUNE_TRADES_MIN} & Net<{PRUNE_NET_BP}bp "
            f"or WR<{PRUNE_WR_PCT}% & Net<0)."
        ),
        f"- Primary tags: {', '.join(signature.get('failure_tags') or ['NONE'])}",
        "",
        "## Recurrence Prevention",
        f"- Do not regenerate challengers matching `failed_signature={signature.get('failed_signature')}`.",
        f"- Recorded in `data/audit/failed_structure_signatures.jsonl` (append-only).",
        "",
    ]
    return "\n".join(lines)


def apply_prune_status_to_defs(
    strategy_id: str,
    postmortem_path: str,
    signature: Dict[str, Any],
    score: Dict[str, Any],
) -> None:
    """Mark CH_* def / arena slots PRUNED without deleting files."""
    _assert_gov()
    # Challenger JSON
    cdef = CHALLENGERS_DIR / f"{strategy_id}.json"
    if cdef.exists():
        try:
            raw = json.loads(cdef.read_text(encoding="utf-8"))
            raw["status"] = "PRUNED"
            raw["postmortem_path"] = postmortem_path
            raw["failed_signature"] = signature.get("failed_signature")
            raw["arena_metrics"] = score
            raw["governance_lock"] = {
                "WIRE": WIRE,
                "ENFORCE": ENFORCE,
                "LIVE": LIVE,
                "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            }
            cdef.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as e:
            print(f"[PRUNE] def_update_error id={strategy_id} err={type(e).__name__}", flush=True)

    # Arena registry: remove from active / promoted_hold (defs retained)
    if ARENA_REGISTRY.exists():
        try:
            reg = json.loads(ARENA_REGISTRY.read_text(encoding="utf-8"))
            for key in ("active", "promoted_hold"):
                reg[key] = [
                    s
                    for s in (reg.get(key) or [])
                    if str(s.get("strategy_id")) != strategy_id
                ]
            lock = reg.get("governance_lock") or {}
            lock.update(
                {
                    "WIRE": WIRE,
                    "ENFORCE": ENFORCE,
                    "LIVE": LIVE,
                    "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
                }
            )
            reg["governance_lock"] = lock
            ARENA_REGISTRY.write_text(
                json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        except Exception as e:
            print(f"[PRUNE] arena_update_error id={strategy_id} err={type(e).__name__}", flush=True)


def run_postmortem_prune(
    *,
    dry_run: bool = False,
    ledger_path: Path = UNIFIED_LEDGER,
    feature_lake_dir: Path = FEATURE_LAKE,
    fix_dir: Path = FIX_DIR,
    csr_jsonl: Path = CSR_JSONL,
    pruned_registry: Path = PRUNED_REGISTRY,
    experiment_ledger: Path = EXPERIMENT_LEDGER,
    failed_sig_ledger: Path = FAILED_SIG_LEDGER,
    lifecycle_ledger: Path = LIFECYCLE_LEDGER,
    update_live_defs: bool = True,
    join_features: bool = True,
) -> Dict[str, Any]:
    _assert_gov()
    print(
        f"[GOVERNANCE] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} "
        f"AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )
    already = load_pruned_ids(pruned_registry)
    trades_by = load_strategy_trades(ledger_path)
    scorecards: Dict[str, Dict[str, Any]] = {
        sid: compute_strategy_scorecard(trs) for sid, trs in trades_by.items()
    }
    protect = protected_ids(scorecards)
    candidates: List[str] = []
    for sid, sc in scorecards.items():
        if sid in already:
            continue
        if sid in protect:
            continue
        if meets_prune_criteria(sc):
            candidates.append(sid)
    candidates.sort()

    print(
        f"[PRUNE] scored={len(scorecards)} already_pruned={len(already)} "
        f"protected={len(protect)} candidates={candidates}",
        flush=True,
    )

    actions: List[Dict[str, Any]] = []
    new_entries: List[Dict[str, Any]] = []
    ts = _now()
    stamp = ts.strftime("%Y%m%d_%H%M%S")

    for sid in candidates:
        raw_trades = trades_by.get(sid) or []
        if join_features:
            enriched, _join_st = _attach_feature_snapshot(raw_trades, feature_lake_dir)
        else:
            enriched, _join_st = list(raw_trades), "SKIPPED"
        score = scorecards[sid]
        payoff = diagnose_payoff(score)
        toxicity = diagnose_toxicity(enriched)
        prot_inv = diagnose_prot_inverse(sid, scorecards, trades_by)
        signature = extract_failed_signature(sid, score, payoff, toxicity, prot_inv)
        primary_tag = (signature.get("failure_tags") or ["UNDERWATER"])[0]
        fix_name = f"FIX_PRUNE_{stamp}_{sid}.md"
        fix_path = fix_dir / fix_name
        md = render_fix_markdown(sid, score, payoff, toxicity, prot_inv, signature, ts)
        sha8 = hashlib.sha256(md.encode("utf-8")).hexdigest()[:8]
        try:
            postmortem_rel = str(fix_path.relative_to(ROOT))
        except ValueError:
            postmortem_rel = str(fix_path)

        entry = {
            "strategy_id": sid,
            "status": "PRUNED",
            "pruned_jst": ts.isoformat(),
            "metrics": score,
            "postmortem_path": postmortem_rel,
            "failure_tags": signature.get("failure_tags"),
            "failed_signature": signature.get("failed_signature"),
            "primary_tag": primary_tag,
            "payoff": payoff,
            "toxicity": toxicity,
            "prot_inverse": prot_inv,
            "stdout_sha256": sha8,
            "governance_lock": {
                "WIRE": WIRE,
                "ENFORCE": ENFORCE,
                "LIVE": LIVE,
                "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            },
        }
        action = {
            "action": "AUTO_PRUNED_3H",
            "strategy_id": sid,
            "reason": primary_tag,
            "doc": entry["postmortem_path"],
            "failed_signature": signature.get("failed_signature"),
            "metrics": score,
        }

        if dry_run:
            action["dry_run"] = True
            actions.append(action)
            print(
                f"[PRUNE] DRY_RUN id={sid} reason={primary_tag} "
                f"Net={score.get('net_bp')} Trades={score.get('trades')}",
                flush=True,
            )
            continue

        fix_dir.mkdir(parents=True, exist_ok=True)
        CSR_DIR.mkdir(parents=True, exist_ok=True)
        fix_path.write_text(md, encoding="utf-8")

        csr_rec = {
            "ts_jst": ts.isoformat(),
            "csr_type": "CSR_PRUNE_POSTMORTEM",
            "strategy_id": sid,
            "metrics": score,
            "failure_tags": signature.get("failure_tags"),
            "failed_signature": signature.get("failed_signature"),
            "postmortem_path": entry["postmortem_path"],
            "payoff": payoff,
            "toxicity_tags": toxicity.get("tags"),
            "prot_inverse": prot_inv,
            "stdout_sha256": sha8,
            "LIVE": LIVE,
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        }
        append_jsonl(csr_jsonl, csr_rec)

        ledger_rec = {
            "ts_jst": ts.isoformat(),
            "hypothesis_id": f"PRUNE_{sid}_{stamp}",
            "record_kind": "STRATEGY_PRUNE_POSTMORTEM",
            "strategy_id": sid,
            "features": list(TOXICITY_FEATURES),
            "features_used_n": len(TOXICITY_FEATURES),
            "n_oos": int(score.get("trades") or 0),
            "p_value": 1.0,
            "net_delta_bp": float(score.get("net_bp") or 0.0),
            "verdict": "FAIL",
            "note": f"AUTO_PRUNE primary_tag={primary_tag}",
            "stdout_sha256": sha8,
            "postmortem_path": entry["postmortem_path"],
            "failed_signature": signature.get("failed_signature"),
            "failure_tags": signature.get("failure_tags"),
            "status": "PRUNED",
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        }
        append_jsonl(experiment_ledger, ledger_rec)

        sig_rec = {
            "ts_jst": ts.isoformat(),
            "strategy_id": sid,
            "failed_signature": signature.get("failed_signature"),
            "failure_tags": signature.get("failure_tags"),
            "postmortem_path": entry["postmortem_path"],
            "LIVE": LIVE,
        }
        append_jsonl(failed_sig_ledger, sig_rec)

        append_jsonl(
            lifecycle_ledger,
            {
                "ts_jst": ts.isoformat(),
                "event": "PRUNED",
                "strategy_id": sid,
                "metrics": score,
                "postmortem_path": entry["postmortem_path"],
                "failed_signature": signature.get("failed_signature"),
                "LIVE": LIVE,
                "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            },
        )

        if update_live_defs:
            apply_prune_status_to_defs(sid, entry["postmortem_path"], signature, score)
        new_entries.append(entry)
        actions.append(action)
        print(
            f"[PRUNE] AUTO_PRUNED_3H strategy={sid} reason={primary_tag} "
            f"doc={entry['postmortem_path']} SHA256={sha8}",
            flush=True,
        )

    if new_entries and not dry_run:
        save_pruned_registry(new_entries, pruned_registry)

    assert LIVE == "OFF" and WIRE == "NO" and ENFORCE == 0 and AUTO_APPLY_LIVE is False
    return {
        "pruned": [a.get("strategy_id") for a in actions if not a.get("dry_run")],
        "actions": actions,
        "candidates": candidates,
        "protected_n": len(protect),
        "scored_n": len(scorecards),
        "already_pruned_n": len(already),
        "LIVE": LIVE,
        "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
    }


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Strategy post-mortem auto-pruner")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-feature-join", action="store_true")
    args = ap.parse_args(argv)
    _assert_gov()
    out = run_postmortem_prune(
        dry_run=bool(args.dry_run),
        join_features=not bool(args.no_feature_join),
    )
    print(json.dumps({"pruned": out.get("pruned"), "n_actions": len(out.get("actions") or [])}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
