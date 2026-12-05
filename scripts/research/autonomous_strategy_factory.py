#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/research/autonomous_strategy_factory.py — Autonomous strategy discovery / arena / retirement.

Phases:
  1 Discovery — DuckDB Feature Lake + Unified ledger loss patterns → challenger JSON
  2 Validation — OOS gate (N>=30, PF>=1.25, Net_bp>0) + audit_agent_work.py
  3 Adoption — READY_FOR_ARENA → arena_registry.json (max 8 active slots)
  4 Promotion & Retirement — promoted → promoted_hold (PROMOTED_HOLD); LIVE never auto-applied

Governance Lock (immutable):
  WIRE = "NO"
  ENFORCE = 0
  LIVE = "OFF"
  AUTO_APPLY_LIVE = False
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

VENV_SITE = ROOT / "venv" / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
if VENV_SITE.exists() and str(VENV_SITE) not in sys.path:
    sys.path.insert(0, str(VENV_SITE))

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
FEATURE_LAKE = ROOT / "data" / "feature_lake"
UNIFIED_LEDGER = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
CHALLENGERS_DIR = ROOT / "data" / "strategies" / "challengers"
ARCHIVED_DIR = ROOT / "data" / "strategies" / "archived"
ARENA_REGISTRY = CHALLENGERS_DIR / "arena_registry.json"
LIFECYCLE_LEDGER = ROOT / "data" / "audit" / "strategy_lifecycle.jsonl"
EXPERIMENT_LEDGER = ROOT / "data" / "audit" / "experiment_ledger.jsonl"
FAILED_SIG_LEDGER = ROOT / "data" / "audit" / "failed_structure_signatures.jsonl"
WEBHOOKS_CFG = ROOT / "data" / "config" / "discord_webhooks.json"

# GO 2026-11-21: freeze CH_* clone proliferation (set AGY_MAX_ARENA_SLOTS>0 to re-open)
MAX_ARENA_SLOTS = int(os.environ.get("AGY_MAX_ARENA_SLOTS", "0"))
DISABLE_STRATEGY_FACTORY = os.environ.get("DISABLE_STRATEGY_FACTORY", "1") == "1"
OOS_N_MIN = 30
GATE_PF_MIN = 1.30
GATE_NET_MIN = 0.0
RETIRE_TRADES_MIN = 50
RETIRE_PF_MAX = 1.05
PROMOTE_TRADES_MIN = 100
PROMOTE_PF_MIN = 1.35
PROMOTE_NET_MIN = 50.0
PROMOTED_HOLD_STATUSES = ("PROMOTED_HOLD", "PROMOTED_LIVE_CANDIDATE")

FORBIDDEN_STRUCTURES = (
    "market_order_abuse",
    "immediate_timeout_market_stoploss",
    "best_quote_thin_profit_passive_wait",
)
# Parent templates for challenger cloning (Lane A frozen baselines — never mutated)
PARENT_BASE_STRATEGIES = ("MS1x2_PROT", "WOBIMM4x2_PROT")
BASE_STRATEGIES = PARENT_BASE_STRATEGIES  # alias for pattern-generation mapping
LANE_A_FROZEN = ("MS1x2_PROT", "WOBIMM4x2_PROT")
BASELINE_POOL = ("MS1x2_PROT", "WOBIMM4x2_PROT", "MS1x2", "WOBIMM4x2")
# Preserve first-wave MS1 challengers / promoted records from destructive swap
PROTECTED_ARENA_PREFIXES = ("CH_20261115180531_",)

PRIMARY_FEATURES = (
    "cancel_velocity_qty_1s",
    "cancel_velocity_cnt_1s",
    "book_replenish_ratio",
    "queue_depletion_rate_bid",
    "queue_depletion_rate_ask",
    "spread_bp",
    "l1_ratio",
    "micro_dev",
)

# Discovery templates (loss regimes + J Law VCP 2 principles)
# gate: quantile on Feature Lake → ALLOW_ONLY_IF with gate_op
# LOSS_PATTERNS is a backward-compat alias of DISCOVERY_TEMPLATES pattern ids
DISCOVERY_TEMPLATES: Tuple[Dict[str, Any], ...] = (
    {
        "pattern_id": "high_cancel_velocity_adverse",
        "kind": "loss_regime",
        "gates": (
            {"feature": "cancel_velocity_qty_1s", "q": 0.75, "gate_op": "<="},
        ),
    },
    {
        "pattern_id": "low_book_replenish_liquidity_dry",
        "kind": "loss_regime",
        "gates": (
            {"feature": "book_replenish_ratio", "q": 0.25, "gate_op": ">="},
        ),
    },
    {
        "pattern_id": "high_queue_depletion_bid",
        "kind": "loss_regime",
        "gates": (
            {"feature": "queue_depletion_rate_bid", "q": 0.75, "gate_op": "<="},
        ),
    },
    # VCP① supply dry-up / vol contraction — calm cancel + non-excessive spread
    {
        "pattern_id": "vcp_volatility_contraction",
        "kind": "vcp_entry",
        "gates": (
            {"feature": "spread_bp", "q": 0.75, "gate_op": "<="},
            {"feature": "cancel_velocity_qty_1s", "q": 0.50, "gate_op": "<="},
        ),
    },
    # VCP② breakeven lock after MFE arm (runtime exit_controls; not a leak feature)
    {
        "pattern_id": "vcp_breakeven_lock_exit",
        "kind": "vcp_exit",
        "gates": (
            {"feature": "cancel_velocity_qty_1s", "q": 0.75, "gate_op": "<="},
        ),
        "exit_controls": {
            "breakeven_arm_mfe_bp": 1.5,
            "breakeven_floor_bp": 0.1,
            "exit_type": "PASSIVE_MAKER_LOCK",
        },
    },
)
LOSS_PATTERNS: Tuple[str, ...] = tuple(
    str(t["pattern_id"]) for t in DISCOVERY_TEMPLATES
)


def _assert_gov() -> None:
    assert (
        WIRE == "NO"
        and ENFORCE == 0
        and LIVE == "OFF"
        and AUTO_APPLY is False
        and AUTO_APPLY_LIVE is False
    ), "GOVERNANCE_VIOLATION"


def _now() -> datetime:
    return datetime.now(JST)


