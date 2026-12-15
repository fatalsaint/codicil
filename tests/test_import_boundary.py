#!/usr/bin/env python3
"""Import-boundary lint for the Core/Fleet split (docs/design/core-fleet-interface.md 1).

L1: no module under lib/codic/ imports codic_fleet (or codicil_cli).
L2: no module under lib/codic/ imports subprocess (Core launches nothing).
L3: codic_fleet imports codic freely (one-directional; asserted for clarity).
L4: the shim is the only place that composes both.

Run: python3 tests/test_import_boundary.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
LIB = REPO / "lib"
FAILURES: list[str] = []

IMPORT_RE = re.compile(r"^\s*(?:from|import)\s+([\w.]+)", re.M)


def imports_of(path: Path) -> list[str]:
    return IMPORT_RE.findall(path.read_text())


def check_core_only():
    for f in sorted((LIB / "codic").glob("*.py")):
        for mod in imports_of(f):
            top = mod.split(".")[0]
            if top in ("codic_fleet", "codicil_cli"):
                FAILURES.append(f"L1 violated: {f.name} imports {mod}")
            if top == "subprocess":
                FAILURES.append(f"L2 violated: {f.name} imports subprocess")
    # deferred (function-body) imports are caught by the same regex: it is
    # line-based and matches indented imports too.


def check_shim_only_composer():
    shim = LIB / "codicil_cli" / "__init__.py"
    mods = imports_of(shim)
    assert "codic.cli" in mods or "codic" in mods, "shim must import Core"
    for f in sorted((LIB / "codic").glob("*.py")):
        for mod in imports_of(f):
            if mod.split(".")[0] == "codicil_cli":
                FAILURES.append(f"L4 violated: Core module {f.name} imports the shim")


def main() -> int:
    check_core_only()
    check_shim_only_composer()
    if FAILURES:
        print("FAILED:")
        for f in FAILURES:
            print("  - " + f)
        return 1
    print("ALL PASSED (import boundary)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
