# -*- coding: utf-8 -*-
"""200ms liveparity_tape row schema — Fail-Loud on missing/invalid fields.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Sequence, Tuple

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

REQUIRED_SCALAR_KEYS: Tuple[str, ...] = (
    "wall_ms",
    "ts_jst",
    "bb",
    "ba",
    "mid",
    "bb_sz",
    "ba_sz",
    "spread_bp",
    "micro_skew_bp",
)
REQUIRED_LIST_KEYS: Tuple[str, ...] = ("bids_top", "asks_top", "prints")
FORBIDDEN_FEATURE_PREFIXES: Tuple[str, ...] = (
    "fwd_",
    "label_",
    "target_",
    "future_",
    "y_",
    "ae_",
    "realized_",
    "mfe_",
    "mae_",
)


class TapeSchemaError(ValueError):
    """Raised when a tape row fails schema validation (Fail-Loud)."""


def _as_float(name: str, value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise TapeSchemaError(f"Field '{name}' not float-coercible: {value!r}") from exc


def validate_level_list(name: str, levels: Any, *, expect_len: int = 5) -> List[Dict[str, float]]:
    if not isinstance(levels, list):
        raise TapeSchemaError(f"Field '{name}' must be a list, got {type(levels).__name__}")
    if len(levels) < 1:
        raise TapeSchemaError(f"Field '{name}' empty")
    out: List[Dict[str, float]] = []
    for i, lvl in enumerate(levels[:expect_len]):
        if not isinstance(lvl, Mapping):
            raise TapeSchemaError(f"{name}[{i}] must be object with price/size")
        if "price" not in lvl or "size" not in lvl:
            raise TapeSchemaError(f"{name}[{i}] missing price/size keys")
        out.append({"price": _as_float(f"{name}.price", lvl["price"]),
                    "size": _as_float(f"{name}.size", lvl["size"])})
    return out


def validate_prints(prints: Any) -> List[Dict[str, Any]]:
    if prints is None:
        return []
    if not isinstance(prints, list):
        raise TapeSchemaError(f"'prints' must be a list, got {type(prints).__name__}")
    out: List[Dict[str, Any]] = []
    for i, p in enumerate(prints):
        if not isinstance(p, Mapping):
            raise TapeSchemaError(f"prints[{i}] must be object")
        for k in ("side", "price", "size"):
            if k not in p:
                raise TapeSchemaError(f"prints[{i}] missing '{k}'")
        side = str(p["side"]).upper()
        if side not in ("BUY", "SELL"):
            raise TapeSchemaError(f"prints[{i}].side invalid: {side}")
        out.append(
            {
                "side": side,
                "price": _as_float("prints.price", p["price"]),
                "size": _as_float("prints.size", p["size"]),
            }
        )
    return out


def validate_tape_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Validate one JSONL object; return normalized dict. Fail-Loud on gaps."""
    if not isinstance(row, Mapping):
        raise TapeSchemaError(f"Row must be mapping, got {type(row).__name__}")
    missing = [k for k in REQUIRED_SCALAR_KEYS if k not in row]
    if missing:
        raise TapeSchemaError(f"Missing required scalar keys: {missing}")
    for k in REQUIRED_LIST_KEYS:
        if k not in row:
            raise TapeSchemaError(f"Missing required list key: {k}")

    wall_ms = row["wall_ms"]
    try:
        wall_ms_i = int(wall_ms)
    except (TypeError, ValueError) as exc:
        raise TapeSchemaError(f"wall_ms not int-coercible: {wall_ms!r}") from exc
    if wall_ms_i <= 0:
        raise TapeSchemaError(f"wall_ms must be positive, got {wall_ms_i}")

    mid = _as_float("mid", row["mid"])
    if mid <= 0:
        raise TapeSchemaError(f"mid must be > 0, got {mid}")

    return {
        "wall_ms": wall_ms_i,
        "ts_jst": str(row["ts_jst"]),
        "sim_model": str(row.get("sim_model") or ""),
        "bb": _as_float("bb", row["bb"]),
        "ba": _as_float("ba", row["ba"]),
        "mid": mid,
        "bb_sz": _as_float("bb_sz", row["bb_sz"]),
        "ba_sz": _as_float("ba_sz", row["ba_sz"]),
        "spread_bp": _as_float("spread_bp", row["spread_bp"]),
        "micro_skew_bp": _as_float("micro_skew_bp", row["micro_skew_bp"]),
        "bids_top": validate_level_list("bids_top", row["bids_top"]),
        "asks_top": validate_level_list("asks_top", row["asks_top"]),
        "prints": validate_prints(row["prints"]),
        "liveparity": row.get("liveparity") if isinstance(row.get("liveparity"), Mapping) else {},
    }


def assert_no_leak_feature_name(name: str) -> None:
    n = str(name or "").strip().lower()
    for p in FORBIDDEN_FEATURE_PREFIXES:
        if n.startswith(p) or n == p.rstrip("_"):
            raise TapeSchemaError(
                f"LEAKAGE_DETECTED: feature name '{name}' matches forbidden prefix '{p}'"
            )


def assert_no_leak_feature_names(names: Sequence[str]) -> None:
    for name in names:
        assert_no_leak_feature_name(name)
