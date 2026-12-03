#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/research/audit_agent_work.py — Agy Strict Governance & Integrity Auditor.

Auto-Audit Gates:
  a. Safety Lock Check: Verify that scripts/research/*.py and tape_feature_lab/**/*.py
     contain required safety locks (WIRE == "NO" / ENFORCE == 0 / LIVE == "OFF").
  b. Future Leakage AST Check: Inspect feature definitions in those scripts
     for forbidden leak prefixes ('fwd_', 'y_', 'label_', 'realized_', 'ae_', 'mfe_', 'mae_').
  c. Experiment Ledger Check: Validate that all lines in data/audit/experiment_ledger.jsonl
     are valid JSON and that NO record has OOS_N < 30 with verdict == 'PASS'.
  d. Anti-Exaggeration Check: Ensure forbidden hyperbolic words ('驚異的', '圧倒的', '完璧', '劇的', '大成功')
     are NOT present in reports and ledger texts.
  e. v2 Ledger & Economic Realism Gate: schema>=2 (or post-cutover) PASS must satisfy
     Honest exec / Train∧OOS / 5-Fold WF≥4/5 / 3×3 plateau / absolute profit / multiple testing.
     Pre-cutover PASS counted as legacy_pre_honest_count (Gate c only; no rewrite).
  f. Sentinel / Elite Integrity: unified_critic_sentinel Audit 5–7 methods exist;
     ELITE_ACTIVE_STRATEGIES is length 9 and contains no CH_* clones;
     tape_feature_lab scorecards pass WIRE/LIVE/N<30-PASS checks.

Exit Codes:
  0: AUDIT_PASSED
  1: AUDIT_FAILED
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

_ROOT = Path(__file__).resolve().parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

# Safety lock for this auditor itself
WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY is False, "GOVERNANCE_VIOLATION"

from scripts.research.governance_v2_gates import (
    evaluate_v2_gates,
    is_pass_verdict,
    is_v2_scope,
)

# Forbidden Future Leak Prefixes
FORBIDDEN_LEAK_PREFIXES = (
    "fwd_",
    "y_",
    "label_",
    "realized_",
    "ae_",
    "mfe_",
    "mae_",
)

# Forbidden Exaggeration Words
FORBIDDEN_EXAGGERATION_WORDS = (
    "驚異的",
    "圧倒的",
    "完璧",
    "劇的",
    "大成功",
)

FEATURE_VAR_NAMES = {
    "feature_cols",
    "features",
    "feature_names",
    "feat_cols",
    "input_cols",
    "predictors",
    "covariates",
    "features_list",
    "x_cols",
    "model_features",
}

REQUIRED_SENTINEL_AUDIT_METHODS = (
    "audit_head_digest_freshness",
    "audit_clone_inflation",
    "audit_sim_model_integrity",
    "audit_tape_feature_lab",
)
ELITE_EXPECTED_N = 9  # GO 2026-12-01: +MS1x2_PROT_MODEL_D pure-add
SCORECARD_TTL_HOURS = 36.0
# schema.py defines the deny-list literals; skip Gate b there to avoid false positives.
GATE_B_SKIP_NAMES = {"audit_agent_work.py", "schema.py"}


def iter_research_py_files(scripts_dir: Path) -> List[Path]:
    """Top-level research scripts + tape_feature_lab package."""
    files = list(scripts_dir.glob("*.py"))
    lab = scripts_dir / "tape_feature_lab"
    if lab.is_dir():
        files.extend(lab.rglob("*.py"))
    # de-dupe, skip __pycache__
    out: List[Path] = []
    seen = set()
    for p in sorted(files):
        if "__pycache__" in p.parts:
            continue
        key = str(p.resolve())
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


# ==============================================================================
# Gate a: Safety Lock Check
# ==============================================================================
def check_safety_locks(scripts_dir: Path) -> List[Dict[str, Any]]:
    violations = []
    for py_file in iter_research_py_files(scripts_dir):
        # Skip this audit script itself from external lock check (it already has it)
        if py_file.name == "audit_agent_work.py":
            continue
        try:
            content = py_file.read_text(encoding="utf-8", errors="replace")
            # Check for governance lock pattern
            has_wire = ("WIRE" in content) and ("NO" in content or "False" in content)
            has_enforce = ("ENFORCE" in content) and ("0" in content)
            has_assert = ("assert" in content) and ("WIRE" in content)

            if not (has_wire and has_enforce and has_assert):
                violations.append({
                    "file": str(py_file),
                    "error": "Missing mandatory safety lock assertion: assert WIRE == 'NO' and ENFORCE == 0 ...",
                })
        except Exception as e:
            violations.append({
                "file": str(py_file),
                "error": f"Failed to read file: {e}",
            })
    return violations


