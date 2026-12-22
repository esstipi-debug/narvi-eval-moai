"""Isolated cross-repo bridge helpers for ERP chaos verification (tools-only)."""

from __future__ import annotations

import os
from pathlib import Path

COSTURA_REPO = Path(__file__).resolve().parents[2]
_WORKSPACE_ROOT = COSTURA_REPO.parent
DEFAULT_MELLON_REPO = Path(os.environ.get("NARVI_MELLON_REPO") or str(_WORKSPACE_ROOT / "mellon"))
DEFAULT_KERN_REPO = Path(os.environ.get("NARVI_KERN_PATH") or str(_WORKSPACE_ROOT / "kern"))
DEFAULT_CHAOS_REPO = Path(os.environ.get("NARVI_CHAOS_REPO") or str(_WORKSPACE_ROOT / "erp-chaos-bench"))

__all__ = [
    "COSTURA_REPO",
    "DEFAULT_CHAOS_REPO",
    "DEFAULT_KERN_REPO",
    "DEFAULT_MELLON_REPO",
]
