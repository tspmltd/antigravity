#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/research/autonomous_247_loop.py — Autonomous 24/7 Research & Shadow Rule Sync Controller.

Governance Lock:
  WIRE = "NO"
  ENFORCE = 0
  LIVE = "OFF"
  AUTO_APPLY = False
  AUTO_APPLY_LIVE = False
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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

from scripts.research.governance_v2_gates import (
    VERDICT_VERIFIED_PASS_V2,
    evaluate_v2_gates,
    is_v2_scope,
)

JST = timezone(timedelta(hours=9))
VALID_OPS = {">", ">=", "<", "<=", "==", "!="}
# Strip trailing _YYYYMMDD_HHMMSS from ML_* rule ids for family/prefix dedupe
_RULE_TS_SUFFIX_RE = re.compile(r"_\d{8}_\d{6}$")


def rule_id_prefix(rule_id: str) -> str:
    """Family prefix: ML_VACUUM_VETO_20261114_144829 → ML_VACUUM_VETO."""
    return _RULE_TS_SUFFIX_RE.sub("", str(rule_id or ""))


def feature_set_key(rule: Dict[str, Any]) -> str:
    """Stable feature-set signature from conditions (+ optional features list)."""
    feats: List[str] = []
    for c in rule.get("conditions") or []:
        if isinstance(c, dict) and c.get("feature"):
            feats.append(str(c["feature"]))
    if not feats:
        for f in rule.get("features") or []:
            feats.append(str(f))
    return "|".join(sorted(set(feats)))


def shadow_dedupe_key(rule: Dict[str, Any]) -> Tuple[str, str]:
    """Dedupe key = (rule_id_prefix, feature_set)."""
    return (rule_id_prefix(str(rule.get("rule_id") or "")), feature_set_key(rule))


def _rule_id_recency_key(rule_id: str) -> Tuple[int, str]:
    """Prefer newer timestamp suffix; fallback to lexicographic id."""
    m = re.search(r"_(\d{8})_(\d{6})$", str(rule_id or ""))
    if m:
        return (int(m.group(1) + m.group(2)), str(rule_id))
    return (0, str(rule_id))