# ==============================================================================
# Gate b: Future Leakage AST Check
# ==============================================================================
class FutureLeakVisitor(ast.NodeVisitor):
    def __init__(self, file_path: Path, source_lines: List[str]) -> None:
        self.file_path = file_path
        self.source_lines = source_lines
        self.violations: List[Dict[str, Any]] = []

    def _check_string(self, s: str, node: ast.AST, context: str) -> None:
        s_lower = s.strip().lower()
        for prefix in FORBIDDEN_LEAK_PREFIXES:
            if s_lower.startswith(prefix) or s_lower == prefix.rstrip("_"):
                line_no = getattr(node, "lineno", 0)
                snippet = self.source_lines[line_no - 1].strip() if 0 < line_no <= len(self.source_lines) else ""
                self.violations.append({
                    "file": str(self.file_path),
                    "line": line_no,
                    "leak_symbol": s,
                    "prefix": prefix,
                    "context": context,
                    "snippet": snippet,
                })
                break

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            target_name = ""
            if isinstance(target, ast.Name):
                target_name = target.id
            elif isinstance(target, ast.Attribute):
                target_name = target.attr

            is_feature_var = any(
                fv in target_name.lower() for fv in FEATURE_VAR_NAMES
            ) or target_name.lower().endswith("_features")

            if is_feature_var:
                if isinstance(node.value, (ast.List, ast.Tuple, ast.Set)):
                    for elt in node.value.elts:
                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                            self._check_string(
                                elt.value, elt, f"Feature list assignment: '{target_name}'"
                            )

        if isinstance(node.value, ast.Dict):
            for k, v in zip(node.value.keys, node.value.values):
                if isinstance(k, ast.Constant) and str(k.value).lower() in ("features", "feature_cols", "features_list"):
                    if isinstance(v, (ast.List, ast.Tuple, ast.Set)):
                        for elt in v.elts:
                            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                self._check_string(
                                    elt.value, elt, f"Dictionary key '{k.value}'"
                                )

        self.generic_visit(node)


def check_future_leakage_ast(scripts_dir: Path) -> List[Dict[str, Any]]:
    violations = []
    for py_file in iter_research_py_files(scripts_dir):
        if py_file.name in GATE_B_SKIP_NAMES:
            continue
        try:
            content = py_file.read_text(encoding="utf-8", errors="replace")
            lines = content.splitlines()
            tree = ast.parse(content, filename=str(py_file))
            visitor = FutureLeakVisitor(py_file, lines)
            visitor.visit(tree)
            violations.extend(visitor.violations)
        except Exception as e:
            violations.append({
                "file": str(py_file),
                "line": 0,
                "leak_symbol": "PARSE_ERROR",
                "prefix": "N/A",
                "context": f"Failed to parse AST: {e}",
                "snippet": "",
            })
    return violations


def check_force_cross_constant(root_dir: Path) -> List[Dict[str, Any]]:
    """Fail if Stage1/Stage2 FORCE_CROSS_SLIP_BP is relaxed from -1.5."""
    violations: List[Dict[str, Any]] = []
    lab = root_dir / "scripts" / "research" / "tape_feature_lab"
    expected = -1.5
    for rel in ("stage1_ic.py", "stage2_strategy.py"):
        path = lab / rel
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        # Prefer importing constant when possible; regex fallback for audit speed
        import re

        m = re.search(r"FORCE_CROSS_SLIP_BP\s*=\s*([-\d.]+)", text)
        if not m:
            # stage2 may import from stage1 — OK if import present
            if "FORCE_CROSS_SLIP_BP" in text:
                continue
            violations.append({
                "check": "force_cross_missing",
                "error": f"{rel}: FORCE_CROSS_SLIP_BP not found",
            })
            continue
        val = float(m.group(1))
        if abs(val - expected) > 1e-9:
            violations.append({
                "check": "force_cross_relaxed",
                "error": f"{rel}: FORCE_CROSS_SLIP_BP={val} (want {expected})",
            })
    return violations


