#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Map raw SEVA EV onto realized maker PnL (intercept shift).

Raw LightGBM EV sits around −0.3bp (TF2BP) / −1.0bp (SpreadCaptureMM).
A −0.5bp absolute veto therefore fires on typical ticks, not disasters.
calibrated = slope * raw + offset, offset = realized_mean − raw_mean.
Missing table → None (LIVE overlay fail-open, does not use raw −0.5).
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Optional

DEFAULT_PATH = Path("/home/azureuser/antigravity/data/mm_research/seva/ev_calibrator.json")
DEFAULT_SLOPE = 1.0


class SevaEvCalibrator:
    def __init__(self, path: Optional[str] = None) -> None:
        self.path = Path(path) if path else DEFAULT_PATH
        self.table: Dict[str, Dict[str, Any]] = {}
        self.slope = DEFAULT_SLOPE
        self.loaded = False
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return
        self.slope = float(data.get("slope") or DEFAULT_SLOPE)
        strats = data.get("strategies") or {}
        if isinstance(strats, dict):
            self.table = strats
            self.loaded = True

    def calibrate(self, strategy: str, raw_ev_bp: Optional[float]) -> Optional[float]:
        if raw_ev_bp is None or not self.loaded:
            return None
        row = self.table.get(strategy)
        if not row:
            return None
        try:
            offset = float(row["offset_bp"])
        except (KeyError, TypeError, ValueError):
            return None
        return round(self.slope * float(raw_ev_bp) + offset, 4)
