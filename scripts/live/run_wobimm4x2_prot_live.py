#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Thin launcher → antigravity.quant_pipeline.run_wobimm4x2_prot_live."""
from __future__ import annotations

import os
import sys
from pathlib import Path

AG = Path(os.environ.get("ANTIGRAVITY_ROOT", "/home/azureuser/antigravity"))
sys.path.insert(0, str(AG))

from antigravity.quant_pipeline.run_wobimm4x2_prot_live import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