def check_tape_feature_lab_scorecards(root_dir: Path) -> List[Dict[str, Any]]:
    """Scorecard JSON: WIRE/LIVE meta, no PASS with N<30, no leak feature names."""
    from datetime import datetime, timedelta, timezone

    violations: List[Dict[str, Any]] = []
    violations.extend(check_force_cross_constant(root_dir))
    out_dir = root_dir / "data" / "mm_research" / "tape_feature_lab"
    if not out_dir.is_dir():
        return violations
    JST = timezone(timedelta(hours=9))
    now = datetime.now(JST)
    cards = sorted(out_dir.glob("stage*_scorecard_*.json"))
    if not cards:
        return violations
    # Latest by mtime among stage1 and stage2
    latest = max(cards, key=lambda p: p.stat().st_mtime)
    age_h = (now.timestamp() - latest.stat().st_mtime) / 3600.0
    if age_h > SCORECARD_TTL_HOURS:
        violations.append({
            "check": "tape_feature_lab_ttl",
            "error": (
                f"Latest scorecard {latest.name} age={age_h:.1f}h "
                f"> TTL={SCORECARD_TTL_HOURS}h"
            ),
        })
    leak_prefixes = ("fwd_", "y_", "label_", "realized_", "ae_", "mfe_", "mae_", "future_")
    for path in cards[-20:]:  # recent window only
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            violations.append({
                "check": "tape_feature_lab_scorecard_parse",
                "error": f"{path.name}: {e}",
            })
            continue
        gov = doc.get("governance") or {}
        if gov:
            if gov.get("WIRE") != "NO":
                violations.append({
                    "check": "tape_feature_lab_wire",
                    "error": f"{path.name}: WIRE={gov.get('WIRE')} (want NO)",
                })
            if gov.get("LIVE") != "OFF":
                violations.append({
                    "check": "tape_feature_lab_live",
                    "error": f"{path.name}: LIVE={gov.get('LIVE')} (want OFF)",
                })
            if gov.get("ENFORCE") not in (0, "0"):
                violations.append({
                    "check": "tape_feature_lab_enforce",
                    "error": f"{path.name}: ENFORCE={gov.get('ENFORCE')}",
                })
        n_feat = doc.get("n_features")
        if n_feat is not None and int(n_feat) > 80:
            violations.append({
                "check": "tape_feature_lab_n_features",
                "error": f"{path.name}: n_features={n_feat}>80",
            })
        peak = doc.get("peak_rss_mb")
        if peak is not None and float(peak) > 1536.0:
            violations.append({
                "check": "tape_feature_lab_rss",
                "error": f"{path.name}: peak_rss_mb={peak}>1536",
            })
        for row in doc.get("results") or []:
            feat = str(row.get("feature") or "")
            fl = feat.lower()
            if any(fl.startswith(p) for p in leak_prefixes):
                violations.append({
                    "check": "tape_feature_lab_leak",
                    "error": f"{path.name}: leak feature `{feat}`",
                })
            if feat.startswith("auto_"):
                origin = str(row.get("origin") or "")
                if origin and origin != "auto":
                    violations.append({
                        "check": "tape_feature_lab_auto_origin",
                        "error": f"{path.name}: auto feat origin={origin!r}",
                    })
            # Stage2 hyp rows
            if row.get("OOS_pass") is True:
                oos = row.get("OOS") or {}
                n = int(oos.get("N") or 0)
                if n < 30:
                    violations.append({
                        "check": "tape_feature_lab_hardcoded_kpi",
                        "error": f"{path.name}: OOS_pass with N={n}<30 hyp={row.get('hypothesis_id')}",
                    })
            for h in row.get("horizons") or []:
                if h.get("OOS_pass") is True:
                    oos = h.get("OOS") or {}
                    n = int(oos.get("N") or 0)
                    if n < 30:
                        violations.append({
                            "check": "tape_feature_lab_hardcoded_kpi",
                            "error": f"{path.name}: Stage1 OOS_pass N={n}<30 feat={feat}",
                        })
    # promotions must not request LIVE apply
    promo = out_dir / "promotions_pending.json"
    if promo.exists():
        try:
            doc = json.loads(promo.read_text(encoding="utf-8"))
            gov = doc.get("governance") or {}
            if gov.get("AUTO_APPLY_LIVE") is True or gov.get("LIVE") not in (
                None,
                "OFF",
            ):
                if gov.get("LIVE") not in (None, "OFF") or gov.get("AUTO_APPLY_LIVE") is True:
                    violations.append({
                        "check": "tape_feature_lab_promo_live",
                        "error": f"promotions_pending LIVE flags: {gov}",
                    })
        except Exception as e:
            violations.append({
                "check": "tape_feature_lab_promo_parse",
                "error": str(e),
            })
    # active specs must not carry unresolved causal_fail notes
    specs_path = out_dir / "auto_specs.jsonl"
    if specs_path.exists():
        for line in specs_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                spec = json.loads(line)
            except Exception:
                continue
            if str(spec.get("status")) == "active" and "causal_fail" in str(
                spec.get("note") or ""
            ).lower():
                violations.append({
                    "check": "tape_feature_lab_causal_active",
                    "error": f"active causal_fail note: {spec.get('name')}",
                })
    return violations