def _sha8(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def append_jsonl(path: Path, record: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


def resolve_webhook_url() -> str:
    if WEBHOOKS_CFG.exists():
        try:
            data = json.loads(WEBHOOKS_CFG.read_text(encoding="utf-8"))
            url = (
                data.get("cursor_research_webhook")
                or data.get("default_research_webhook")
                or ""
            )
            if url:
                return str(url)
        except Exception:
            pass
    return (
        "https://discord.com/api/webhooks/1570612187016339536/"
        "IrcGwpQ_R2VoKK67bKHHngRXFxTIzwr_nifzNU_knydNKMFkQzfhhI7ZBcv4-w5G7DUy"
    )


# ---------------------------------------------------------------------------
# DuckDB helpers
# ---------------------------------------------------------------------------
def _duck() -> Any:
    import duckdb

    conn = duckdb.connect(":memory:")
    conn.execute("SET threads TO 1; SET memory_limit = '512MB';")
    return conn


def load_feature_lake_primary(max_hours: int = 48) -> Any:
    """Return pandas DataFrame of primary (non-leak) Feature Lake columns."""
    import pandas as pd

    files = sorted(FEATURE_LAKE.glob("date=*/hour=*.parquet"))
    if not files:
        return pd.DataFrame()
    files = files[-max_hours:]
    conn = _duck()
    globs = ", ".join(f"'{p.resolve()}'" for p in files)
    # Select only primary + time keys (no leak prefixes in SELECT list)
    cols = ["timestamp", "t_sec", "mid"] + [c for c in PRIMARY_FEATURES]
    # Some partitions may miss a column — union_by_name then project safely
    df = conn.execute(
        f"SELECT * FROM read_parquet([{globs}], union_by_name=True)"
    ).fetchdf()
    conn.close()
    keep = [c for c in cols if c in df.columns]
    out = df[keep].copy()
    # Enforce no leak features in working set
    feature_cols = [c for c in out.columns if c not in ("timestamp", "t_sec", "mid")]
    for c in feature_cols:
        cl = c.lower()
        for pfx in ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_"):
            assert not cl.startswith(pfx), f"LEAKAGE_DETECTED: {c}"
    return out


def load_ledger_trades(
    ledger_path: Path = UNIFIED_LEDGER,
    strategies: Optional[Tuple[str, ...]] = None,
) -> List[Dict[str, Any]]:
    if not ledger_path.exists():
        return []
    wanted = set(strategies) if strategies else None
    rows: List[Dict[str, Any]] = []
    with ledger_path.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                o = json.loads(line)
            except json.JSONDecodeError:
                continue
            sid = str(o.get("strategy") or "")
            if wanted is not None and sid not in wanted:
                continue
            try:
                ret = float(o.get("ret_bp") or 0.0)
            except (TypeError, ValueError):
                continue
            rows.append(o)
            _ = ret
    return rows


# ---------------------------------------------------------------------------
# Phase 1 — Discovery
# ---------------------------------------------------------------------------
def _assert_no_leak_feature(feat: str) -> None:
    fl = str(feat).lower()
    for pfx in ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_"):
        assert not fl.startswith(pfx), f"LEAKAGE_DETECTED: {feat}"


def discover_loss_patterns(
    fl_df: Any,
    ledger_rows: List[Dict[str, Any]],
    parent_bases: Tuple[str, ...] = PARENT_BASE_STRATEGIES,
) -> List[Dict[str, Any]]:
    """Mine loss-regime + VCP templates per parent base (MS1x2_PROT + WOBIMM4x2_PROT)."""
    patterns: List[Dict[str, Any]] = []
    if fl_df is None or getattr(fl_df, "empty", True):
        return patterns

    for base in parent_bases:
        assert base in PARENT_BASE_STRATEGIES
        base_rows = [r for r in ledger_rows if str(r.get("strategy") or "") == base]
        losses = []
        for r in base_rows:
            try:
                ret = float(r.get("ret_bp") or 0.0)
            except (TypeError, ValueError):
                continue
            if ret < 0:
                losses.append(r)

        for tmpl in DISCOVERY_TEMPLATES:
            entry_gates: List[Dict[str, Any]] = []
            gate_meta: List[Dict[str, Any]] = []
            skip = False
            for g in tmpl.get("gates") or ():
                feat = str(g.get("feature") or "")
                if feat not in fl_df.columns:
                    skip = True
                    break
                _assert_no_leak_feature(feat)
                q = float(g.get("q") or 0.5)
                gate_op = str(g.get("gate_op") or "<=")
                series = fl_df[feat].astype(float)
                thr = float(series.quantile(q))
                entry_gates.append(
                    {
                        "feature": feat,
                        "op": gate_op,
                        "threshold": thr,
                        "action": "ALLOW_ONLY_IF",
                    }
                )
                gate_meta.append(
                    {
                        "feature": feat,
                        "q": q,
                        "threshold": thr,
                        "gate_op": gate_op,
                    }
                )
            if skip or not entry_gates:
                continue

            # Primary feature = first gate (compat with older ID/path helpers)
            primary = entry_gates[0]
            pat: Dict[str, Any] = {
                "pattern_id": str(tmpl.get("pattern_id")),
                "kind": str(tmpl.get("kind") or "loss_regime"),
                "feature": primary["feature"],
                "threshold": float(primary["threshold"]),
                "gate_op": str(primary["op"]),
                "entry_gates": entry_gates,
                "gate_meta": gate_meta,
                "n_feature_rows": int(len(fl_df)),
                "n_loss_trades_baseline": len(losses),
                "base_strategy": base,
            }
            if tmpl.get("exit_controls"):
                pat["exit_controls"] = dict(tmpl["exit_controls"])
            patterns.append(pat)
    return patterns


def _reject_forbidden_structures(defn: Dict[str, Any]) -> bool:
    """Return True if definition is clean (forbidden structures explicitly rejected)."""
    rejected = set(defn.get("forbidden_structures_rejected") or [])
    if not all(b in rejected for b in FORBIDDEN_STRUCTURES):
        return False
    struct = defn.get("structure") or {}
    if struct.get("order_type") != "LIMIT_MAKER_ONLY":
        return False
    if struct.get("no_immediate_timeout_market_sl") is not True:
        return False
    if struct.get("no_thin_profit_best_passive") is not True:
        return False
    if str(struct.get("order_type") or "").upper() in ("MARKET", "IOC", "FOK"):
        return False
    return True


def _parent_tag(base: str) -> str:
    """Short parent tag for strategy_id / filename (WOBIMM4X2 / MS1X2)."""
    if base == "WOBIMM4x2_PROT":
        return "WOBIMM4X2"
    if base == "MS1x2_PROT":
        return "MS1X2"
    return "".join(ch for ch in base.upper() if ch.isalnum())[:12] or "BASE"


def load_failed_signatures(path: Path = FAILED_SIG_LEDGER) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    if not path.exists():
        return rows
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
    return rows


def pattern_blocked_by_failed_signature(
    pattern: Dict[str, Any],
    failed_rows: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """True if pattern_id / kind matches a previously pruned failed_signature tag set."""
    rows = failed_rows if failed_rows is not None else load_failed_signatures()
    pid = str(pattern.get("pattern_id") or "").upper()
    kind = str(pattern.get("kind") or "").upper()
    for r in rows:
        tags = [str(t).upper() for t in (r.get("failure_tags") or [])]
        sig = str(r.get("failed_signature") or "").upper()
        # Block exact signature collision or overlapping structural tags
        if pid and pid in sig:
            return True
        if kind and any(kind in t for t in tags):
            return True
        if "STRUCTURE_ASYMMETRIC_LOSS" in tags and kind in ("LOSS_REGIME", ""):
            # Do not blanket-block all loss_regime; only when signature names pattern
            continue
    return False


def generate_challenger_def(pattern: Dict[str, Any], ts: Optional[datetime] = None) -> Dict[str, Any]:
    t = ts or _now()
    stamp = t.strftime("%Y%m%d%H%M%S")
    base = str(pattern.get("base_strategy") or "MS1x2_PROT")
    assert base in PARENT_BASE_STRATEGIES, f"UNKNOWN_PARENT_BASE: {base}"
    tag = str(pattern.get("pattern_id") or "PAT")[:20].upper().replace("-", "_")
    parent = _parent_tag(base)
    # WOBIMM: CH_<ts>_WOBIMM4X2_<pattern> ; MS1: CH_<ts>_MS1X2_<pattern>
    sid = f"CH_{stamp}_{parent}_{tag}"[:64]

    if pattern.get("entry_gates"):
        entry_gates = list(pattern["entry_gates"])
    else:
        feat = str(pattern.get("feature"))
        _assert_no_leak_feature(feat)
        entry_gates = [
            {
                "feature": feat,
                "op": str(pattern.get("gate_op") or "<="),
                "threshold": float(pattern.get("threshold") or 0.0),
                "action": "ALLOW_ONLY_IF",
            }
        ]
    for g in entry_gates:
        _assert_no_leak_feature(str(g.get("feature") or ""))

    exit_mode = "PROT_RESTING_OR_CAP"
    exit_controls = None
    if pattern.get("exit_controls"):
        exit_controls = dict(pattern["exit_controls"])
        assert exit_controls.get("exit_type") == "PASSIVE_MAKER_LOCK"
        assert float(exit_controls.get("breakeven_arm_mfe_bp") or 0.0) > 0.0
        assert float(exit_controls.get("breakeven_floor_bp") or -1.0) >= 0.0
        exit_mode = "BREAKEVEN_LOCK"

    defn: Dict[str, Any] = {
        "strategy_id": sid,
        "status": "DISCOVERED",
        "created_jst": t.isoformat(),
        "governance_lock": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "base_strategy": base,
        "forbidden_structures_rejected": list(FORBIDDEN_STRUCTURES),
        "structure": {
            "order_type": "LIMIT_MAKER_ONLY",
            "exit_mode": exit_mode,
            "no_immediate_timeout_market_sl": True,
            "no_thin_profit_best_passive": True,
            "no_market_order_abuse": True,
        },
        "entry_gates": entry_gates,
        "loss_pattern": dict(pattern),
        "backtest": {},
        "arena_metrics": {},
    }
    if exit_controls is not None:
        defn["exit_controls"] = exit_controls
    assert _reject_forbidden_structures(defn), "FORBIDDEN_STRUCTURE"
    assert LIVE == "OFF" and AUTO_APPLY_LIVE is False
    return defn


def phase1_discovery(
    *,
    dry_run: bool = False,
    out_dir: Path = CHALLENGERS_DIR,
) -> List[Dict[str, Any]]:
    _assert_gov()
    out_dir.mkdir(parents=True, exist_ok=True)
    fl = load_feature_lake_primary()
    ledger = load_ledger_trades(strategies=BASELINE_POOL)
    patterns = discover_loss_patterns(fl, ledger, parent_bases=PARENT_BASE_STRATEGIES)
    print(
        f"[P1] patterns={len(patterns)} parents={list(PARENT_BASE_STRATEGIES)} "
        f"fl_rows={0 if getattr(fl, 'empty', True) else len(fl)} "
        f"ledger_baseline={len(ledger)}",
        flush=True,
    )
    # Prefer one pattern per parent round-robin so WOBIMM4x2_PROT gets slots
    by_base: Dict[str, List[Dict[str, Any]]] = {b: [] for b in PARENT_BASE_STRATEGIES}
    for p in patterns:
        b = str(p.get("base_strategy") or "")
        if b in by_base:
            by_base[b].append(p)
    ordered: List[Dict[str, Any]] = []
    max_len = max((len(v) for v in by_base.values()), default=0)
    for i in range(max_len):
        for b in PARENT_BASE_STRATEGIES:
            if i < len(by_base[b]):
                ordered.append(by_base[b][i])

    failed_rows = load_failed_signatures()
    generated: List[Dict[str, Any]] = []
    for p in ordered[:MAX_ARENA_SLOTS]:
        if pattern_blocked_by_failed_signature(p, failed_rows):
            print(
                f"[P1] SKIP_FAILED_SIGNATURE pattern={p.get('pattern_id')} "
                f"base={p.get('base_strategy')}",
                flush=True,
            )
            continue
        defn = generate_challenger_def(p)
        if not _reject_forbidden_structures(defn):
            print(f"[P1] REJECT_FORBIDDEN {defn.get('strategy_id')}", flush=True)
            continue
        path = out_dir / f"{defn['strategy_id']}.json"
        if not dry_run:
            path.write_text(json.dumps(defn, ensure_ascii=False, indent=2), encoding="utf-8")
        defn["_path"] = str(path)
        generated.append(defn)
        print(
            f"[P1] DISCOVERED id={defn['strategy_id']} base={p.get('base_strategy')} "
            f"feat={p.get('feature')} thr={p.get('threshold')} gate_op={p.get('gate_op')}",
            flush=True,
        )
    return generated


# ---------------------------------------------------------------------------
# Phase 2 — Validation (OOS backtest + audit)
# ---------------------------------------------------------------------------
def _profit_factor(rets: List[float]) -> float:
    wins = sum(r for r in rets if r > 0)
    losses = sum(r for r in rets if r < 0)
    if losses == 0:
        return float("inf") if wins > 0 else 0.0
    return wins / abs(losses)


def attach_features_to_trades(
    trades: List[Dict[str, Any]],
    fl_df: Any,
) -> List[Dict[str, Any]]:
    """Nearest Feature Lake row by timestamp (ms)."""
    if fl_df is None or getattr(fl_df, "empty", True) or "timestamp" not in fl_df.columns:
        return []
    import numpy as np

    ts_arr = fl_df["timestamp"].astype("int64").to_numpy()
    out: List[Dict[str, Any]] = []
    for tr in trades:
        t_raw = tr.get("entry_time") or tr.get("time") or ""
        try:
            if isinstance(t_raw, (int, float)):
                t_ms = int(t_raw)
            else:
                dt = datetime.fromisoformat(str(t_raw).replace("Z", "+00:00"))
                t_ms = int(dt.timestamp() * 1000)
        except Exception:
            continue
        idx = int(np.searchsorted(ts_arr, t_ms, side="right") - 1)
        if idx < 0 or idx >= len(ts_arr):
            continue
        row = fl_df.iloc[idx]
        merged = dict(tr)
        for feat in PRIMARY_FEATURES:
            if feat in fl_df.columns:
                try:
                    merged[feat] = float(row[feat])
                except Exception:
                    merged[feat] = 0.0
        try:
            merged["_ret_bp"] = float(tr.get("ret_bp") or 0.0)
        except (TypeError, ValueError):
            continue
        out.append(merged)
    return out


def evaluate_gate_oos(
    defn: Dict[str, Any],
    enriched: List[Dict[str, Any]],
) -> Dict[str, Any]:
    """Time-ordered OOS: keep trades that pass entry_gates; require N>=30."""
    if len(enriched) < OOS_N_MIN:
        return {
            "oos_n": len(enriched),
            "pf": 0.0,
            "net_bp": 0.0,
            "verdict": "NEED_MORE_DATA",
        }
    # Chronological split 60/40 (shuffle=False)
    mid = int(len(enriched) * 0.6)
    train, test = enriched[:mid], enriched[mid:]
    assert train and test

    def _t(x: Dict[str, Any]) -> str:
        return str(x.get("entry_time") or x.get("time") or "")

    t_train = [_t(x) for x in train if _t(x)]
    t_test = [_t(x) for x in test if _t(x)]
    if t_train and t_test:
        assert max(t_train) <= min(t_test), "TIME_SPLIT_VIOLATION"

    gates = defn.get("entry_gates") or []
    for g in gates:
        feat_l = str(g.get("feature") or "").lower()
        for pfx in ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_"):
            assert not feat_l.startswith(pfx), f"LEAKAGE_DETECTED: {g.get('feature')}"

    kept: List[float] = []
    for tr in test:
        ok = True
        for g in gates:
            feat = str(g.get("feature"))
            op = str(g.get("op"))
            thr = float(g.get("threshold") or 0.0)
            val = float(tr.get(feat) or 0.0)
            if op == "<=" and not (val <= thr):
                ok = False
            elif op == ">=" and not (val >= thr):
                ok = False
            elif op == "<" and not (val < thr):
                ok = False
            elif op == ">" and not (val > thr):
                ok = False
            elif op == "==" and not (val == thr):
                ok = False
        if ok:
            kept.append(float(tr["_ret_bp"]))

    n = len(kept)
    if n < OOS_N_MIN:
        return {
            "oos_n": n,
            "pf": 0.0,
            "net_bp": round(sum(kept), 4) if kept else 0.0,
            "verdict": "NEED_MORE_DATA",
            "test_pool": len(test),
        }
    net = float(sum(kept))
    pf = float(_profit_factor(kept))
    if math.isinf(pf):
        pf = 99.0
    verdict = "PASS" if (pf >= GATE_PF_MIN and net > GATE_NET_MIN) else "FAIL"
    return {
        "oos_n": n,
        "pf": round(pf, 4),
        "net_bp": round(net, 4),
        "verdict": verdict,
        "test_pool": len(test),
    }


def run_audit_subprocess() -> Tuple[int, str]:
    script = ROOT / "scripts" / "research" / "audit_agent_work.py"
    py = ROOT / "venv" / "bin" / "python3"
    if not py.exists():
        py = Path(sys.executable)
    cmd = [str(py), str(script)]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(ROOT),
            capture_output=True,
            text=True,
            timeout=180,
            env={**os.environ, "OMP_NUM_THREADS": "1"},
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        return int(proc.returncode), out
    except Exception as e:
        return 1, f"AUDIT_EXEC_ERROR {type(e).__name__}: {e}"


def phase2_validate(
    candidates: List[Dict[str, Any]],
    *,
    dry_run: bool = False,
) -> List[Dict[str, Any]]:
    _assert_gov()
    fl = load_feature_lake_primary()
    ledger = load_ledger_trades(strategies=BASELINE_POOL)
    enriched = attach_features_to_trades(ledger, fl)
    print(f"[P2] enriched_trades={len(enriched)}", flush=True)

    audit_rc, audit_out = run_audit_subprocess()
    audit_ok = audit_rc == 0
    print(f"[P2] audit_rc={audit_rc} audit_ok={audit_ok}", flush=True)
    if not audit_ok:
        print(f"[P2] AUDIT_FAIL excerpt={audit_out[-500:]}", flush=True)

    ready: List[Dict[str, Any]] = []
    for defn in candidates:
        base = str(defn.get("base_strategy") or "")
        assert base in PARENT_BASE_STRATEGIES, f"UNKNOWN_PARENT_BASE: {base}"
        base_enriched = [t for t in enriched if str(t.get("strategy") or "") == base]
        if not base_enriched:
            # Fallback: all PROT parents if exact base absent in attach window
            base_enriched = [
                t
                for t in enriched
                if str(t.get("strategy") or "") in PARENT_BASE_STRATEGIES
            ]
        bt = evaluate_gate_oos(defn, base_enriched)
        defn["backtest"] = bt
        sid = defn["strategy_id"]
        path = Path(defn.get("_path") or (CHALLENGERS_DIR / f"{sid}.json"))

        record = {
            "ts_jst": _now().isoformat(),
            "hypothesis_id": sid,
            "record_kind": "CHALLENGER_ARENA",
            "base_strategy": base,
            "features": [g.get("feature") for g in (defn.get("entry_gates") or [])],
            "oos_n": bt.get("oos_n"),
            "n_oos": bt.get("oos_n"),
            "pf": bt.get("pf"),
            "net_bp": bt.get("net_bp"),
            "net_delta_bp": bt.get("net_bp"),
            "verdict": bt.get("verdict"),
            "stdout_sha256": _sha8(json.dumps(bt, sort_keys=True)),
            "audit_ok": audit_ok,
            "LIVE": LIVE,
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        }
        if not dry_run:
            append_jsonl(EXPERIMENT_LEDGER, record)

        if bt.get("verdict") == "PASS" and audit_ok:
            defn["status"] = "READY_FOR_ARENA"
            ready.append(defn)
            print(
                f"[P2] READY id={sid} OOS_N={bt['oos_n']} PF={bt['pf']} "
                f"Net_bp={bt['net_bp']} Verdict=PASS",
                flush=True,
            )
        else:
            defn["status"] = "DISCOVERED" if bt.get("verdict") == "NEED_MORE_DATA" else "REJECTED_GATE"
            print(
                f"[P2] HOLD id={sid} OOS_N={bt.get('oos_n')} PF={bt.get('pf')} "
                f"Net_bp={bt.get('net_bp')} Verdict={bt.get('verdict')} audit_ok={audit_ok}",
                flush=True,
            )

        if not dry_run and path:
            # strip internal
            to_write = {k: v for k, v in defn.items() if not k.startswith("_")}
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(to_write, ensure_ascii=False, indent=2), encoding="utf-8")
            defn["_path"] = str(path)

    return ready


# ---------------------------------------------------------------------------
# Phase 3 — Arena adoption
# ---------------------------------------------------------------------------
def load_arena_registry(path: Path = ARENA_REGISTRY) -> Dict[str, Any]:
    if not path.exists():
        return {
            "schema_version": "1.0",
            "governance_lock": {
                "WIRE": WIRE,
                "ENFORCE": ENFORCE,
                "LIVE": LIVE,
                "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            },
            "max_slots": MAX_ARENA_SLOTS,
            "active": [],
            "promoted_hold": [],
        }
    data = json.loads(path.read_text(encoding="utf-8"))
    if "promoted_hold" not in data or data.get("promoted_hold") is None:
        data["promoted_hold"] = []
    if "active" not in data or data.get("active") is None:
        data["active"] = []
    return data


def save_arena_registry(reg: Dict[str, Any], path: Path = ARENA_REGISTRY) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    reg["governance_lock"] = {
        "WIRE": WIRE,
        "ENFORCE": ENFORCE,
        "LIVE": LIVE,
        "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
    }
    reg["max_slots"] = MAX_ARENA_SLOTS
    if "promoted_hold" not in reg or reg.get("promoted_hold") is None:
        reg["promoted_hold"] = []
    if "active" not in reg or reg.get("active") is None:
        reg["active"] = []
    assert reg["governance_lock"]["LIVE"] == "OFF"
    assert reg["governance_lock"]["WIRE"] == "NO"
    assert int(reg["governance_lock"]["ENFORCE"]) == 0
    assert reg["governance_lock"]["AUTO_APPLY_LIVE"] is False
    path.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")


def _def_status_is_promoted(status: Any) -> bool:
    return str(status or "") in PROMOTED_HOLD_STATUSES


def move_to_promoted_hold(
    strategy_id: str,
    metrics: Optional[Dict[str, Any]] = None,
    *,
    dry_run: bool = False,
    registry_path: Optional[Path] = None,
    challengers_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Move strategy from active → promoted_hold; keep def JSON; never touch LIVE."""
    _assert_gov()
    assert LIVE == "OFF" and AUTO_APPLY_LIVE is False
    registry_path = registry_path or ARENA_REGISTRY
    challengers_dir = challengers_dir or CHALLENGERS_DIR
    sid = str(strategy_id or "")
    metrics = metrics or {}
    event = {
        "ts_jst": _now().isoformat(),
        "event": "PROMOTED_HOLD",
        "strategy_id": sid,
        "metrics": metrics,
        "LIVE": LIVE,
        "WIRE": WIRE,
        "ENFORCE": ENFORCE,
        "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        "note": "freed_active_slot_defs_retained_for_unified_dryrun",
    }
    if dry_run or not sid:
        return event

    reg = load_arena_registry(registry_path)
    active = list(reg.get("active") or [])
    hold = list(reg.get("promoted_hold") or [])
    hold_ids = {str(h.get("strategy_id")) for h in hold}

    moved_slot: Optional[Dict[str, Any]] = None
    remaining: List[Dict[str, Any]] = []
    for slot in active:
        if str(slot.get("strategy_id")) == sid:
            moved_slot = dict(slot)
        else:
            remaining.append(slot)

    if moved_slot is None and sid not in hold_ids:
        # Still register hold from def path if present
        def_rel = f"data/strategies/challengers/{sid}.json"
        moved_slot = {
            "strategy_id": sid,
            "base_strategy": None,
            "def_path": def_rel,
            "adopted_jst": _now().isoformat(),
            "status": "PROMOTED_HOLD",
        }
        src = challengers_dir / f"{sid}.json"
        if src.exists():
            try:
                raw0 = json.loads(src.read_text(encoding="utf-8"))
                moved_slot["base_strategy"] = raw0.get("base_strategy")
                try:
                    moved_slot["def_path"] = str(src.relative_to(ROOT))
                except ValueError:
                    moved_slot["def_path"] = str(src)
            except Exception:
                pass

    if moved_slot is not None and sid not in hold_ids:
        moved_slot["status"] = "PROMOTED_HOLD"
        if metrics:
            moved_slot["arena_metrics"] = metrics
        moved_slot["promoted_hold_jst"] = _now().isoformat()
        hold.append(moved_slot)

    reg["active"] = remaining
    reg["promoted_hold"] = hold
    save_arena_registry(reg, registry_path)

    src = challengers_dir / f"{sid}.json"
    if src.exists():
        raw = json.loads(src.read_text(encoding="utf-8"))
        raw["status"] = "PROMOTED_HOLD"
        if metrics:
            raw["arena_metrics"] = metrics
        raw["governance_lock"] = {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        }
        src.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")

    append_jsonl(LIFECYCLE_LEDGER, event)
    print(
        f"[P4] PROMOTED_HOLD id={sid} active_slots={len(remaining)}/{MAX_ARENA_SLOTS} "
        f"hold_n={len(hold)} LIVE={LIVE}",
        flush=True,
    )
    assert LIVE == "OFF" and WIRE == "NO" and ENFORCE == 0 and AUTO_APPLY_LIVE is False
    return event


def reconcile_promoted_hold(
    *,
    dry_run: bool = False,
    registry_path: Optional[Path] = None,
    challengers_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Move already-promoted ACTIVE slots into promoted_hold; free active capacity."""
    _assert_gov()
    registry_path = registry_path or ARENA_REGISTRY
    challengers_dir = challengers_dir or CHALLENGERS_DIR
    reg = load_arena_registry(registry_path)
    active = list(reg.get("active") or [])
    moved: List[str] = []
    for slot in list(active):
        sid = str(slot.get("strategy_id") or "")
        if not sid:
            continue
        slot_status = str(slot.get("status") or "")
        def_status = ""
        src = challengers_dir / f"{sid}.json"
        if src.exists():
            try:
                def_status = str(json.loads(src.read_text(encoding="utf-8")).get("status") or "")
            except Exception:
                def_status = ""
        if _def_status_is_promoted(slot_status) or _def_status_is_promoted(def_status):
            metrics = {}
            if src.exists():
                try:
                    metrics = dict(json.loads(src.read_text(encoding="utf-8")).get("arena_metrics") or {})
                except Exception:
                    metrics = {}
            if not dry_run:
                move_to_promoted_hold(
                    sid,
                    metrics,
                    dry_run=False,
                    registry_path=registry_path,
                    challengers_dir=challengers_dir,
                )
            moved.append(sid)
    if not dry_run:
        reg2 = load_arena_registry(registry_path)
        reg2["max_slots"] = MAX_ARENA_SLOTS
        save_arena_registry(reg2, registry_path)
    print(
        f"[P4] reconcile_promoted_hold moved={moved} max_slots={MAX_ARENA_SLOTS}",
        flush=True,
    )
    return {"moved": moved, "max_slots": MAX_ARENA_SLOTS}


def _is_protected_arena_id(strategy_id: str) -> bool:
    sid = str(strategy_id or "")
    return any(sid.startswith(p) for p in PROTECTED_ARENA_PREFIXES)


def _pick_swap_victim(
    active: List[Dict[str, Any]],
    ledger_path: Path,
) -> Optional[Dict[str, Any]]:
    """Lowest Net_bp among unprotected ACTIVE slots with enough trades; else None."""
    candidates: List[Tuple[float, Dict[str, Any]]] = []
    for slot in active:
        sid = str(slot.get("strategy_id") or "")
        if not sid or _is_protected_arena_id(sid):
            continue
        if _def_status_is_promoted(slot.get("status")):
            continue
        m = compute_challenger_metrics(sid, ledger_path=ledger_path)
        trades = int(m.get("trades") or 0)
        net = float(m.get("net_bp") or 0.0)
        # Prefer swapping weak / empty non-protected slots
        score = net if trades >= 10 else -1e9
        candidates.append((score, slot))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    return candidates[0][1]


def phase3_adopt(
    ready: List[Dict[str, Any]],
    *,
    dry_run: bool = False,
    registry_path: Path = ARENA_REGISTRY,
    ledger_path: Path = UNIFIED_LEDGER,
    challengers_dir: Path = CHALLENGERS_DIR,
    archived_dir: Path = ARCHIVED_DIR,
) -> Dict[str, Any]:
    _assert_gov()
    reg = load_arena_registry(registry_path)
    active = list(reg.get("active") or [])
    hold = list(reg.get("promoted_hold") or [])
    existing_ids = {str(a.get("strategy_id")) for a in active} | {
        str(h.get("strategy_id")) for h in hold
    }
    adopted: List[str] = []
    swapped: List[str] = []

    for defn in ready:
        sid = str(defn["strategy_id"])
        if sid in existing_ids:
            continue
        if len(active) >= MAX_ARENA_SLOTS:
            victim = _pick_swap_victim(active, ledger_path)
            if victim is None:
                print(f"[P3] SKIP_FULL id={sid} (no swappable slot; protected preserved)", flush=True)
                break
            vid = str(victim.get("strategy_id"))
            assert not _is_protected_arena_id(vid), "PROTECTED_SWAP_FORBIDDEN"
            if not dry_run:
                retire_challenger(
                    vid,
                    compute_challenger_metrics(vid, ledger_path=ledger_path),
                    dry_run=False,
                    challengers_dir=challengers_dir,
                    archived_dir=archived_dir,
                    registry_path=registry_path,
                )
                # reload after retire
                reg = load_arena_registry(registry_path)
                active = list(reg.get("active") or [])
                hold = list(reg.get("promoted_hold") or [])
                existing_ids = {str(a.get("strategy_id")) for a in active} | {
                    str(h.get("strategy_id")) for h in hold
                }
            else:
                active = [a for a in active if a.get("strategy_id") != vid]
                existing_ids.discard(vid)
            swapped.append(vid)
            print(f"[P3] SWAP_OUT id={vid} for={sid}", flush=True)

        def_path = Path(defn.get("_path") or (challengers_dir / f"{sid}.json"))
        try:
            rel = str(def_path.relative_to(ROOT))
        except ValueError:
            rel = str(def_path)
        slot = {
            "strategy_id": sid,
            "base_strategy": defn.get("base_strategy"),
            "def_path": rel,
            "adopted_jst": _now().isoformat(),
            "status": "ACTIVE_ARENA",
        }
        active.append(slot)
        existing_ids.add(sid)
        adopted.append(sid)
        defn["status"] = "ACTIVE_ARENA"
        if not dry_run and def_path.exists():
            raw = json.loads(def_path.read_text(encoding="utf-8"))
            raw["status"] = "ACTIVE_ARENA"
            def_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        if not dry_run:
            append_jsonl(
                LIFECYCLE_LEDGER,
                {
                    "ts_jst": _now().isoformat(),
                    "event": "ADOPTED_ARENA",
                    "strategy_id": sid,
                    "base_strategy": defn.get("base_strategy"),
                    "LIVE": LIVE,
                    "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
                },
            )
        print(
            f"[P3] ADOPT id={sid} base={defn.get('base_strategy')} "
            f"slots={len(active)}/{MAX_ARENA_SLOTS}",
            flush=True,
        )

    protected_present = sorted(
        {
            str(a.get("strategy_id"))
            for a in active
            if _is_protected_arena_id(str(a.get("strategy_id") or ""))
        }
    )
    reg["active"] = active[:MAX_ARENA_SLOTS]
    reg["promoted_hold"] = list(reg.get("promoted_hold") or hold)
    if not dry_run:
        save_arena_registry(reg, registry_path)
    print(
        f"[P3] arena_active={len(reg['active'])}/{MAX_ARENA_SLOTS} "
        f"promoted_hold={len(reg.get('promoted_hold') or [])} "
        f"adopted={adopted} swapped={swapped} protected_kept={protected_present}",
        flush=True,
    )
    return {
        "active": reg["active"],
        "promoted_hold": reg.get("promoted_hold") or [],
        "adopted": adopted,
        "swapped": swapped,
    }


# ---------------------------------------------------------------------------
# Phase 4 — Retirement & LIVE-candidate promotion (notify only)
# ---------------------------------------------------------------------------
def compute_challenger_metrics(
    strategy_id: str,
    ledger_path: Path = UNIFIED_LEDGER,
) -> Dict[str, Any]:
    rows = load_ledger_trades(ledger_path, strategies=(strategy_id,))
    rets: List[float] = []
    for r in rows:
        try:
            rets.append(float(r.get("ret_bp") or 0.0))
        except (TypeError, ValueError):
            continue
    n = len(rets)
    net = float(sum(rets)) if rets else 0.0
    pf = float(_profit_factor(rets)) if rets else 0.0
    if math.isinf(pf):
        pf = 99.0
    return {"trades": n, "net_bp": round(net, 4), "pf": round(pf, 4)}


def retire_challenger(
    strategy_id: str,
    metrics: Dict[str, Any],
    *,
    dry_run: bool = False,
    challengers_dir: Path = CHALLENGERS_DIR,
    archived_dir: Path = ARCHIVED_DIR,
    registry_path: Path = ARENA_REGISTRY,
) -> Dict[str, Any]:
    _assert_gov()
    archived_dir.mkdir(parents=True, exist_ok=True)
    src = challengers_dir / f"{strategy_id}.json"
    dst = archived_dir / f"{strategy_id}.json"
    event = {
        "ts_jst": _now().isoformat(),
        "event": "RETIRED",
        "strategy_id": strategy_id,
        "metrics": metrics,
        "LIVE": LIVE,
        "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
    }
    if not dry_run:
        if src.exists():
            raw = json.loads(src.read_text(encoding="utf-8"))
            raw["status"] = "ARCHIVED"
            raw["arena_metrics"] = metrics
            dst.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
            src.unlink(missing_ok=True)
        reg = load_arena_registry(registry_path)
        reg["active"] = [a for a in (reg.get("active") or []) if a.get("strategy_id") != strategy_id]
        # Never delete promoted_hold entries via retire; hold is protected observation set
        save_arena_registry(reg, registry_path)
        append_jsonl(LIFECYCLE_LEDGER, event)
    print(
        f"[P4] RETIRE id={strategy_id} Trades={metrics.get('trades')} "
        f"PF={metrics.get('pf')} Net_bp={metrics.get('net_bp')}",
        flush=True,
    )
    return event


def promote_live_candidate(
    strategy_id: str,
    metrics: Dict[str, Any],
    *,
    dry_run: bool = False,
    send_discord: bool = True,
    challengers_dir: Optional[Path] = None,
    registry_path: Optional[Path] = None,
    release_active_slot: bool = True,
) -> Dict[str, Any]:
    """Mark promotion + move to PROMOTED_HOLD (free active slot). Never sets LIVE=ON."""
    _assert_gov()
    assert LIVE == "OFF"
    assert AUTO_APPLY_LIVE is False
    challengers_dir = challengers_dir or CHALLENGERS_DIR
    registry_path = registry_path or ARENA_REGISTRY
    path = challengers_dir / f"{strategy_id}.json"
    event = {
        "ts_jst": _now().isoformat(),
        "event": "PROMOTED_LIVE_CANDIDATE",
        "strategy_id": strategy_id,
        "metrics": metrics,
        "LIVE": LIVE,
        "WIRE": WIRE,
        "ENFORCE": ENFORCE,
        "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        "note": "explicit_GO_required_for_LIVE",
    }
    if not dry_run and path.exists():
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["status"] = "PROMOTED_LIVE_CANDIDATE"
        raw["arena_metrics"] = metrics
        # Freeze governance in file
        raw["governance_lock"] = {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        }
        path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        append_jsonl(LIFECYCLE_LEDGER, event)

    if send_discord and not dry_run:
        notify_promotion_discord(strategy_id, metrics)

    if release_active_slot and not dry_run:
        move_to_promoted_hold(
            strategy_id,
            metrics,
            dry_run=False,
            registry_path=registry_path,
            challengers_dir=challengers_dir,
        )

    print(
        f"[P4] PROMOTED_LIVE_CANDIDATE id={strategy_id} Trades={metrics.get('trades')} "
        f"PF={metrics.get('pf')} Net_bp={metrics.get('net_bp')} "
        f"LIVE={LIVE} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )
    # Hard assert post-promotion
    assert LIVE == "OFF" and WIRE == "NO" and ENFORCE == 0 and AUTO_APPLY_LIVE is False
    return event


def notify_promotion_discord(strategy_id: str, metrics: Dict[str, Any]) -> int:
    _assert_gov()
    embed = {
        "title": "PROMOTED_LIVE_CANDIDATE (GO required)",
        "color": 0xF1C40F,
        "fields": [
            {"name": "strategy_id", "value": f"`{strategy_id}`", "inline": False},
            {
                "name": "metrics",
                "value": (
                    f"Trades={metrics.get('trades')} | PF={metrics.get('pf')} | "
                    f"Net_bp={metrics.get('net_bp')}"
                ),
                "inline": False,
            },
            {
                "name": "governance",
                "value": (
                    f"LIVE={LIVE} WIRE={WIRE} ENFORCE={ENFORCE} "
                    f"AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}"
                ),
                "inline": False,
            },
            {
                "name": "action",
                "value": "明示 GO 待ちの正式 LIVE 候補。自動実弾化なし。",
                "inline": False,
            },
        ],
        "footer": {"text": "autonomous_strategy_factory · LIVE=OFF"},
    }
    body = json.dumps({"embeds": [embed]}).encode("utf-8")
    req = urllib.request.Request(
        resolve_webhook_url(),
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "AgyStrategyFactory/1.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = int(resp.status)
            print(f"[discord] promotion HTTP {status}", flush=True)
            return status
    except urllib.error.HTTPError as e:
        print(f"[discord] HTTPError {e.code}", flush=True)
        return int(e.code)
    except Exception as e:
        print(f"[discord] ERROR {type(e).__name__}: {e}", flush=True)
        return -1


def phase4_lifecycle(
    *,
    dry_run: bool = False,
    send_discord: bool = True,
    registry_path: Path = ARENA_REGISTRY,
    ledger_path: Path = UNIFIED_LEDGER,
    challengers_dir: Path = CHALLENGERS_DIR,
    archived_dir: Path = ARCHIVED_DIR,
) -> Dict[str, Any]:
    _assert_gov()
    reg = load_arena_registry(registry_path)
    active = list(reg.get("active") or [])
    retired: List[str] = []
    promoted: List[str] = []

    for slot in list(active):
        sid = str(slot.get("strategy_id") or "")
        if not sid:
            continue
        metrics = compute_challenger_metrics(sid, ledger_path=ledger_path)
        trades = int(metrics.get("trades") or 0)
        pf = float(metrics.get("pf") or 0.0)
        net = float(metrics.get("net_bp") or 0.0)
        print(
            f"[P4] eval id={sid} Trades={trades} PF={pf} Net_bp={net}",
            flush=True,
        )

        # Retirement
        if trades >= RETIRE_TRADES_MIN and (net < 0.0 or pf < RETIRE_PF_MAX):
            retire_challenger(
                sid,
                metrics,
                dry_run=dry_run,
                challengers_dir=challengers_dir,
                archived_dir=archived_dir,
                registry_path=registry_path,
            )
            retired.append(sid)
            continue

        # Promotion candidate → PROMOTED_HOLD (frees active slot; defs retained)
        if trades >= PROMOTE_TRADES_MIN and pf >= PROMOTE_PF_MIN and net > PROMOTE_NET_MIN:
            promote_live_candidate(
                sid,
                metrics,
                dry_run=dry_run,
                send_discord=send_discord,
                challengers_dir=challengers_dir,
                registry_path=registry_path,
                release_active_slot=True,
            )
            promoted.append(sid)
            assert LIVE == "OFF" and AUTO_APPLY_LIVE is False

    return {"retired": retired, "promoted": promoted}


# ---------------------------------------------------------------------------
# Full cycle
# ---------------------------------------------------------------------------
def run_factory_cycle(
    *,
    dry_run: bool = False,
    send_discord: bool = True,
    skip_discovery: bool = False,
    challengers_dir: Path = CHALLENGERS_DIR,
    archived_dir: Path = ARCHIVED_DIR,
    registry_path: Path = ARENA_REGISTRY,
    ledger_path: Path = UNIFIED_LEDGER,
) -> Dict[str, Any]:
    _assert_gov()
    print(
        f"[GOVERNANCE] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} "
        f"AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}",
        flush=True,
    )
    if DISABLE_STRATEGY_FACTORY or MAX_ARENA_SLOTS <= 0:
        summary = {
            "ts_jst": _now().isoformat(),
            "skipped": True,
            "reason": (
                "DISABLE_STRATEGY_FACTORY=1"
                if DISABLE_STRATEGY_FACTORY
                else "MAX_ARENA_SLOTS=0"
            ),
            "discovered": [],
            "ready": [],
            "adopted": [],
            "retired": [],
            "promoted": [],
            "max_slots": MAX_ARENA_SLOTS,
            "governance_lock": {
                "WIRE": WIRE,
                "ENFORCE": ENFORCE,
                "LIVE": LIVE,
                "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            },
            "dry_run": dry_run,
        }
        summary["stdout_sha256"] = _sha8(
            json.dumps(summary, sort_keys=True, ensure_ascii=False)
        )
        print(
            f"[FACTORY] SKIPPED reason={summary['reason']} "
            f"max_slots={MAX_ARENA_SLOTS} SHA256={summary['stdout_sha256']}",
            flush=True,
        )
        return summary
    reconcile_promoted_hold(
        dry_run=dry_run,
        registry_path=registry_path,
        challengers_dir=challengers_dir,
    )
    discovered: List[Dict[str, Any]] = []
    if not skip_discovery:
        reg = load_arena_registry(registry_path)
        free = MAX_ARENA_SLOTS - len(reg.get("active") or [])
        pending = sorted(challengers_dir.glob("CH_*.json")) if challengers_dir.exists() else []
        pending_defs: List[Dict[str, Any]] = []
        for p in pending:
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue
            if d.get("status") in ("DISCOVERED", "REJECTED_GATE"):
                d["_path"] = str(p)
                pending_defs.append(d)
        if free <= 0:
            print("[P1] SKIP arena_full", flush=True)
        elif pending_defs:
            print(f"[P1] REUSE_PENDING n={len(pending_defs[:free])}", flush=True)
            discovered = pending_defs[:free]
        else:
            discovered = phase1_discovery(dry_run=dry_run, out_dir=challengers_dir)[:free]

    ready = phase2_validate(discovered, dry_run=dry_run) if discovered else []
    adopt = phase3_adopt(
        ready,
        dry_run=dry_run,
        registry_path=registry_path,
        ledger_path=ledger_path,
        challengers_dir=challengers_dir,
        archived_dir=archived_dir,
    )
    life = phase4_lifecycle(
        dry_run=dry_run,
        send_discord=send_discord,
        registry_path=registry_path,
        ledger_path=ledger_path,
        challengers_dir=challengers_dir,
        archived_dir=archived_dir,
    )

    summary = {
        "ts_jst": _now().isoformat(),
        "discovered": [d.get("strategy_id") for d in discovered],
        "ready": [d.get("strategy_id") for d in ready],
        "adopted": adopt.get("adopted"),
        "retired": life.get("retired"),
        "promoted": life.get("promoted"),
        "governance_lock": {
            "WIRE": WIRE,
            "ENFORCE": ENFORCE,
            "LIVE": LIVE,
            "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
        },
        "dry_run": dry_run,
    }
    summary["stdout_sha256"] = _sha8(json.dumps(summary, sort_keys=True, ensure_ascii=False))
    print(
        f"[RESULT] discovered={len(summary['discovered'])} ready={len(summary['ready'])} "
        f"adopted={len(summary['adopted'] or [])} retired={len(summary['retired'] or [])} "
        f"promoted={len(summary['promoted'] or [])} SHA256={summary['stdout_sha256']} "
        f"LIVE={LIVE}",
        flush=True,
    )
    return summary


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Autonomous strategy factory")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-discord", action="store_true")
    ap.add_argument("--skip-discovery", action="store_true")
    args = ap.parse_args(argv)
    _assert_gov()
    run_factory_cycle(
        dry_run=bool(args.dry_run),
        send_discord=not args.no_discord,
        skip_discovery=bool(args.skip_discovery),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
