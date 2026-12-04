# -*- coding: utf-8 -*-
"""Compatibility entry shim (B0.5): the suite lives in tests/offline/test_trust_audit_fixes.py.

Keeps the historical ``python tools/test_trust_audit_fixes.py`` command working; new commands
should call the tests/ path or the unified ``tools/run_offline_suite.py`` entry.
"""
from __future__ import annotations

import runpy
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_TARGET = _ROOT / "tests" / "offline" / "test_trust_audit_fixes.py"
sys.path.insert(0, str(_ROOT / "tools"))
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_TARGET.parent))
runpy.run_path(str(_TARGET), run_name="__main__")