# ==============================================================================
# Gate c: Experiment Ledger Integrity & OOS_N < 30 Gate
# ==============================================================================
def check_experiment_ledger(ledger_path: Path) -> Tuple[List[Dict[str, Any]], int]:
    violations = []
    valid_count = 0

    if not ledger_path.exists():
        return violations, 0

    with ledger_path.open("r", encoding="utf-8", errors="replace") as f:
        for line_num, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue

            try:
                entry = json.loads(line)
                valid_count += 1
            except Exception as e:
                violations.append({
                    "line": line_num,
                    "error": f"Invalid JSON syntax on line {line_num}: {e}",
                })
                continue

            # Check OOS_N < 30 PASS violation
            verdict = str(entry.get("verdict") or "").upper()
            n = (
                entry.get("oos_sample_size_n")
                or entry.get("n_oos")
                or entry.get("oos_n")
                or entry.get("total_samples")
                or entry.get("samples")
                or 0
            )

            if verdict == "PASS" and int(n) < 30:
                violations.append({
                    "line": line_num,
                    "experiment_id": entry.get("hypothesis_id") or entry.get("experiment_id") or f"line_{line_num}",
                    "error": f"Sample size violation: verdict='PASS' with OOS_N={n} (< 30 mandatory minimum)",
                })

    return violations, valid_count


# ==============================================================================
# Gate d: Anti-Exaggeration Words Check
# ==============================================================================
def check_exaggeration_words(target_paths: List[Path]) -> List[Dict[str, Any]]:
    violations = []
    for p in target_paths:
        if not p.exists():
            continue
        files_to_check = [p] if p.is_file() else list(p.glob("**/*"))
        for f in files_to_check:
            # Skip binary files or cache
            if f.is_dir() or "__pycache__" in str(f) or f.suffix in (".pyc", ".parquet", ".pkl", ".png"):
                continue
            # Skip audit scripts, rules definitions, and governance specification definitions that list the words
            if f.name in ("audit_agent_work.py", "AGY_STRICT_GOVERNANCE_SPEC.md", "00_agy_strict_governance.mdc", "00_anti_fabrication.mdc"):
                continue
            try:
                content = f.read_text(encoding="utf-8", errors="replace")
                for w in FORBIDDEN_EXAGGERATION_WORDS:
                    if w in content:
                        # find line
                        for line_no, line in enumerate(content.splitlines(), 1):
                            if w in line:
                                violations.append({
                                    "file": str(f),
                                    "line": line_no,
                                    "word": w,
                                    "snippet": line.strip()[:100],
                                })
            except Exception:
                pass
    return violations