def dedupe_shadow_candidates_keep_latest(candidates: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Keep latest rule per (prefix, feature_set); drop timestamp clones."""
    best: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for c in candidates:
        key = shadow_dedupe_key(c)
        prev = best.get(key)
        if prev is None:
            best[key] = c
            continue
        if _rule_id_recency_key(str(c["rule_id"])) > _rule_id_recency_key(str(prev["rule_id"])):
            best[key] = c
    return list(best.values())


def is_inventory_hazard_rule_id(rule_id: str) -> bool:
    """True for ML_INVENTORY_HAZARD_* SHADOW observe family."""
    return str(rule_id or "").startswith("ML_INVENTORY_HAZARD")


def build_inventory_hazard_rule_from_catalog(
    rule_id: str,
    cat_meta: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Build ENFORCE=0 observe-only InventoryHazard rule from catalog entry."""
    assert (
        WIRE == "NO"
        and ENFORCE == 0
        and LIVE == "OFF"
        and AUTO_APPLY_LIVE is False
    ), "GOVERNANCE_VIOLATION"
    if not isinstance(cat_meta, dict):
        return None
    conds = parse_executable_conditions(cat_meta)
    if not conds:
        return None
    rule_type = str(cat_meta.get("rule_type") or "EXIT_HAZARD")
    out: Dict[str, Any] = {
        "rule_id": str(rule_id),
        "rule_type": rule_type,
        "enabled": True,
        "enforce": 0,
        "shadow_lane_pin": True,
        "condition": conds[0],
        "conditions": conds,
        "features": [str(c["feature"]) for c in conds],
        "family": str(cat_meta.get("family") or "ML_FAMILY_INVENTORY_HAZARD"),
    }
    if cat_meta.get("lut_path"):
        out["lut_path"] = str(cat_meta["lut_path"])
    if cat_meta.get("description"):
        out["description"] = str(cat_meta["description"])
    if cat_meta.get("source_stdout_sha256"):
        out["source_stdout_sha256"] = cat_meta["source_stdout_sha256"]
    return out


def merge_inventory_hazard_pins(
    active_rules: List[Dict[str, Any]],
    *,
    existing_active: List[Dict[str, Any]],
    catalog: Dict[str, Any],
    critic_rejected_ids: set,
) -> List[Dict[str, Any]]:
    """Gate v2: do NOT resurrect LEGACY_PRE_HONEST inventory pins.

    Only pass through already-selected VERIFIED_PASS_V2 active_rules.
    existing_active / catalog auto-revive is disabled.
    """
    assert (
        WIRE == "NO"
        and ENFORCE == 0
        and LIVE == "OFF"
        and AUTO_APPLY_LIVE is False
    ), "GOVERNANCE_VIOLATION"

    _ = existing_active  # intentionally unused (no legacy revive)
    _ = catalog
    merged: List[Dict[str, Any]] = []
    seen: set = set()
    for rule in active_rules:
        if not isinstance(rule, dict):
            continue
        rid = str(rule.get("rule_id") or "")
        if not rid or rid in seen or rid in critic_rejected_ids:
            continue
        merged.append(dict(rule))
        seen.add(rid)
    return merged


def parse_executable_conditions(entry: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Extract and validate executable conditions list from ledger record or catalog entry."""
    valid_conds: List[Dict[str, Any]] = []
    conds = entry.get("conditions")
    if isinstance(conds, list) and len(conds) > 0:
        for c in conds:
            if isinstance(c, dict):
                feat = c.get("feature")
                op_str = c.get("op")
                thr = c.get("threshold")
                if feat and op_str in VALID_OPS and thr is not None:
                    try:
                        valid_conds.append({
                            "feature": str(feat),
                            "op": str(op_str),
                            "threshold": float(thr),
                        })
                    except (ValueError, TypeError):
                        pass
        if valid_conds:
            return valid_conds

    cond = entry.get("condition")
    if isinstance(cond, dict):
        feat = cond.get("feature")
        op_str = cond.get("op")
        thr = cond.get("threshold")
        if feat and op_str in VALID_OPS and thr is not None:
            try:
                return [{
                    "feature": str(feat),
                    "op": str(op_str),
                    "threshold": float(thr),
                }]
            except (ValueError, TypeError):
                pass
    return []


def parse_executable_condition(entry: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Extract and validate single condition for backward compatibility."""
    conds = parse_executable_conditions(entry)
    return conds[0] if conds else None


def get_audit_files(mm_research_dir: Path) -> List[Path]:
    """Fast scan of candidate audit files in mm_research_dir without deep recursion."""
    if not mm_research_dir.exists():
        return []
    if mm_research_dir.is_file():
        return [mm_research_dir]

    audit_files: List[Path] = []
    for pat in ["*audit*.jsonl", "*shadow*.jsonl", "*eval*.jsonl", "*audit*.json", "*shadow*.json"]:
        audit_files.extend(mm_research_dir.glob(pat))

    unified_dir = mm_research_dir / "unified_dryrun"
    if unified_dir.exists() and unified_dir.is_dir():
        for pat in ["*.jsonl", "*.json"]:
            audit_files.extend(unified_dir.glob(pat))

    valid_files: List[Path] = []
    seen = set()
    for p in audit_files:
        if p in seen or not p.is_file():
            continue
        seen.add(p)
        try:
            if p.stat().st_size < 20 * 1024 * 1024:
                valid_files.append(p)
        except OSError:
            continue
    return valid_files


def check_rule_degradation(rule_id: str, target: List[Path] | Path | str) -> bool:
    """Check if rule has degraded in live shadow audit logs (>= 30 samples and net_delta_bp < -0.5)."""
    if isinstance(target, (str, Path)):
        audit_files = get_audit_files(Path(target))
    else:
        audit_files = target

    samples: List[float] = []
    for fpath in audit_files:
        try:
            if fpath.suffix == ".jsonl":
                with fpath.open("r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        rec = json.loads(line)
                        if rec.get("rule_id") == rule_id or rec.get("hypothesis_id") == rule_id:
                            n_count = rec.get("n") or rec.get("sample_count") or rec.get("n_oos")
                            if n_count is not None and int(n_count) >= 30:
                                delta = rec.get("net_delta_bp")
                                if delta is not None and float(delta) < -0.5:
                                    return True
                            delta = rec.get("net_delta_bp") if "net_delta_bp" in rec else rec.get("ret_bp")
                            if delta is not None:
                                samples.append(float(delta))
            elif fpath.suffix == ".json":
                with fpath.open("r", encoding="utf-8", errors="replace") as f:
                    rec = json.load(f)
                    if isinstance(rec, dict):
                        if rec.get("rule_id") == rule_id or rec.get("hypothesis_id") == rule_id:
                            n_count = rec.get("n") or rec.get("sample_count")
                            if n_count is not None and int(n_count) >= 30:
                                delta = rec.get("net_delta_bp")
                                if delta is not None and float(delta) < -0.5:
                                    return True
        except Exception:
            continue

    if len(samples) >= 30:
        recent = samples[-30:]
        avg_delta = sum(recent) / len(recent)
        if avg_delta < -0.5:
            return True

    return False


def _rules_are_equal(rules_a: List[Dict[str, Any]], rules_b: List[Dict[str, Any]]) -> bool:
    """Compare two rule lists for logical equivalence without timestamp dependencies."""
    if len(rules_a) != len(rules_b):
        return False
    for a, b in zip(rules_a, rules_b):
        if a.get("rule_id") != b.get("rule_id"):
            return False
        if a.get("rule_type") != b.get("rule_type"):
            return False
        if a.get("enabled") != b.get("enabled"):
            return False
        if a.get("condition") != b.get("condition"):
            return False
        ev_a = a.get("evidence", {})
        ev_b = b.get("evidence", {})
        for k in ["oos_n", "p_value", "net_delta_bp"]:
            if ev_a.get(k) != ev_b.get(k):
                return False
    return True


def sync_ledger_to_shadow_rules(
    ledger_path: Path | str,
    config_path: Path | str,
    mm_research_dir: Path | str,
    max_rules: int = 5,
    catalog_path: Optional[Path | str] = None,
    critic_rejected_path: Optional[Path | str] = None,
) -> Tuple[bool, Dict[str, Any]]:
    """Scan ledger, filter valid PASS rules, check degradation, and atomic write config.

    Returns:
        (updated: bool, summary: dict)
    """
    assert (
        WIRE == "NO"
        and ENFORCE == 0
        and LIVE == "OFF"
        and AUTO_APPLY_LIVE is False
    ), "GOVERNANCE_VIOLATION"

    ledger_p = Path(ledger_path)
    config_p = Path(config_path)
    mm_dir_p = Path(mm_research_dir)

    # Load critic rejected rules (Two-stage approval gate)
    critic_rejected_p = (
        Path(critic_rejected_path)
        if critic_rejected_path is not None
        else ROOT / "data" / "audit" / "critic_rejected_rules.json"
    )
    critic_rejected_ids = set()
    if critic_rejected_p.exists():
        try:
            with critic_rejected_p.open("r", encoding="utf-8") as f:
                rej_data = json.load(f)
                if isinstance(rej_data, dict):
                    rej_dict = rej_data.get("rejected_rules", rej_data)
                    if isinstance(rej_dict, dict):
                        critic_rejected_ids = set(rej_dict.keys())
                    elif isinstance(rej_dict, list):
                        critic_rejected_ids = {r.get("rule_id") for r in rej_dict if isinstance(r, dict)}
                elif isinstance(rej_data, list):
                    critic_rejected_ids = {r.get("rule_id") for r in rej_data if isinstance(r, dict)}
        except Exception:
            critic_rejected_ids = set()

    # Load catalog if available
    catalog: Dict[str, Any] = {}
    cat_p = Path(catalog_path) if catalog_path is not None else ROOT / "data" / "config" / "rule_catalog.json"
    if cat_p.exists():
        try:
            with cat_p.open("r", encoding="utf-8") as f:
                cat_data = json.load(f)
                if isinstance(cat_data, dict):
                    catalog = cat_data.get("catalog", cat_data)
        except Exception:
            catalog = {}

    total_scanned = 0
    pass_count = 0
    raw_candidates: List[Dict[str, Any]] = []

    if ledger_p.exists():
        with ledger_p.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                total_scanned += 1
                try:
                    entry = json.loads(line)
                except Exception:
                    continue

                verdict = str(entry.get("verdict", entry.get("status") or ""))
                # Promote only Critic-verified Gate v2 PASS
                if verdict != VERDICT_VERIFIED_PASS_V2:
                    continue
                if not is_v2_scope(entry):
                    continue
                ok_v2, _reasons = evaluate_v2_gates(entry)
                if not ok_v2:
                    continue

                pass_count += 1
                oos_n = entry.get("oos_n") or entry.get("n_oos") or entry.get("oos_sample_size_n") or 0
                try:
                    oos_n_int = int(oos_n)
                except (ValueError, TypeError):
                    oos_n_int = 0

                p_val_raw = entry.get("p_value")
                try:
                    p_val = float(p_val_raw) if p_val_raw is not None else 1.0
                except (ValueError, TypeError):
                    p_val = 1.0

                net_delta_raw = (
                    entry.get("oos_net_bp")
                    if entry.get("oos_net_bp") is not None
                    else entry.get("net_delta_bp")
                )
                try:
                    net_delta = float(net_delta_raw) if net_delta_raw is not None else 0.0
                except (ValueError, TypeError):
                    net_delta = 0.0

                try:
                    l3 = float(
                        entry.get("leave_top3_net_bp")
                        if entry.get("leave_top3_net_bp") is not None
                        else entry.get("L3")
                        if entry.get("L3") is not None
                        else "nan"
                    )
                except (ValueError, TypeError):
                    l3 = float("nan")
                try:
                    pf = float(
                        entry.get("oos_pf")
                        if entry.get("oos_pf") is not None
                        else entry.get("PF")
                        if entry.get("PF") is not None
                        else entry.get("pf")
                        if entry.get("pf") is not None
                        else "nan"
                    )
                except (ValueError, TypeError):
                    pf = float("nan")

                rule_id = (
                    entry.get("rule_id")
                    or entry.get("hypothesis_id")
                    or entry.get("experiment_id")
                    or f"RULE_{total_scanned}"
                )
                rule_type = entry.get("rule_type", "ENTRY_VETO")

                conds_list = parse_executable_conditions(entry)
                # Fallback to catalog if conditions are not embedded in ledger record
                if not conds_list and catalog and rule_id in catalog:
                    cat_entry = catalog[rule_id]
                    conds_list = parse_executable_conditions(cat_entry)
                    if "rule_type" in cat_entry:
                        rule_type = cat_entry["rule_type"]

                if not conds_list:
                    continue

                feats = entry.get("features") or [c["feature"] for c in conds_list]
                raw_candidates.append({
                    "rule_id": str(rule_id),
                    "rule_type": str(rule_type),
                    "enabled": True,
                    "condition": conds_list[0],
                    "conditions": conds_list,
                    "features": list(feats) if isinstance(feats, list) else [],
                    "evidence": {
                        "oos_n": oos_n_int,
                        "p_value": p_val,
                        "net_delta_bp": net_delta,
                        "leave_top3_net_bp": l3,
                        "PF": pf,
                    },
                })

    # Deduplicate exact rule_id first (keep highest net)
    best_by_id: Dict[str, Dict[str, Any]] = {}
    for c in raw_candidates:
        rid = c["rule_id"]
        if rid not in best_by_id or c["evidence"]["net_delta_bp"] > best_by_id[rid]["evidence"]["net_delta_bp"]:
            best_by_id[rid] = c
    # Then collapse timestamp clones by (prefix, feature_set) → keep latest
    candidate_rules = dedupe_shadow_candidates_keep_latest(list(best_by_id.values()))

    candidate_rules.sort(key=lambda r: float(r["evidence"]["net_delta_bp"]), reverse=True)

    active_rules: List[Dict[str, Any]] = []
    pinned_rules: List[Dict[str, Any]] = []
    disabled_rules: List[Dict[str, Any]] = []
    audit_files = get_audit_files(mm_dir_p)

    for rule in candidate_rules:
        r_id = rule["rule_id"]
        cat_meta = catalog.get(r_id, {}) if isinstance(catalog, dict) else {}
        is_pin = bool(cat_meta.get("shadow_lane_pin"))
        if r_id in critic_rejected_ids:
            disabled_entry = dict(rule)
            disabled_entry["enabled"] = False
            disabled_entry["reason"] = "REJECTED_BY_CRITIC"
            disabled_entry["disabled_at_jst"] = datetime.now(JST).isoformat()
            disabled_rules.append(disabled_entry)
        elif check_rule_degradation(r_id, audit_files):
            disabled_entry = dict(rule)
            disabled_entry["enabled"] = False
            disabled_entry["reason"] = "DEGRADATION_ROLLBACK"
            disabled_entry["disabled_at_jst"] = datetime.now(JST).isoformat()
            disabled_rules.append(disabled_entry)
        elif is_pin:
            pinned = dict(rule)
            pinned["shadow_lane_pin"] = True
            if cat_meta.get("source_stdout_sha256"):
                pinned["source_stdout_sha256"] = cat_meta["source_stdout_sha256"]
            pinned_rules.append(pinned)
        else:
            if len(active_rules) < max_rules:
                active_rules.append(rule)

    # Pinned SHADOW rules (e.g. CSR539_ADVERSE_VETO_GATE) always promote ahead of ranked set
    active_rules = pinned_rules + active_rules

    existing_data: Optional[Dict[str, Any]] = None
    if config_p.exists():
        try:
            with config_p.open("r", encoding="utf-8") as f:
                existing_data = json.load(f)
        except Exception:
            existing_data = None

    existing_active = list((existing_data or {}).get("active_rules") or [])
    # Candidates=0 must not wipe InventoryHazard observe pins (critic-rejected still excluded)
    active_rules = merge_inventory_hazard_pins(
        active_rules,
        existing_active=existing_active,
        catalog=catalog if isinstance(catalog, dict) else {},
        critic_rejected_ids=critic_rejected_ids,
    )

    if existing_data is not None:
        existing_disabled = existing_data.get("disabled_rules", [])
        if _rules_are_equal(existing_active, active_rules) and _rules_are_equal(existing_disabled, disabled_rules):
            summary = {
                "total_scanned": total_scanned,
                "pass_records": pass_count,
                "executable_candidates": len(candidate_rules),
                "active_rules_count": len(active_rules),
                "disabled_rules_count": len(disabled_rules),
                "status": "NO_CHANGE",
            }
            return False, summary

    config_p.parent.mkdir(parents=True, exist_ok=True)
    now_jst_str = datetime.now(JST).isoformat()

    new_doc = {
        "schema_version": "1.0",
        "target_env": "UNIFIED_DRYRUN_SHADOW",
        "governance_lock": {
            "WIRE": "NO",
            "ENFORCE": 0,
            "LIVE": "OFF",
            "AUTO_APPLY_LIVE": False,
        },
        "quarantine": {
            "legacy_pre_honest": True,
            "promotion_gate": "v2",
            "promote_verdict": VERDICT_VERIFIED_PASS_V2,
        },
        "updated_at_jst": now_jst_str,
        "active_rules": active_rules,
        "disabled_rules": disabled_rules,
    }

    assert (
        WIRE == "NO"
        and ENFORCE == 0
        and LIVE == "OFF"
        and AUTO_APPLY_LIVE is False
    ), "GOVERNANCE_VIOLATION"
    assert new_doc["governance_lock"]["LIVE"] == "OFF", "GOVERNANCE_VIOLATION"
    assert new_doc["governance_lock"]["AUTO_APPLY_LIVE"] is False, "GOVERNANCE_VIOLATION"

    tmp_path = config_p.parent / f".{config_p.name}.tmp"
    with tmp_path.open("w", encoding="utf-8") as f:
        json.dump(new_doc, f, indent=2, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())

    with tmp_path.open("r", encoding="utf-8") as f:
        verified_data = json.load(f)
        assert verified_data.get("target_env") == "UNIFIED_DRYRUN_SHADOW"
        assert verified_data.get("governance_lock", {}).get("LIVE") == "OFF"
        assert verified_data.get("governance_lock", {}).get("AUTO_APPLY_LIVE") is False

    os.replace(tmp_path, config_p)

    summary = {
        "total_scanned": total_scanned,
        "pass_records": pass_count,
        "executable_candidates": len(candidate_rules),
        "active_rules_count": len(active_rules),
        "disabled_rules_count": len(disabled_rules),
        "status": "UPDATED",
    }
    return True, summary


def main() -> None:
    parser = argparse.ArgumentParser(description="24/7 Autonomous Research & Shadow Rule Sync Controller")
    parser.add_argument("--once", action="store_true", help="Execute sync once and exit")
    parser.add_argument("--daemon", action="store_true", help="Execute continuous loop")
    parser.add_argument("--interval-sec", type=float, default=300.0, help="Loop interval seconds")
    parser.add_argument("--ledger-path", type=str, default=str(ROOT / "data" / "audit" / "experiment_ledger.jsonl"))
    parser.add_argument("--config-path", type=str, default=str(ROOT / "data" / "config" / "active_shadow_rules.json"))
    parser.add_argument("--catalog-path", type=str, default=str(ROOT / "data" / "config" / "rule_catalog.json"))
    parser.add_argument("--critic-rejected-path", type=str, default=str(ROOT / "data" / "audit" / "critic_rejected_rules.json"))
    parser.add_argument("--mm-research-dir", type=str, default=str(ROOT / "data" / "mm_research"))
    parser.add_argument("--max-rules", type=int, default=5)

    args = parser.parse_args()

    assert (
        WIRE == "NO"
        and ENFORCE == 0
        and LIVE == "OFF"
        and AUTO_APPLY_LIVE is False
    ), "GOVERNANCE_VIOLATION"

    print(f"[GOVERNANCE] WIRE={WIRE} ENFORCE={ENFORCE} LIVE={LIVE} AUTO_APPLY_LIVE={AUTO_APPLY_LIVE}")

    if args.daemon:
        print(f"[DAEMON_START] interval_sec={args.interval_sec} ledger={args.ledger_path} config={args.config_path}")
        while True:
            updated, summary = sync_ledger_to_shadow_rules(
                ledger_path=args.ledger_path,
                config_path=args.config_path,
                mm_research_dir=args.mm_research_dir,
                max_rules=args.max_rules,
                catalog_path=args.catalog_path,
                critic_rejected_path=args.critic_rejected_path,
            )
            print(
                f"[SYNC_CYCLE] Scanned={summary['total_scanned']} "
                f"PASS={summary['pass_records']} "
                f"Candidates={summary['executable_candidates']} "
                f"Active={summary['active_rules_count']} "
                f"Disabled={summary['disabled_rules_count']} "
                f"Status={summary['status']}"
            )
            time.sleep(args.interval_sec)
    else:
        updated, summary = sync_ledger_to_shadow_rules(
            ledger_path=args.ledger_path,
            config_path=args.config_path,
            mm_research_dir=args.mm_research_dir,
            max_rules=args.max_rules,
            catalog_path=args.catalog_path,
            critic_rejected_path=args.critic_rejected_path,
        )
        print(
            f"[SYNC_LEDGER] Scanned={summary['total_scanned']} "
            f"PASS={summary['pass_records']} "
            f"Candidates={summary['executable_candidates']} "
            f"Active={summary['active_rules_count']} "
            f"Disabled={summary['disabled_rules_count']} "
            f"Status={summary['status']}"
        )


if __name__ == "__main__":
    main()
