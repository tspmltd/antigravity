# -*- coding: utf-8 -*-
"""Safe autonomous feature discovery (Phase A/B). No LIVE apply.

WIRE=NO ENFORCE=0 LIVE=OFF AUTO_APPLY_LIVE=False
"""
from __future__ import annotations

WIRE = "NO"
ENFORCE = 0
LIVE = "OFF"
AUTO_APPLY_LIVE = False
assert WIRE == "NO" and ENFORCE == 0 and LIVE == "OFF" and AUTO_APPLY_LIVE is False

from scripts.research.tape_feature_lab.auto_gen.generator import (  # noqa: E402
    MAX_NEW_SPECS_PER_RUN,
    run_discover,
)
from scripts.research.tape_feature_lab.auto_gen.grammar import (  # noqa: E402
    ComboSpec,
    Gate,
    materialize_spec,
    validate_spec,
)
from scripts.research.tape_feature_lab.auto_gen.lifecycle import (  # noqa: E402
    MAX_ACTIVE_AUTO,
    apply_stage1_lifecycle,
    apply_stage2_lifecycle,
)
from scripts.research.tape_feature_lab.auto_gen.registry import (  # noqa: E402
    DEFAULT_REGISTRY_PATH,
    list_active_specs,
    load_specs,
)

__all__ = [
    "WIRE",
    "ENFORCE",
    "LIVE",
    "AUTO_APPLY_LIVE",
    "ComboSpec",
    "Gate",
    "validate_spec",
    "materialize_spec",
    "run_discover",
    "MAX_NEW_SPECS_PER_RUN",
    "MAX_ACTIVE_AUTO",
    "apply_stage1_lifecycle",
    "apply_stage2_lifecycle",
    "DEFAULT_REGISTRY_PATH",
    "list_active_specs",
    "load_specs",
]
