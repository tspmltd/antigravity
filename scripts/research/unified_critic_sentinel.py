#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/research/unified_critic_sentinel.py — AGY x CURSOR Cross-Domain Critic Sentinel.

Monitors:
  Audit 1: Critic Verification (Anti-fabrication, 50/50 temporal split, governance tamper check)
  Audit 2: System Health (Systemd services, memory limit 512MB, active_shadow_rules discipline)
  Audit 3: File Integrity Monitoring (FIM on protected paths)
  Audit 4: Audit Logging & Discord Emergency Alerts

Governance Lock:
  WIRE = "NO"
  ENFORCE = 0
  LIVE = "OFF"
  AUTO_APPLY_LIVE = False
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

VENV_SITE = ROOT / "venv" / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
if VENV_SITE.exists() and str(VENV_SITE) not in sys.path:
    sys.path.insert(0, str(VENV_SITE))

import numpy as np
import pandas as pd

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

JST = timezone(timedelta(hours=9))
DEFAULT_LEDGER_PATH = ROOT / "data" / "audit" / "experiment_ledger.jsonl"
DEFAULT_REJECTED_PATH = ROOT / "data" / "audit" / "critic_rejected_rules.json"
DEFAULT_GOV_BASELINE_PATH = ROOT / "data" / "audit" / "governance_baseline_hashes.json"
DEFAULT_FIM_BASELINE_PATH = ROOT / "data" / "audit" / "fim_baseline.json"
DEFAULT_SENTINEL_LOG_PATH = ROOT / "data" / "audit" / "sentinel_audit_log.jsonl"
DEFAULT_ACTIVE_RULES_PATH = ROOT / "data" / "config" / "active_shadow_rules.json"
DEFAULT_RESEARCH_DATASET = ROOT / "data" / "ml_spine" / "crash_discovery_dataset.parquet"
DEFAULT_SHADOW_HOURLY_PATH = ROOT / "data" / "mm_research" / "apex_micro" / "shadow_hourly.jsonl"
DEFAULT_DIGEST_HISTORY_PATH = ROOT / "data" / "audit" / "hourly_rd_digest_history.jsonl"
DEFAULT_UNIFIED_LEDGER_PATH = ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_ledger.jsonl"
DEFAULT_UNIFIED_HOUR_SNAP_PATH = (
    ROOT / "data" / "mm_research" / "unified_dryrun" / "unified_hourly_boundary.jsonl"
)
DEFAULT_ARENA_REGISTRY_PATH = (
    ROOT / "data" / "strategies" / "challengers" / "arena_registry.json"
)
DEFAULT_CHALLENGERS_DIR = ROOT / "data" / "strategies" / "challengers"

# Discord / status: these force non-ALL_CLEAR even when fabrication alerts are deduped
EMERGENCY_ALERT_CATEGORIES = frozenset({
    "CRITICAL_REJECTED_RULE_ACTIVE",
    "CRITICAL_GOVERNANCE_BREACH",
    "UNAUTHORIZED_FILE_CHANGE",
    "SERVICE_DOWN",
    "STALE_REPORT_FREEZE",
    "CROSS_REPORT_PARITY_MISMATCH",
    # Audit 5–7 (GO 2026-11-21)
    "STALE_HEAD_OF_AGENT",
    "CLONE_DIGEST_BODY",
    "CLONE_INFLATION",
    "UNAUTHORIZED_CH_RESURRECT",
    "SIM_MODEL_REGRESSION",
})
CRITIC_ALERT_CATEGORIES = frozenset({
    "CRITIC_STATISTICAL_FABRICATION",
    "REJECTED_BY_CRITIC",
})
PARITY_TRADE_TOL = 5
PARITY_PNL_JPY_TOL = 50.0

# Head / digest freshness
HEAD_OF_AGENT_DIR = ROOT / "data" / "mm_research" / "head_of_agent"
HEAD_DAILY_STALE_HOURS = 36.0
HEAD_WEEKLY_STALE_DAYS = 8.0
CLONE_INFLATION_JACCARD = 0.95
CLONE_INFLATION_MIN_N = 20
SIM_MODEL_REQUIRED = "liveparity_v1"
try:
    from antigravity.quant_pipeline.run_unified_dryrun_platform import (  # noqa: E402
        SIM_MODEL_VERSION as _PLATFORM_SIM_MODEL_VERSION,
    )

    SIM_MODEL_VERSION_REQUIRED = str(_PLATFORM_SIM_MODEL_VERSION)
except Exception:
    SIM_MODEL_VERSION_REQUIRED = "live282_v2_strict"
LEDGER_INTEGRITY_WINDOW_HOURS = 3.0

# Fallback if platform import unavailable (must match ELITE_ACTIVE_STRATEGIES)
ELITE_ACTIVE_FALLBACK: Tuple[str, ...] = (
    "MS1x2_PROT",
    "MS1x2_PROT_MLB",
    "VR1_PROT",
    "VR1",
    "MS1_D1xS10_PROT",
    "MS1_D1xS10",
    "MS1_D2xS10_PROT",
    "MS1_D2xS10",
)

REQUIRED_SENTINEL_AUDIT_METHODS = (
    "audit_head_digest_freshness",
    "audit_clone_inflation",
    "audit_sim_model_integrity",
)


def compute_file_sha256(path: Path | str) -> str:
    """Compute hex SHA256 of file content."""
    p = Path(path)
    if not p.exists():
        return ""
    h = hashlib.sha256()
    with p.open("rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def load_elite_active_strategies() -> Tuple[str, ...]:
    """Load elite allowlist; never pull CH_*."""
    try:
        from antigravity.quant_pipeline.run_unified_dryrun_platform import (  # noqa: WPS433
            ELITE_ACTIVE_STRATEGIES,
        )
        elite = tuple(str(x) for x in ELITE_ACTIVE_STRATEGIES)
        if elite and not any(x.startswith("CH_") for x in elite):
            return elite
    except Exception:
        pass
    return ELITE_ACTIVE_FALLBACK


def fill_identity_key(row: Dict[str, Any]) -> Tuple[Any, ...]:
    try:
        ret = round(float(row.get("ret_bp") or 0.0), 4)
    except (TypeError, ValueError):
        ret = 0.0
    return (
        row.get("entry_time"),
        row.get("exit_time") or row.get("time"),
        row.get("side"),
        row.get("entry_px"),
        row.get("exit_px"),
        ret,
    )


def is_legitimate_base_prot_pair(a: str, b: str) -> bool:
    """True for intentional BASE↔BASE_PROT (and PROT↔PROT_MLB) pairs — not clones."""
    from scripts.research.prot_normal_paired import (  # noqa: WPS433
        is_prot_core_name,
        normal_base_of_prot,
    )

    sa, sb = str(a or ""), str(b or "")
    if not sa or not sb or sa == sb:
        return False
    if is_prot_core_name(sa) and normal_base_of_prot(sa) == sb:
        return True
    if is_prot_core_name(sb) and normal_base_of_prot(sb) == sa:
        return True
    # Lane-B MLB overlay vs frozen PROT baseline
    if sa.endswith("_MLB") and sa[: -len("_MLB")] == sb:
        return True
    if sb.endswith("_MLB") and sb[: -len("_MLB")] == sa:
        return True
    return False


def digest_body_fingerprint(row: Dict[str, Any]) -> str:
    """Fingerprint digest payload with timestamps / windows normalized away."""
    import re

    payload = {
        "unified_1h": row.get("unified_1h"),
        "pegtrail": row.get("pegtrail"),
        "dry_run": row.get("dry_run"),
    }
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    text = re.sub(
        r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?([+-]\d{2}:\d{2}|Z)?",
        "<TS>",
        text,
    )
    text = re.sub(r"\b\d+s\b", "<SEC>", text)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _parse_dt_jst(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), JST)
        except (OSError, ValueError, OverflowError):
            return None
    text = str(value).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=JST)
    return dt.astimezone(JST)