# ==============================================================================
# Gate e: v2 Ledger & Economic Realism Gate
# ==============================================================================
def check_v2_ledger_economic_realism(
    ledger_path: Path,
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Apply Gate e to v2-scope PASS only; count legacy_pre_honest separately."""
    violations: List[Dict[str, Any]] = []
    stats = {
        "total_pass": 0,
        "v2_pass": 0,
        "v2_pass_ok": 0,
        "legacy_pre_honest_count": 0,
    }
    if not ledger_path.exists():
        return violations, stats

    with ledger_path.open("r", encoding="utf-8", errors="replace") as f:
        for line_num, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                entry = json.loads(line)
            except Exception:
                continue
            if not is_pass_verdict(entry):
                continue
            stats["total_pass"] += 1
            if not is_v2_scope(entry):
                stats["legacy_pre_honest_count"] += 1
                continue
            stats["v2_pass"] += 1
            ok, reasons = evaluate_v2_gates(entry)
            if ok:
                stats["v2_pass_ok"] += 1
                continue
            hyp = (
                entry.get("hypothesis_id")
                or entry.get("experiment_id")
                or f"line_{line_num}"
            )
            violations.append({
                "line": line_num,
                "experiment_id": hyp,
                "error": "Gate e v2 FAIL: " + "; ".join(reasons),
            })
    return violations, stats


# ==============================================================================
# Gate f: Sentinel Audit 5–7 + Elite allowlist integrity
# ==============================================================================
def check_sentinel_and_elite_integrity(root_dir: Path) -> List[Dict[str, Any]]:
    """Lightweight static checks — no ledger mutation, no service touch."""
    violations: List[Dict[str, Any]] = []
    sentinel_path = root_dir / "scripts" / "research" / "unified_critic_sentinel.py"
    if not sentinel_path.exists():
        violations.append({
            "check": "sentinel_file",
            "error": f"missing {sentinel_path}",
        })
        return violations

    try:
        tree = ast.parse(sentinel_path.read_text(encoding="utf-8"), filename=str(sentinel_path))
    except SyntaxError as exc:
        violations.append({
            "check": "sentinel_parse",
            "error": f"syntax error: {exc}",
        })
        return violations

    method_names: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef):
            method_names.add(node.name)
    for req in REQUIRED_SENTINEL_AUDIT_METHODS:
        if req not in method_names:
            violations.append({
                "check": "sentinel_method",
                "error": f"missing required method {req}",
            })

    # ELITE_ACTIVE_STRATEGIES via AST (avoid importing heavy platform deps)
    platform_path = (
        root_dir / "antigravity" / "quant_pipeline" / "run_unified_dryrun_platform.py"
    )
    if not platform_path.exists():
        violations.append({
            "check": "elite_file",
            "error": f"missing {platform_path}",
        })
        return violations
    try:
        ptree = ast.parse(platform_path.read_text(encoding="utf-8"), filename=str(platform_path))
    except SyntaxError as exc:
        violations.append({
            "check": "elite_parse",
            "error": f"syntax error: {exc}",
        })
        return violations

    elite_vals: List[str] = []
    for node in ptree.body:
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id != "ELITE_ACTIVE_STRATEGIES":
                continue
            if isinstance(node.value, (ast.Tuple, ast.List)):
                for elt in node.value.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        elite_vals.append(elt.value)
        elif isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "ELITE_ACTIVE_STRATEGIES":
                    if isinstance(node.value, (ast.Tuple, ast.List)):
                        for elt in node.value.elts:
                            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                elite_vals.append(elt.value)

    if len(elite_vals) != ELITE_EXPECTED_N:
        violations.append({
            "check": "elite_count",
            "error": f"ELITE_ACTIVE_STRATEGIES n={len(elite_vals)} expected={ELITE_EXPECTED_N}",
        })
    ch = [s for s in elite_vals if s.startswith("CH_")]
    if ch:
        violations.append({
            "check": "elite_ch",
            "error": f"ELITE_ACTIVE_STRATEGIES contains CH_* clones: {ch}",
        })
    violations.extend(check_tape_feature_lab_scorecards(root_dir))
    return violations


# ==============================================================================
# Main Orchestrator
# ==============================================================================
def main() -> int:
    ap = argparse.ArgumentParser(description="Agy Platform Strict Anti-Fabrication Auditor")
    ap.add_argument("--root", default=None, help="Agy project root directory")
    args = ap.parse_args()

    root_dir = Path(args.root) if args.root else Path(__file__).resolve().parents[2]
    scripts_dir = root_dir / "scripts" / "research"
    ledger_path = root_dir / "data" / "audit" / "experiment_ledger.jsonl"
    docs_dir = root_dir / "docs"

    print("================================================================================")
    print(" [AGY STRICT GOVERNANCE AUDITOR] Starting Comprehensive Compliance Check")
    print("================================================================================")
    print(f" • Target Scripts Dir: {scripts_dir}")
    print(f" • Target Ledger Path: {ledger_path}")
    print()

    has_failure = False

    # 1. Gate a: Safety Lock Check
    lock_violations = check_safety_locks(scripts_dir)
    print(f"[Gate a] Safety Lock Assertion Check (WIRE == 'NO' / ENFORCE == 0):", end=" ")
    if lock_violations:
        print("FAILED")
        has_failure = True
        for v in lock_violations:
            print(f"   ✖ {v['file']}: {v['error']}")
    else:
        py_count = len(iter_research_py_files(scripts_dir))
        print(f"PASSED (All {py_count} scripts verified, incl. tape_feature_lab)")

    # 2. Gate b: Future Leakage AST Check
    leak_violations = check_future_leakage_ast(scripts_dir)
    print(f"[Gate b] Future Information Leakage AST Check ('fwd_', 'y_', etc.):", end=" ")
    if leak_violations:
        print("FAILED")
        has_failure = True
        for v in leak_violations:
            print(f"   ✖ {v['file']}:{v['line']} -> Forbidden symbol '{v['leak_symbol']}' (Prefix: '{v['prefix']}')")
            if v["snippet"]:
                print(f"     Code: {v['snippet']}")
    else:
        print("PASSED (0 future leaks detected)")

    # 3. Gate c: Experiment Ledger Integrity & OOS_N Gate
    ledger_violations, total_entries = check_experiment_ledger(ledger_path)
    print(f"[Gate c] Experiment Ledger Integrity & OOS_N >= 30 Gate:", end=" ")
    if ledger_violations:
        print("FAILED")
        has_failure = True
        for v in ledger_violations:
            print(f"   ✖ Line {v.get('line')}: {v.get('error')}")
    else:
        print(f"PASSED (Verified {total_entries} records; No false PASS below N=30)")

    # 4. Gate d: Anti-Exaggeration Words Check
    exagg_violations = check_exaggeration_words([scripts_dir, ledger_path, docs_dir])
    print(f"[Gate d] Anti-Exaggeration Language Check (Fact-Only Compliance):", end=" ")
    if exagg_violations:
        print("FAILED")
        has_failure = True
        for v in exagg_violations:
            print(f"   ✖ {v['file']}:{v['line']} -> Forbidden word '{v['word']}': {v['snippet']}")
    else:
        print("PASSED (0 hyperbolic words detected)")

    # 5. Gate e: v2 Ledger & Economic Realism
    gate_e, gate_e_stats = check_v2_ledger_economic_realism(ledger_path)
    print(f"[Gate e] v2 Ledger & Economic Realism Gate:", end=" ")
    if gate_e:
        print("FAILED")
        has_failure = True
        for v in gate_e:
            print(f"   ✖ Line {v.get('line')}: {v.get('error')}")
    else:
        print(
            "PASSED "
            f"(v2_pass={gate_e_stats['v2_pass']} ok={gate_e_stats['v2_pass_ok']}; "
            f"legacy_pre_honest_count={gate_e_stats['legacy_pre_honest_count']})"
        )

    # 6. Gate f: Sentinel Audit 5–7 + Elite allowlist
    gate_f = check_sentinel_and_elite_integrity(root_dir)
    print(f"[Gate f] Sentinel Audit5-7 + Elite Allowlist Integrity:", end=" ")
    if gate_f:
        print("FAILED")
        has_failure = True
        for v in gate_f:
            print(f"   ✖ {v.get('check')}: {v.get('error')}")
    else:
        print(
            f"PASSED (methods={list(REQUIRED_SENTINEL_AUDIT_METHODS)}; "
            f"elite_n={ELITE_EXPECTED_N}, no CH_*)"
        )

    print()
    print("================================================================================")
    if has_failure:
        print(" AUDIT_FAILED: Violations detected. Work is REJECTED by governance protocol.")
        print("================================================================================")
        return 1

    print(" AUDIT_PASSED: All gates satisfied. Scientific integrity verified.")
    print("================================================================================")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
