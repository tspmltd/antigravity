# -*- coding: utf-8 -*-
"""Persistent auto Spec registry (jsonl) + promotions_pending.json.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from scripts.research.tape_feature_lab.auto_gen.grammar import ComboSpec

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

DEFAULT_OUT_DIR = (
    Path(__file__).resolve().parents[4] / "data" / "mm_research" / "tape_feature_lab"
)
DEFAULT_REGISTRY_PATH = DEFAULT_OUT_DIR / "auto_specs.jsonl"
DEFAULT_PROMOTIONS_PATH = DEFAULT_OUT_DIR / "promotions_pending.json"

_LOCK = threading.Lock()


def _ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def load_specs(path: Path = DEFAULT_REGISTRY_PATH) -> List[ComboSpec]:
    if not path.exists():
        return []
    out: List[ComboSpec] = []
    # last write wins per name
    by_name: Dict[str, ComboSpec] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            doc = json.loads(line)
        except json.JSONDecodeError:
            continue
        spec = ComboSpec.from_dict(doc)
        if spec.name:
            by_name[spec.name] = spec
    out = list(by_name.values())
    return out


def list_active_specs(path: Path = DEFAULT_REGISTRY_PATH) -> List[ComboSpec]:
    return [s for s in load_specs(path) if s.status == "active" and s.origin == "auto"]


def upsert_specs(
    specs: Iterable[ComboSpec],
    path: Path = DEFAULT_REGISTRY_PATH,
) -> None:
    """Rewrite registry with upserts by name (compact snapshot style)."""
    with _LOCK:
        by_name: Dict[str, ComboSpec] = {s.name: s for s in load_specs(path)}
        for s in specs:
            by_name[s.name] = s
        _ensure_parent(path)
        tmp = path.with_suffix(path.suffix + ".tmp")
        with tmp.open("w", encoding="utf-8") as fh:
            for name in sorted(by_name.keys()):
                fh.write(json.dumps(by_name[name].to_dict(), ensure_ascii=False) + "\n")
        tmp.replace(path)


def get_spec(name: str, path: Path = DEFAULT_REGISTRY_PATH) -> Optional[ComboSpec]:
    for s in load_specs(path):
        if s.name == name:
            return s
    return None


def load_promotions(path: Path = DEFAULT_PROMOTIONS_PATH) -> List[dict]:
    if not path.exists():
        return []
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if isinstance(doc, list):
        return doc
    if isinstance(doc, dict):
        return list(doc.get("pending") or [])
    return []


def append_promotion(
    entry: dict,
    path: Path = DEFAULT_PROMOTIONS_PATH,
) -> None:
    """Record CANDIDATE_PROMOTED_FOR_REVIEW. Never applies LIVE/dryrun."""
    with _LOCK:
        pending = load_promotions(path)
        # dedupe by feat|profile|horizon
        key = (
            f"{entry.get('feature')}|{entry.get('profile')}|"
            f"{entry.get('horizon_s')}|{entry.get('spec_hash')}"
        )
        existing = {
            f"{e.get('feature')}|{e.get('profile')}|{e.get('horizon_s')}|{e.get('spec_hash')}"
            for e in pending
        }
        if key not in existing:
            pending.append(dict(entry))
        _ensure_parent(path)
        payload = {
            "governance": {
                "WIRE": "NO",
                "ENFORCE": 0,
                "LIVE": "OFF",
                "AUTO_APPLY_LIVE": False,
            },
            "note": "Human review only; no LIVE/dryrun auto-apply",
            "pending": pending,
        }
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


__all__ = [
    "DEFAULT_OUT_DIR",
    "DEFAULT_REGISTRY_PATH",
    "DEFAULT_PROMOTIONS_PATH",
    "load_specs",
    "list_active_specs",
    "upsert_specs",
    "get_spec",
    "load_promotions",
    "append_promotion",
]