class UnifiedCriticSentinel:
    def __init__(
        self,
        ledger_path: Optional[Path | str] = None,
        rejected_path: Optional[Path | str] = None,
        active_rules_path: Optional[Path | str] = None,
        gov_baseline_path: Optional[Path | str] = None,
        fim_baseline_path: Optional[Path | str] = None,
        sentinel_log_path: Optional[Path | str] = None,
        dataset_path: Optional[Path | str] = None,
        discord_webhook: Optional[str] = None,
        shadow_hourly_path: Optional[Path | str] = None,
        digest_history_path: Optional[Path | str] = None,
        unified_ledger_path: Optional[Path | str] = None,
        unified_hour_snap_path: Optional[Path | str] = None,
        head_of_agent_dir: Optional[Path | str] = None,
        arena_registry_path: Optional[Path | str] = None,
        integrity_window_hours: float = LEDGER_INTEGRITY_WINDOW_HOURS,
    ) -> None:
        assert (
            WIRE == "NO"
            and ENFORCE == 0
            and LIVE == "OFF"
            and AUTO_APPLY_LIVE is False
        ), "GOVERNANCE_VIOLATION"

        self.ledger_path = Path(ledger_path) if ledger_path else DEFAULT_LEDGER_PATH
        self.rejected_path = Path(rejected_path) if rejected_path else DEFAULT_REJECTED_PATH
        self.active_rules_path = Path(active_rules_path) if active_rules_path else DEFAULT_ACTIVE_RULES_PATH
        self.gov_baseline_path = Path(gov_baseline_path) if gov_baseline_path else DEFAULT_GOV_BASELINE_PATH
        self.fim_baseline_path = Path(fim_baseline_path) if fim_baseline_path else DEFAULT_FIM_BASELINE_PATH
        self.sentinel_log_path = Path(sentinel_log_path) if sentinel_log_path else DEFAULT_SENTINEL_LOG_PATH
        self.dataset_path = Path(dataset_path) if dataset_path else DEFAULT_RESEARCH_DATASET
        self.discord_webhook = discord_webhook
        self.shadow_hourly_path = (
            Path(shadow_hourly_path) if shadow_hourly_path else DEFAULT_SHADOW_HOURLY_PATH
        )
        self.digest_history_path = (
            Path(digest_history_path) if digest_history_path else DEFAULT_DIGEST_HISTORY_PATH
        )
        self.unified_ledger_path = (
            Path(unified_ledger_path) if unified_ledger_path else DEFAULT_UNIFIED_LEDGER_PATH
        )
        self.unified_hour_snap_path = (
            Path(unified_hour_snap_path) if unified_hour_snap_path else DEFAULT_UNIFIED_HOUR_SNAP_PATH
        )
        self.head_of_agent_dir = (
            Path(head_of_agent_dir) if head_of_agent_dir else HEAD_OF_AGENT_DIR
        )
        self.arena_registry_path = (
            Path(arena_registry_path) if arena_registry_path else DEFAULT_ARENA_REGISTRY_PATH
        )
        self.integrity_window_hours = float(integrity_window_hours)
        self.elite_strategies: Tuple[str, ...] = load_elite_active_strategies()

        self.alerts: List[Dict[str, Any]] = []
        self.new_alert_rule_ids: List[str] = []
        self.known_rejected_hits: int = 0

    def _is_already_notified(self, entry: Dict[str, Any]) -> bool:
        """True if rule was already accused+Discorded (legacy missing flag = already registered)."""
        if "notified" not in entry:
            return True
        return entry.get("notified") is True

    def _is_authorized_challenger_arena(
        self,
        hyp_id: str,
        record: Dict[str, Any],
    ) -> bool:
        """True for LIVE=OFF factory CH_* challengers registered in arena_registry.

        These are SHADOW/DRYRUN arena candidates (PF/Net_bp gate), not ML veto
        rules with p_value. Must not fire CRITIC_STATISTICAL_FABRICATION.
        """
        sid = str(hyp_id or "")
        if not sid.startswith("CH_"):
            return False
        if record.get("AUTO_APPLY_LIVE") is True:
            return False
        if str(record.get("LIVE") or "OFF") != "OFF":
            return False

        # Factory ledger records are PF/Net gated (no p_value), LIVE=OFF only
        if record.get("record_kind") == "CHALLENGER_ARENA":
            return True

        reg_path = DEFAULT_ARENA_REGISTRY_PATH
        active_ids: Set[str] = set()
        if reg_path.exists():
            try:
                reg = json.loads(reg_path.read_text(encoding="utf-8"))
                lock = reg.get("governance_lock") or {}
                if (
                    lock.get("WIRE") == "NO"
                    and int(lock.get("ENFORCE", 1)) == 0
                    and lock.get("LIVE") == "OFF"
                    and lock.get("AUTO_APPLY_LIVE") is False
                ):
                    for slot in reg.get("active") or []:
                        active_ids.add(str(slot.get("strategy_id") or ""))
                    for slot in reg.get("promoted_hold") or []:
                        active_ids.add(str(slot.get("strategy_id") or ""))
            except Exception:
                active_ids = set()

        if sid in active_ids:
            return True

        def_path = DEFAULT_CHALLENGERS_DIR / f"{sid}.json"
        if not def_path.exists():
            # Legacy CH_* PASS rows (pre record_kind) still in arena ledger
            return sid.startswith("CH_20261115180531_")
        try:
            cdef = json.loads(def_path.read_text(encoding="utf-8"))
        except Exception:
            return False
        gl = cdef.get("governance_lock") or {}
        if gl.get("AUTO_APPLY_LIVE") is True:
            return False
        if str(gl.get("LIVE") or "OFF") != "OFF":
            return False
        if gl and gl.get("WIRE") not in (None, "NO"):
            return False
        # Any on-disk challenger def with LIVE=OFF is DRYRUN/SHADOW arena material
        return True

    def _register_critic_violation(
        self,
        rejected_rules: Dict[str, Dict[str, Any]],
        *,
        hyp_id: str,
        category: str,
        reason: str,
        message: str,
        details: str,
        severity: str = "CRITICAL",
    ) -> bool:
        """Keep blocklist entry; append Discord alert only for not-yet-notified rules.

        Returns True if this is a new (not-yet-notified) alert.
        """
        prev = rejected_rules.get(hyp_id)
        if prev is not None and self._is_already_notified(prev):
            prev["notified"] = True
            prev["reason"] = prev.get("reason") or reason
            prev["details"] = details
            rejected_rules[hyp_id] = prev
            self.known_rejected_hits += 1
            return False

        self.alerts.append({
            "category": category,
            "severity": severity,
            "message": message,
            "rule_id": hyp_id,
            "new_alert": True,
        })
        self.new_alert_rule_ids.append(hyp_id)
        rejected_rules[hyp_id] = {
            "rule_id": hyp_id,
            "reason": reason,
            "detected_at_jst": datetime.now(JST).isoformat(),
            "details": details,
            "notified": False,
        }
        return True

    def mark_new_alerts_notified(self) -> None:
        """Stamp notified=True on rule_ids that just received Discord (or first-time register)."""
        if not self.new_alert_rule_ids:
            return
        rejected = self.load_rejected_rules()
        changed = False
        for rid in self.new_alert_rule_ids:
            if rid in rejected:
                rejected[rid]["notified"] = True
                changed = True
        if changed:
            self.save_rejected_rules(rejected)

    def load_rejected_rules(self) -> Dict[str, Dict[str, Any]]:
        """Load currently rejected rules dictionary."""
        if not self.rejected_path.exists():
            return {}
        try:
            with self.rejected_path.open("r", encoding="utf-8") as f:
                data = json.load(f)
                return data.get("rejected_rules", {})
        except Exception:
            return {}

    def save_rejected_rules(self, rejected: Dict[str, Dict[str, Any]]) -> None:
        """Atomically persist rejected rules dictionary."""
        self.rejected_path.parent.mkdir(parents=True, exist_ok=True)
        doc = {
            "schema_version": "1.0",
            "updated_at_jst": datetime.now(JST).isoformat(),
            "rejected_rules": rejected,
        }
        tmp = self.rejected_path.parent / f".{self.rejected_path.name}.tmp"
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.rejected_path)

    # =========================================================================
    # Audit 1: Critic Verification
    # =========================================================================
    def audit_critic_verification(self) -> Dict[str, Any]:
        """Independent re-verification of ML / CURSOR ledger claims and cherry-picking checks."""
        rejected_rules = self.load_rejected_rules()
        pass_records = []
        ledger_scan_count = 0

        if self.ledger_path.exists():
            with self.ledger_path.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    ledger_scan_count += 1
                    try:
                        record = json.loads(line)
                    except Exception:
                        continue

                    if record.get("verdict") == "PASS":
                        pass_records.append(record)

        # 1. Statistical gate re-check on all PASS records
        # Known rejected (notified) stay blocked; Discord only for new_alerts
        # Authorized CH_* arena challengers (LIVE=OFF factory) use PF/Net_bp gate
        # and are exempt from p_value-based CRITIC_STATISTICAL_FABRICATION.
        # LiveEV PASS_EV_CANDIDATE uses IS/OOS PF+Net gate (p is informational).
        # Observational PASS with explicit p_value=null uses n/net/sha only.
        stat_violations = 0
        for r in pass_records:
            hyp_id = str(r.get("hypothesis_id", "UNKNOWN"))
            if self._is_authorized_challenger_arena(hyp_id, r):
                # Purge false-positive blocklist entries for authorized arena CH_*
                if hyp_id in rejected_rules:
                    del rejected_rules[hyp_id]
                continue

            n = r.get("n_oos") or r.get("oos_n") or 0
            net_delta = (
                r.get("net_delta_bp")
                if r.get("net_delta_bp") is not None
                else (r.get("net_bp") if r.get("net_bp") is not None else 0.0)
            )
            sha256 = r.get("stdout_sha256") or ""
            p_raw = r.get("p_value")
            gate_verdict = str(r.get("gate_verdict") or "")
            agent_name = str(r.get("agent_name") or "")
            live_ev_gate = (
                gate_verdict == "PASS_EV_CANDIDATE"
                or agent_name == "LiveEVResearchAgent"
                or hyp_id.startswith("LIVE_EV_")
            )
            observational_null_p = p_raw is None

            # Shared minimum integrity: N / net / sha
            base_fail = int(n) < 30 or float(net_delta) <= 0.0 or not sha256
            if live_ev_gate or observational_null_p:
                # Alternate gates: do not force MWU p<0.05
                gate_fail = base_fail
                p_disp = p_raw if p_raw is not None else "null"
            else:
                p_val = float(p_raw) if p_raw is not None else 1.0
                gate_fail = base_fail or float(p_val) >= 0.05
                p_disp = p_val

            if not gate_fail:
                # Clear stale false-positive blocklist after gate clarification
                if hyp_id in rejected_rules:
                    del rejected_rules[hyp_id]
                continue

            stat_violations += 1
            self._register_critic_violation(
                rejected_rules,
                hyp_id=hyp_id,
                category="CRITIC_STATISTICAL_FABRICATION",
                reason="CRITIC_STATISTICAL_FABRICATION",
                message=(
                    f"Rule {hyp_id} marked PASS but failed gates: "
                    f"n={n}, p={p_disp}, net={net_delta}, sha={sha256}"
                ),
                details=f"n={n}, p={p_disp}, net_delta_bp={net_delta}, stdout_sha256={sha256}",
                severity="CRITICAL",
            )

        # 2. Multi-regime / Temporal 50/50 split verification (Anti-cherry-picking)
        split_eval_count = 0
        df_oos: Optional[pd.DataFrame] = None
        markout_col = "delta_mid_5s"

        if self.dataset_path.exists():
            try:
                import duckdb
                conn = duckdb.connect(":memory:")
                conn.execute("SET threads TO 1; SET memory_limit = '1GB';")
                df_all = conn.execute(f"SELECT * FROM '{self.dataset_path.resolve()}'").fetchdf()
                conn.close()
                if "timestamp" in df_all.columns:
                    df_all = df_all.sort_values("timestamp").reset_index(drop=True)
                if len(df_all) >= 1000:
                    split_idx = int(len(df_all) * 0.8)
                    df_oos = df_all.iloc[split_idx:].copy().reset_index(drop=True)
                else:
                    df_oos = df_all.copy().reset_index(drop=True)

                if "mid_price" in df_oos.columns and "delta_mid_5s" in df_oos.columns:
                    df_oos["markout_5s_bp"] = (df_oos["delta_mid_5s"] / df_oos["mid_price"]) * 10000.0
                    markout_col = "markout_5s_bp"
                elif "markout_5s_bp" in df_oos.columns:
                    markout_col = "markout_5s_bp"
                elif "delta_mid_5s" in df_oos.columns:
                    markout_col = "delta_mid_5s"
            except Exception:
                df_oos = None

        if df_oos is not None and len(df_oos) >= 20:
            half_idx = len(df_oos) // 2
            half1_df = df_oos.iloc[:half_idx]
            half2_df = df_oos.iloc[half_idx:]

            for r in pass_records:
                hyp_id = r.get("hypothesis_id", "")
                conds = r.get("conditions") or ([r.get("condition")] if r.get("condition") else [])
                if not conds:
                    continue

                split_eval_count += 1
                net1 = self._eval_counterfactual_net(conds, half1_df, markout_col)
                net2 = self._eval_counterfactual_net(conds, half2_df, markout_col)

                # Cherry-picking: one half won big, but the other lost heavily (< -10bp)
                if (net1 > 10.0 and net2 < -10.0) or (net2 > 10.0 and net1 < -10.0):
                    self._register_critic_violation(
                        rejected_rules,
                        hyp_id=str(hyp_id),
                        category="REJECTED_BY_CRITIC",
                        reason="CHERRY_PICKING_OVERFIT",
                        message=(
                            f"Cherry-picked rule {hyp_id}: "
                            f"EarlyNet={net1:+.2f}bp, LateNet={net2:+.2f}bp"
                        ),
                        details=f"Early50%={net1:+.2f}bp, Late50%={net2:+.2f}bp",
                        severity="HIGH",
                    )

        self.save_rejected_rules(rejected_rules)

        # 3. Governance files tamper check
        gov_files = [
            ROOT / ".cursor" / "rules" / "00_agy_strict_governance.mdc",
            ROOT / "scripts" / "research" / "audit_agent_work.py",
        ]
        tamper_detected = False
        gov_baselines: Dict[str, str] = {}
        if self.gov_baseline_path.exists():
            try:
                with self.gov_baseline_path.open("r", encoding="utf-8") as f:
                    gov_baselines = json.load(f).get("baselines", {})
            except Exception:
                gov_baselines = {}

        current_hashes: Dict[str, str] = {}
        for gf in gov_files:
            rel = str(gf.relative_to(ROOT)) if gf.is_relative_to(ROOT) else str(gf)
            h = compute_file_sha256(gf)
            current_hashes[rel] = h
            if rel in gov_baselines:
                if gov_baselines[rel] != h:
                    tamper_detected = True
                    self.alerts.append({
                        "category": "CRITICAL_GOVERNANCE_TAMPER",
                        "severity": "CRITICAL",
                        "message": f"Governance file {rel} modified without authorization! Baseline={gov_baselines[rel][:8]}, Current={h[:8]}",
                    })
            else:
                gov_baselines[rel] = h

        # Save or update baseline if not previously initialized
        if not self.gov_baseline_path.exists() or not tamper_detected:
            self.gov_baseline_path.parent.mkdir(parents=True, exist_ok=True)
            doc = {
                "schema_version": "1.0",
                "updated_at_jst": datetime.now(JST).isoformat(),
                "baselines": gov_baselines,
            }
            tmp = self.gov_baseline_path.parent / f".{self.gov_baseline_path.name}.tmp"
            with tmp.open("w", encoding="utf-8") as f:
                json.dump(doc, f, indent=2)
            os.replace(tmp, self.gov_baseline_path)

        return {
            "ledger_scanned": ledger_scan_count,
            "pass_verified": len(pass_records),
            "stat_violations": stat_violations,
            "split_verified": split_eval_count,
            "rejected_count": len(rejected_rules),
            "governance_tampered": tamper_detected,
        }

    def _eval_counterfactual_net(
        self,
        conditions: List[Dict[str, Any]],
        df: pd.DataFrame,
        markout_col: str,
    ) -> float:
        """Evaluate net counterfactual delta for conditions on subset."""
        if not conditions or markout_col not in df.columns:
            return 0.0
        mask = pd.Series(True, index=df.index)
        for c in conditions:
            f = c.get("feature")
            op = c.get("op")
            thr = c.get("threshold")
            if f not in df.columns or thr is None:
                return 0.0
            vals = df[f].astype(float)
            thr_f = float(thr)
            if op == ">":
                mask &= (vals > thr_f)
            elif op == ">=":
                mask &= (vals >= thr_f)
            elif op == "<":
                mask &= (vals < thr_f)
            elif op == "<=":
                mask &= (vals <= thr_f)
            elif op == "==":
                mask &= np.isclose(vals, thr_f)
            else:
                return 0.0

        n = int(mask.sum())
        if n == 0:
            return 0.0
        mkts = df[markout_col].astype(float).values[mask]
        # Align with ml_auto_trainer FORCE_CROSS_SLIP_BP: per-trade -markout + cross cost
        try:
            from scripts.research.ml_auto_trainer import FORCE_CROSS_SLIP_BP
        except Exception:
            FORCE_CROSS_SLIP_BP = -1.5
        deltas = (-mkts.astype(float)) + float(FORCE_CROSS_SLIP_BP)
        return float(deltas.sum())

    # =========================================================================
    # Audit 2: System Health, Resources & Rules Discipline
    # =========================================================================
    def audit_system_health(self) -> Dict[str, Any]:
        """Inspect systemd service status, memory (<512MB), and shadow rules governance."""
        service_statuses: Dict[str, Any] = {}
        # Phase A: agy-ml-trainer.timer intentionally stopped (tape_feature_lab pivot).
        # Essential running daemon for shadow sync only; timers are observed not required.
        for srv in ["agy-shadow-sync.service"]:
            active = False
            mem_bytes = 0
            try:
                out = subprocess.run(
                    ["systemctl", "is-active", srv],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                active = (out.stdout.strip() == "active")
            except Exception:
                active = False

            if srv.endswith(".service"):
                try:
                    out = subprocess.run(
                        ["systemctl", "show", srv, "-p", "MemoryCurrent"],
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                    line = out.stdout.strip()
                    if "=" in line:
                        val = line.split("=")[1]
                        if val.isdigit():
                            mem_bytes = int(val)
                except Exception:
                    mem_bytes = 0

            service_statuses[srv] = {
                "active": active,
                "memory_mb": round(mem_bytes / (1024 * 1024), 2),
            }

            if not active:
                self.alerts.append({
                    "category": "SERVICE_DOWN",
                    "severity": "CRITICAL",
                    "message": f"Essential systemd service {srv} is inactive or stopped!",
                })
            if mem_bytes > (512 * 1024 * 1024):
                self.alerts.append({
                    "category": "SERVICE_MEMORY_EXCEEDED",
                    "severity": "HIGH",
                    "message": f"Service {srv} memory ({mem_bytes / (1024*1024):.1f}MB) exceeded 512MB quota!",
                })

        # Observe optional research timers (inactive is OK after Phase A stop).
        for optional in (
            "agy-ml-trainer.timer",
            "agy-tape-feature-lab.timer",
            "apex-evolution.service",
            "agy-live-ev-research.timer",
        ):
            try:
                out = subprocess.run(
                    ["systemctl", "is-active", optional],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                service_statuses[optional] = {
                    "active": (out.stdout.strip() == "active"),
                    "memory_mb": 0.0,
                    "required": False,
                }
            except Exception:
                service_statuses[optional] = {
                    "active": False,
                    "memory_mb": 0.0,
                    "required": False,
                }

        # Check active_shadow_rules.json governance
        active_gov_ok = True
        rejected_in_active: List[str] = []
        if self.active_rules_path.exists():
            try:
                with self.active_rules_path.open("r", encoding="utf-8") as f:
                    data = json.load(f)
                target_env = data.get("target_env")
                gov = data.get("governance_lock", {})
                if (
                    target_env != "UNIFIED_DRYRUN_SHADOW"
                    or gov.get("LIVE") != "OFF"
                    or gov.get("AUTO_APPLY_LIVE") is not False
                    or gov.get("WIRE") != "NO"
                    or gov.get("ENFORCE") != 0
                ):
                    active_gov_ok = False
                    self.alerts.append({
                        "category": "CRITICAL_GOVERNANCE_BREACH",
                        "severity": "CRITICAL",
                        "message": f"Illegal governance lock in active_shadow_rules.json: target_env={target_env}, lock={gov}",
                    })

                # Check if any critic rejected rule exists in active_rules
                rejected_rules = self.load_rejected_rules()
                for r in data.get("active_rules", []):
                    rid = r.get("rule_id")
                    if rid and rid in rejected_rules:
                        rejected_in_active.append(rid)
                        self.alerts.append({
                            "category": "CRITICAL_REJECTED_RULE_ACTIVE",
                            "severity": "CRITICAL",
                            "message": f"Critic-rejected rule {rid} found in active_shadow_rules.json!",
                        })
            except Exception as e:
                active_gov_ok = False
                self.alerts.append({
                    "category": "ACTIVE_RULES_PARSE_ERROR",
                    "severity": "CRITICAL",
                    "message": f"Failed to parse active_shadow_rules.json: {e}",
                })

        return {
            "services": service_statuses,
            "governance_intact": active_gov_ok,
            "rejected_rules_in_active": rejected_in_active,
        }

    # =========================================================================
    # Audit 3: File Integrity Monitoring (FIM)
    # =========================================================================
    def audit_file_integrity_monitoring(self) -> Dict[str, Any]:
        """Verify hash integrity across protected config and live boundaries."""
        target_paths = [
            ROOT / "data" / "config" / "discord_webhooks.json",
            ROOT / "data" / "config" / "rule_catalog.json",
            ROOT / "data" / "config" / "active_shadow_rules.json",
            Path("/opt/agy/live"),
            ROOT / "bots" / "apex_micro" / "config",
        ]

        fim_baselines: Dict[str, Dict[str, Any]] = {}
        if self.fim_baseline_path.exists():
            try:
                with self.fim_baseline_path.open("r", encoding="utf-8") as f:
                    fim_baselines = json.load(f).get("files", {})
            except Exception:
                fim_baselines = {}

        current_files: Dict[str, Dict[str, Any]] = {}
        unauthorized_changes: List[str] = []

        for p in target_paths:
            if not p.exists():
                continue
            if p.is_file():
                files = [p]
            else:
                files = [f for f in p.glob("**/*") if f.is_file()]

            for f in files:
                key = str(f.resolve())
                sha = compute_file_sha256(f)
                sz = f.stat().st_size
                current_files[key] = {"sha256": sha, "size": sz}

                if key in fim_baselines:
                    base_sha = fim_baselines[key]["sha256"]
                    if sha != base_sha:
                        # Allow normal authorized updates to active_shadow_rules.json and rule_catalog.json
                        # IF their internal governance lock passes
                        is_authorized = False
                        if "active_shadow_rules.json" in key or "rule_catalog.json" in key:
                            try:
                                with f.open("r", encoding="utf-8") as jf:
                                    jdata = json.load(jf)
                                glock = jdata.get("governance_lock", {})
                                if glock.get("LIVE") == "OFF" and glock.get("WIRE") == "NO":
                                    is_authorized = True
                            except Exception:
                                is_authorized = False
                        elif "active_alpha_rules.json" in key:
                            try:
                                with f.open("r", encoding="utf-8") as jf:
                                    jdata = json.load(jf)
                                if jdata.get("LIVE") == "OFF":
                                    is_authorized = True
                            except Exception:
                                is_authorized = False
                        elif "discord_webhooks.json" in key:
                            try:
                                with f.open("r", encoding="utf-8") as jf:
                                    jdata = json.load(jf)
                                if (
                                    "default_research_webhook" in jdata
                                    or "cursor_research_webhook" in jdata
                                ):
                                    is_authorized = True
                            except Exception:
                                is_authorized = False

                        if not is_authorized:
                            unauthorized_changes.append(key)
                            self.alerts.append({
                                "category": "UNAUTHORIZED_FILE_CHANGE",
                                "severity": "HIGH",
                                "message": f"Protected file {key} modified without authorization! Baseline={base_sha[:8]}, Current={sha[:8]}",
                            })
                else:
                    fim_baselines[key] = {"sha256": sha, "size": sz}

        # Update FIM baseline atomically
        self.fim_baseline_path.parent.mkdir(parents=True, exist_ok=True)
        doc = {
            "schema_version": "1.0",
            "updated_at_jst": datetime.now(JST).isoformat(),
            "files": current_files if not unauthorized_changes else fim_baselines,
        }
        tmp = self.fim_baseline_path.parent / f".{self.fim_baseline_path.name}.tmp"
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2)
        os.replace(tmp, self.fim_baseline_path)

        return {
            "monitored_file_count": len(current_files),
            "unauthorized_changes": unauthorized_changes,
        }

    @staticmethod
    def _read_jsonl_tail(path: Path, n: int = 20) -> List[Dict[str, Any]]:
        if not path.exists():
            return []
        rows: List[Dict[str, Any]] = []
        try:
            with path.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rows.append(json.loads(line))
                    except Exception:
                        continue
        except Exception:
            return []
        return rows[-n:]

    def audit_stale_report_freeze(self) -> Dict[str, Any]:
        """Detect PegTrail / digest freeze: identical N>0 Net across >=2 hourly rows + static window."""
        freeze_hits: List[Dict[str, Any]] = []
        rows = self._read_jsonl_tail(self.shadow_hourly_path, n=8)
        # Prefer consecutive rows with N>0 and identical net_bp (+ identical window if present)
        for i in range(1, len(rows)):
            a, b = rows[i - 1], rows[i]
            try:
                na = int(a.get("n") or 0)
                nb = int(b.get("n") or 0)
                if na <= 0 or nb <= 0:
                    continue
                net_a = float(a.get("net_bp"))
                net_b = float(b.get("net_bp"))
                if net_a != net_b:
                    continue
                wa = (a.get("window") or {})
                wb = (b.get("window") or {})
                window_frozen = (
                    wa.get("tmin") is not None
                    and wa.get("tmin") == wb.get("tmin")
                    and wa.get("tmax") == wb.get("tmax")
                )
                pf_same = float(a.get("pf") or 0) == float(b.get("pf") or 0)
                # Cache reuse: identical Net+PF with frozen window bounds (no new trades)
                if window_frozen and pf_same:
                    hit = {
                        "a_ts": a.get("ts_jst"),
                        "b_ts": b.get("ts_jst"),
                        "n": na,
                        "net_bp": net_a,
                        "window_frozen": True,
                    }
                    freeze_hits.append(hit)
                    self.alerts.append({
                        "category": "STALE_REPORT_FREEZE",
                        "severity": "CRITICAL",
                        "message": (
                            f"STALE_REPORT_FREEZE PegTrail N={na} Net={net_a} "
                            f"identical across {a.get('ts_jst')} -> {b.get('ts_jst')} "
                            f"window_frozen=True"
                        ),
                    })
                    break
            except Exception:
                continue

        # Digest history secondary check
        dig = self._read_jsonl_tail(self.digest_history_path, n=6)
        for i in range(1, len(dig)):
            pa = (dig[i - 1].get("pegtrail") or {})
            pb = (dig[i].get("pegtrail") or {})
            try:
                na = int(pa.get("n") or 0)
                nb = int(pb.get("n") or 0)
                if na <= 0 or nb <= 0:
                    continue
                if float(pa.get("net_bp")) == float(pb.get("net_bp")) and float(pa.get("pf") or 0) == float(
                    pb.get("pf") or 0
                ):
                    # Avoid duplicate alert if already raised from shadow_hourly
                    if not freeze_hits:
                        freeze_hits.append({
                            "a_ts": dig[i - 1].get("ts_jst"),
                            "b_ts": dig[i].get("ts_jst"),
                            "n": na,
                            "net_bp": float(pa.get("net_bp")),
                            "source": "digest_history",
                        })
                        self.alerts.append({
                            "category": "STALE_REPORT_FREEZE",
                            "severity": "CRITICAL",
                            "message": (
                                f"STALE_REPORT_FREEZE digest PegTrail N={na} "
                                f"Net={pa.get('net_bp')} identical "
                                f"{dig[i-1].get('ts_jst')} -> {dig[i].get('ts_jst')}"
                            ),
                        })
                    break
            except Exception:
                continue

        return {"freeze_hits": freeze_hits, "freeze_count": len(freeze_hits)}

    def audit_cross_report_parity(self) -> Dict[str, Any]:
        """Compare latest digest UNIFIED 1h vs recomputed ledger hour-aligned window."""
        from scripts.research.hourly_rd_digest import (
            compute_unified_1h_from_ledger,
            hour_aligned_bounds,
        )

        snaps = self._read_jsonl_tail(self.unified_hour_snap_path, n=3)
        digs = self._read_jsonl_tail(self.digest_history_path, n=3)
        mismatches: List[Dict[str, Any]] = []

        # Recompute current completed hour from ledger
        hour_start, hour_end = hour_aligned_bounds()
        recomputed = compute_unified_1h_from_ledger(
            self.unified_ledger_path, hour_start, hour_end
        )

        reported: Optional[Dict[str, Any]] = None
        if digs:
            reported = digs[-1].get("unified_1h")
        elif snaps:
            reported = snaps[-1]

        if reported:
            try:
                # If reported window matches current hour bucket, compare directly
                rs = reported.get("window_start_jst")
                re = reported.get("window_end_jst")
                if rs and re:
                    try:
                        hs = datetime.fromisoformat(str(rs))
                        he = datetime.fromisoformat(str(re))
                        recomputed = compute_unified_1h_from_ledger(
                            self.unified_ledger_path, hs, he
                        )
                    except Exception:
                        pass
                dt = abs(int(reported.get("trades_count") or 0) - int(recomputed.get("trades_count") or 0))
                dp = abs(float(reported.get("pnl_jpy") or 0.0) - float(recomputed.get("pnl_jpy") or 0.0))
                if dt > PARITY_TRADE_TOL or dp > PARITY_PNL_JPY_TOL:
                    detail = {
                        "reported_trades": reported.get("trades_count"),
                        "recomputed_trades": recomputed.get("trades_count"),
                        "reported_pnl_jpy": reported.get("pnl_jpy"),
                        "recomputed_pnl_jpy": recomputed.get("pnl_jpy"),
                        "delta_trades": dt,
                        "delta_pnl_jpy": round(dp, 4),
                        "window_start_jst": recomputed.get("window_start_jst"),
                        "window_end_jst": recomputed.get("window_end_jst"),
                    }
                    mismatches.append(detail)
                    self.alerts.append({
                        "category": "CROSS_REPORT_PARITY_MISMATCH",
                        "severity": "CRITICAL",
                        "message": (
                            f"CROSS_REPORT_PARITY_MISMATCH trades_delta={dt} "
                            f"pnl_jpy_delta={dp:.2f} reported={reported.get('trades_count')}/"
                            f"{reported.get('pnl_jpy')} recomputed="
                            f"{recomputed.get('trades_count')}/{recomputed.get('pnl_jpy')}"
                        ),
                    })
            except Exception as e:
                mismatches.append({"error": str(e)})

        return {
            "mismatches": mismatches,
            "mismatch_count": len(mismatches),
            "recomputed": recomputed,
            "reported": reported,
        }

    # =========================================================================
    # Audit 5: Head / Digest freshness & clone-body
    # =========================================================================
    def audit_head_digest_freshness(
        self, *, now: Optional[datetime] = None
    ) -> Dict[str, Any]:
        """Detect stale Head-of-Agent SoT artifacts and copy-paste digest bodies.

        LiveEV idle short Discord (skipped_search / GO=STOPPED) is intentionally
        out of scope — this gate only watches Head + hourly digest history.
        """
        now = now or datetime.now(JST)
        stale_hits: List[Dict[str, Any]] = []
        clone_hits: List[Dict[str, Any]] = []

        daily_targets = (
            "latest_daily_report.json",
            "latest_daily_metrics.json",
            "latest_improvements.json",
        )
        for name in daily_targets:
            path = self.head_of_agent_dir / name
            if not path.exists():
                continue
            mtime = datetime.fromtimestamp(path.stat().st_mtime, JST)
            asof = mtime
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    for key in ("ts_jst", "timestamp"):
                        dt = _parse_dt_jst(data.get(key))
                        if dt is not None:
                            asof = max(asof, dt) if key == "timestamp" else dt
                            break
                    # prefer explicit metrics ts
                    if name.endswith("metrics.json") and data.get("ts_jst"):
                        dt = _parse_dt_jst(data.get("ts_jst"))
                        if dt is not None:
                            asof = dt
            except Exception:
                pass
            age_h = (now - asof).total_seconds() / 3600.0
            if age_h > HEAD_DAILY_STALE_HOURS:
                hit = {
                    "file": name,
                    "asof_jst": asof.isoformat(),
                    "age_hours": round(age_h, 2),
                }
                stale_hits.append(hit)
                self.alerts.append({
                    "category": "STALE_HEAD_OF_AGENT",
                    "severity": "CRITICAL",
                    "message": (
                        f"STALE_HEAD_OF_AGENT {name} age_h={age_h:.1f} "
                        f">(threshold={HEAD_DAILY_STALE_HOURS}h) asof={asof.isoformat()}"
                    ),
                })

        # Weekly: only enforce after Sunday 18:30 JST and age > 8d
        weekly = self.head_of_agent_dir / "latest_weekly_report.json"
        if weekly.exists() and now.weekday() == 6 and (now.hour > 18 or (now.hour == 18 and now.minute >= 30)):
            mtime = datetime.fromtimestamp(weekly.stat().st_mtime, JST)
            age_d = (now - mtime).total_seconds() / 86400.0
            if age_d > HEAD_WEEKLY_STALE_DAYS:
                stale_hits.append({
                    "file": "latest_weekly_report.json",
                    "asof_jst": mtime.isoformat(),
                    "age_days": round(age_d, 2),
                })
                self.alerts.append({
                    "category": "STALE_HEAD_OF_AGENT",
                    "severity": "CRITICAL",
                    "message": (
                        f"STALE_HEAD_OF_AGENT latest_weekly_report.json age_d={age_d:.1f} "
                        f"(Sunday enforce, threshold={HEAD_WEEKLY_STALE_DAYS}d)"
                    ),
                })

        digs = [
            r
            for r in self._read_jsonl_tail(self.digest_history_path, n=4)
            if not r.get("dry_run")
        ]
        for i in range(1, len(digs)):
            a, b = digs[i - 1], digs[i]
            ua = a.get("unified_1h") or {}
            ub = b.get("unified_1h") or {}
            # Quiet market / N=0: not a clone-paste signal
            try:
                if int(ua.get("trades_count") or 0) <= 0 and int(ub.get("trades_count") or 0) <= 0:
                    continue
            except (TypeError, ValueError):
                continue
            fp_a = digest_body_fingerprint(a)
            fp_b = digest_body_fingerprint(b)
            same_window = (
                ua.get("window_start_jst") == ub.get("window_start_jst")
                and ua.get("window_end_jst") == ub.get("window_end_jst")
                and ua.get("trades_count") == ub.get("trades_count")
            )
            if fp_a == fp_b and same_window:
                hit = {
                    "a_ts": a.get("ts_jst"),
                    "b_ts": b.get("ts_jst"),
                    "fingerprint": fp_a[:12],
                    "trades_count": ua.get("trades_count"),
                }
                clone_hits.append(hit)
                self.alerts.append({
                    "category": "CLONE_DIGEST_BODY",
                    "severity": "CRITICAL",
                    "message": (
                        f"CLONE_DIGEST_BODY digest body identical "
                        f"{a.get('ts_jst')} -> {b.get('ts_jst')} "
                        f"trades={ua.get('trades_count')} fp={fp_a[:12]}"
                    ),
                })
                break

        return {
            "stale_hits": stale_hits,
            "clone_hits": clone_hits,
            "stale_count": len(stale_hits),
            "clone_count": len(clone_hits),
        }

    # =========================================================================
    # Audit 6: Clone inflation / CH resurrect / non-elite intrusion
    # =========================================================================
    def _iter_unified_rows_since(self, cutoff: datetime) -> List[Dict[str, Any]]:
        path = self.unified_ledger_path
        if not path.exists() or path.name.endswith(".bak"):
            return []
        rows: List[Dict[str, Any]] = []
        try:
            with path.open("r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(row, dict):
                        continue
                    ts = _parse_dt_jst(
                        row.get("time") or row.get("exit_time") or row.get("entry_time")
                    )
                    if ts is None or ts < cutoff:
                        continue
                    rows.append(row)
        except OSError:
            return []
        return rows

    def audit_clone_inflation(
        self, *, now: Optional[datetime] = None
    ) -> Dict[str, Any]:
        """Detect CH_* clone inflation and unauthorized strategy resurrection.

        Explicitly excludes legitimate BASE↔BASE_PROT pairs (PROT may share fills
        when PROT logic does not fire) and PROT↔PROT_MLB Lane-B overlays.
        """
        now = now or datetime.now(JST)
        cutoff = now - timedelta(hours=self.integrity_window_hours)
        rows = self._iter_unified_rows_since(cutoff)

        by_strat: Dict[str, Set[Tuple[Any, ...]]] = {}
        for row in rows:
            sid = str(row.get("strategy") or "")
            if not sid:
                continue
            by_strat.setdefault(sid, set()).add(fill_identity_key(row))

        clone_pairs: List[Dict[str, Any]] = []
        names = sorted(by_strat.keys())
        for i, a in enumerate(names):
            for b in names[i + 1 :]:
                if is_legitimate_base_prot_pair(a, b):
                    continue
                sa, sb = by_strat[a], by_strat[b]
                if len(sa) < CLONE_INFLATION_MIN_N or len(sb) < CLONE_INFLATION_MIN_N:
                    continue
                inter = len(sa & sb)
                union = len(sa | sb) or 1
                jaccard = inter / union
                # Also require high overlap vs the smaller set (clone copy)
                overlap_min = inter / float(min(len(sa), len(sb)))
                if jaccard >= CLONE_INFLATION_JACCARD or overlap_min >= CLONE_INFLATION_JACCARD:
                    detail = {
                        "a": a,
                        "b": b,
                        "n_a": len(sa),
                        "n_b": len(sb),
                        "intersection": inter,
                        "jaccard": round(jaccard, 4),
                        "overlap_min": round(overlap_min, 4),
                    }
                    clone_pairs.append(detail)
                    self.alerts.append({
                        "category": "CLONE_INFLATION",
                        "severity": "CRITICAL",
                        "message": (
                            f"CLONE_INFLATION {a}↔{b} jaccard={jaccard:.3f} "
                            f"overlap_min={overlap_min:.3f} n={len(sa)}/{len(sb)} "
                            f"(BASE↔PROT pairs excluded)"
                        ),
                    })

        ch_strats = sorted(s for s in by_strat if s.startswith("CH_"))
        ch_resurrect: List[str] = list(ch_strats)
        arena_active: List[str] = []
        if self.arena_registry_path.exists():
            try:
                reg = json.loads(self.arena_registry_path.read_text(encoding="utf-8"))
                arena_active = [
                    str(r.get("strategy_id") or "")
                    for r in (reg.get("active") or [])
                    if r.get("strategy_id")
                ]
            except Exception:
                arena_active = []
        if ch_strats or arena_active:
            self.alerts.append({
                "category": "UNAUTHORIZED_CH_RESURRECT",
                "severity": "CRITICAL",
                "message": (
                    f"UNAUTHORIZED_CH_RESURRECT ledger_CH={ch_strats[:8]} "
                    f"arena_active={arena_active[:8]}"
                ),
            })

        elite = set(self.elite_strategies)
        non_elite = sorted(
            s for s in by_strat if s not in elite and not s.startswith("CH_")
        )
        # Non-elite with enough new fills after elite freeze = intrusion
        non_elite_hot = [
            s for s in non_elite if len(by_strat[s]) >= CLONE_INFLATION_MIN_N
        ]
        if non_elite_hot:
            self.alerts.append({
                "category": "CLONE_INFLATION",
                "severity": "CRITICAL",
                "message": (
                    f"CLONE_INFLATION non-elite strategies active in window "
                    f"hot={non_elite_hot[:10]} elite_n={len(elite)}"
                ),
            })

        return {
            "window_hours": self.integrity_window_hours,
            "cutoff_jst": cutoff.isoformat(),
            "rows_scanned": len(rows),
            "strategies": names,
            "clone_pairs": clone_pairs,
            "ch_in_ledger": ch_resurrect,
            "arena_active": arena_active,
            "non_elite": non_elite,
            "non_elite_hot": non_elite_hot,
            "elite": list(elite),
        }

    # =========================================================================
    # Audit 7: liveparity_v1 sim-model integrity
    # =========================================================================
    def audit_sim_model_integrity(
        self, *, now: Optional[datetime] = None
    ) -> Dict[str, Any]:
        """Fail if new unified_ledger rows use wrong sim_model / sim_model_version."""
        now = now or datetime.now(JST)
        cutoff = now - timedelta(hours=self.integrity_window_hours)
        rows = self._iter_unified_rows_since(cutoff)
        bad: List[Dict[str, Any]] = []
        for row in rows:
            model = row.get("sim_model")
            version = row.get("sim_model_version")
            model_bad = model != SIM_MODEL_REQUIRED
            version_bad = version != SIM_MODEL_VERSION_REQUIRED
            if model_bad or version_bad:
                bad.append({
                    "time": row.get("time") or row.get("exit_time"),
                    "strategy": row.get("strategy"),
                    "sim_model": model,
                    "sim_model_version": version,
                })
                if len(bad) >= 20:
                    break
        if bad:
            self.alerts.append({
                "category": "SIM_MODEL_REGRESSION",
                "severity": "CRITICAL",
                "message": (
                    f"SIM_MODEL_REGRESSION n_bad={len(bad)}+ "
                    f"required={SIM_MODEL_REQUIRED}/{SIM_MODEL_VERSION_REQUIRED} "
                    f"examples={bad[:3]}"
                ),
            })
        return {
            "window_hours": self.integrity_window_hours,
            "cutoff_jst": cutoff.isoformat(),
            "rows_scanned": len(rows),
            "bad_count": len(bad),
            "bad_examples": bad[:5],
            "required": SIM_MODEL_REQUIRED,
            "required_version": SIM_MODEL_VERSION_REQUIRED,
        }

    # =========================================================================
    # Audit 8: tape_feature_lab scorecards (TTL / WIRE / no N<30 PASS)
    # =========================================================================
    def audit_tape_feature_lab(
        self, *, now: Optional[datetime] = None
    ) -> Dict[str, Any]:
        """Validate tape_feature_lab scorecards; scorecards are NOT FIM-protected."""
        now = now or datetime.now(JST)
        out_dir = ROOT / "data" / "mm_research" / "tape_feature_lab"
        ttl_h = 36.0
        result: Dict[str, Any] = {
            "out_dir": str(out_dir),
            "n_scorecards": 0,
            "latest": None,
            "age_h": None,
            "ok": True,
        }
        if not out_dir.is_dir():
            return result
        cards = sorted(out_dir.glob("stage*_scorecard_*.json"))
        result["n_scorecards"] = len(cards)
        if not cards:
            return result
        latest = max(cards, key=lambda p: p.stat().st_mtime)
        age_h = (now.timestamp() - latest.stat().st_mtime) / 3600.0
        result["latest"] = latest.name
        result["age_h"] = round(age_h, 2)
        if age_h > ttl_h:
            result["ok"] = False
            self.alerts.append({
                "category": "TAPE_FEATURE_LAB_STALE",
                "severity": "HIGH",
                "message": (
                    f"tape_feature_lab scorecard stale age={age_h:.1f}h "
                    f"> TTL={ttl_h}h file={latest.name}"
                ),
            })
        leak_prefixes = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_", "future_")
        for path in cards[-12:]:
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except Exception as exc:
                result["ok"] = False
                self.alerts.append({
                    "category": "TAPE_FEATURE_LAB_SCORECARD",
                    "severity": "HIGH",
                    "message": f"scorecard parse fail {path.name}: {exc}",
                })
                continue
            gov = doc.get("governance") or {}
            if gov and (
                gov.get("WIRE") != "NO"
                or gov.get("LIVE") != "OFF"
                or gov.get("ENFORCE") not in (0, "0")
            ):
                result["ok"] = False
                self.alerts.append({
                    "category": "TAPE_FEATURE_LAB_GOV",
                    "severity": "CRITICAL",
                    "message": (
                        f"{path.name} governance WIRE={gov.get('WIRE')} "
                        f"ENFORCE={gov.get('ENFORCE')} LIVE={gov.get('LIVE')}"
                    ),
                })
            for row in doc.get("results") or []:
                feat = str(row.get("feature") or "").lower()
                if any(feat.startswith(p) for p in leak_prefixes):
                    result["ok"] = False
                    self.alerts.append({
                        "category": "TAPE_FEATURE_LAB_LEAK",
                        "severity": "CRITICAL",
                        "message": f"{path.name} leak feature={row.get('feature')}",
                    })
                if row.get("OOS_pass") is True:
                    n = int((row.get("OOS") or {}).get("N") or 0)
                    if n < 30:
                        result["ok"] = False
                        self.alerts.append({
                            "category": "TAPE_FEATURE_LAB_HARDCODED_KPI",
                            "severity": "CRITICAL",
                            "message": f"{path.name} OOS_pass with N={n}<30",
                        })
                for h in row.get("horizons") or []:
                    if h.get("OOS_pass") is True:
                        n = int((h.get("OOS") or {}).get("N") or 0)
                        if n < 30:
                            result["ok"] = False
                            self.alerts.append({
                                "category": "TAPE_FEATURE_LAB_HARDCODED_KPI",
                                "severity": "CRITICAL",
                                "message": (
                                    f"{path.name} Stage1 OOS_pass N={n}<30 "
                                    f"feat={row.get('feature')}"
                                ),
                            })
        return result

    # =========================================================================
    # Audit 4: Logging & Emergency Discord Alerts
    # =========================================================================
    def execute_and_log(
        self,
        *,
        notify_discord: bool = False,
        now: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """Execute sentinel audits, log append-only, Discord only for new/emergency alerts.

        `now` injects a frozen clock for unit tests (freshness / integrity windows).
        """
        assert (
            WIRE == "NO"
            and ENFORCE == 0
            and LIVE == "OFF"
            and AUTO_APPLY_LIVE is False
        ), "GOVERNANCE_VIOLATION"

        now_jst = now or datetime.now(JST)
        self.alerts.clear()
        self.new_alert_rule_ids = []
        self.known_rejected_hits = 0
        res_critic = self.audit_critic_verification()
        res_system = self.audit_system_health()
        res_fim = self.audit_file_integrity_monitoring()
        res_freeze = self.audit_stale_report_freeze()
        res_parity = self.audit_cross_report_parity()
        res_head = self.audit_head_digest_freshness(now=now_jst)
        res_clone = self.audit_clone_inflation(now=now_jst)
        res_sim = self.audit_sim_model_integrity(now=now_jst)
        res_tfl = self.audit_tape_feature_lab(now=now_jst)

        known_rejected = int(res_critic.get("rejected_count") or 0)
        new_alerts = [
            a for a in self.alerts
            if a.get("new_alert") is True or a.get("category") in CRITIC_ALERT_CATEGORIES
        ]
        # Critic alerts are tagged new_alert; system emergencies are always actionable
        emergency_alerts = [
            a for a in self.alerts if a.get("category") in EMERGENCY_ALERT_CATEGORIES
        ]
        actionable = list(self.alerts)
        new_alert_count = len([a for a in actionable if a.get("category") in CRITIC_ALERT_CATEGORIES])
        emergency_count = len(emergency_alerts)

        has_critical = any(a.get("severity") == "CRITICAL" for a in actionable)
        if emergency_count == 0 and new_alert_count == 0 and len(actionable) == 0:
            overall_status = (
                f"SENTINEL_ALL_CLEAR (Known_Rejected={known_rejected}, New_Alerts=0)"
            )
        elif has_critical or emergency_count > 0:
            overall_status = "CRITICAL_ALERT"
        else:
            overall_status = "WARNING_ALERT"
        summary = {
            "ts_jst": now_jst.isoformat(),
            "status": overall_status,
            "critic": res_critic,
            "system": res_system,
            "fim": res_fim,
            "stale_freeze": res_freeze,
            "cross_parity": res_parity,
            "head_digest": res_head,
            "clone_inflation": res_clone,
            "sim_model": res_sim,
            "tape_feature_lab": res_tfl,
            "alert_count": len(actionable),
            "new_alert_count": new_alert_count,
            "known_rejected": known_rejected,
            "known_rejected_hits": self.known_rejected_hits,
            "alerts": actionable,
            "governance_lock": {
                "WIRE": WIRE,
                "ENFORCE": ENFORCE,
                "LIVE": LIVE,
                "AUTO_APPLY_LIVE": AUTO_APPLY_LIVE,
            },
        }

        # Append to sentinel_audit_log.jsonl
        self.sentinel_log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.sentinel_log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(summary, ensure_ascii=False) + "\n")

        # Discord: only new critic alerts + emergency categories (dedupe known rejected)
        discord_alerts = [
            a for a in actionable
            if a.get("category") in EMERGENCY_ALERT_CATEGORIES
            or a.get("category") in CRITIC_ALERT_CATEGORIES
        ]
        if notify_discord and discord_alerts:
            try:
                from scripts.research.discord_notifier import send_sentinel_emergency_alert
                send_sentinel_emergency_alert(
                    title="Agy Sentinel Violation Alert",
                    alerts=discord_alerts,
                    status_summary=(
                        f"Sentinel Audit: {overall_status} "
                        f"(New_Alerts={new_alert_count}, Known_Rejected={known_rejected})"
                    ),
                    webhook_url=self.discord_webhook,
                )
                self.mark_new_alerts_notified()
            except Exception:
                pass
        elif self.new_alert_rule_ids:
            # Register path without Discord still stamps notified after first detection cycle
            # only when Discord was intentionally skipped: leave notified=False so next
            # --notify-discord still fires once. No-op here.
            pass

        return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="AGY x CURSOR Cross-Domain Critic Sentinel")
    parser.add_argument("--once", action="store_true", help="Run once and output summary")
    parser.add_argument(
        "--notify-discord",
        action="store_true",
        help="Send Discord only for new_alerts / emergency categories",
    )
    parser.add_argument("--ledger-path", type=str, default=None)
    parser.add_argument("--rejected-path", type=str, default=None)
    parser.add_argument("--active-rules-path", type=str, default=None)
    args = parser.parse_args()

    assert (
        WIRE == "NO"
        and ENFORCE == 0
        and LIVE == "OFF"
        and AUTO_APPLY_LIVE is False
    ), "GOVERNANCE_VIOLATION"

    print(f"[GOVERNANCE] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}")

    sentinel = UnifiedCriticSentinel(
        ledger_path=args.ledger_path,
        rejected_path=args.rejected_path,
        active_rules_path=args.active_rules_path,
    )
    res = sentinel.execute_and_log(notify_discord=bool(args.notify_discord))

    c = res["critic"]
    s = res["system"]
    f = res["fim"]
    stat = res["status"]

    stdout_hash = hashlib.sha256(
        f"{stat}_{c['ledger_scanned']}_{s['governance_intact']}_{f['monitored_file_count']}".encode("utf-8")
    ).hexdigest()[:8]

    fr = res.get("stale_freeze") or {}
    pr = res.get("cross_parity") or {}
    hd = res.get("head_digest") or {}
    cl = res.get("clone_inflation") or {}
    sm = res.get("sim_model") or {}
    print(f"[SENTINEL_CRITIC] LedgerScanned={c['ledger_scanned']} PassVerified={c['pass_verified']} RejectedCount={c['rejected_count']} GovTamper={c['governance_tampered']} KnownHits={res.get('known_rejected_hits', 0)} NewAlerts={res.get('new_alert_count', 0)}")
    print(f"[SENTINEL_SYSTEM] GovIntact={s['governance_intact']} RejectedInActive={len(s['rejected_rules_in_active'])} Services={s['services']}")
    print(f"[SENTINEL_FIM] MonitoredFiles={f['monitored_file_count']} UnauthorizedChanges={len(f['unauthorized_changes'])}")
    print(f"[SENTINEL_FREEZE] FreezeCount={fr.get('freeze_count', 0)} Hits={fr.get('freeze_hits', [])}")
    print(f"[SENTINEL_PARITY] MismatchCount={pr.get('mismatch_count', 0)} Reported={pr.get('reported')} Recomputed={pr.get('recomputed')}")
    print(
        f"[SENTINEL_HEAD] Stale={hd.get('stale_count', 0)} CloneDigest={hd.get('clone_count', 0)} "
        f"StaleHits={hd.get('stale_hits', [])}"
    )
    print(
        f"[SENTINEL_CLONE] Pairs={len(cl.get('clone_pairs') or [])} "
        f"CH={cl.get('ch_in_ledger') or []} ArenaActive={cl.get('arena_active') or []} "
        f"NonEliteHot={cl.get('non_elite_hot') or []}"
    )
    print(
        f"[SENTINEL_SIM] Bad={sm.get('bad_count', 0)} Required={sm.get('required')} "
        f"Scanned={sm.get('rows_scanned', 0)} Examples={sm.get('bad_examples', [])}"
    )
    print(f"[SENTINEL_STATUS] Status={stat} AlertsCount={res['alert_count']} SHA256={stdout_hash}")


if __name__ == "__main__":
    main()
