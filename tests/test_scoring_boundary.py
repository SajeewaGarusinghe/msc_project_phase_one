"""The analysis runs as the operator only: no arm-side module imports ``scoring`` (plan
section 1; the A4 boundary)."""
from __future__ import annotations

import re
from pathlib import Path

PKG = Path(__file__).resolve().parents[1] / "src" / "provrca_bench"
ARM_SIDE = ["arms", "provrca", "framebench"]
TOP = ["defence.py", "taskview.py", "boundary.py", "verdicts.py", "contracts.py"]


def test_no_arm_module_imports_scoring():
    pat = re.compile(r"^\s*(from\s+provrca_bench\.scoring|import\s+provrca_bench\.scoring|"
                     r"from\s+provrca_bench\s+import\s+.*\bscoring\b)", re.M)
    files = [p for d in ARM_SIDE for p in (PKG / d).glob("*.py")] + [PKG / f for f in TOP]
    offenders = [str(p) for p in files if pat.search(p.read_text())]
    assert not offenders, offenders
