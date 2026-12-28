#!/usr/bin/env python3
"""CLI/package surface split (core-fleet-interface.md 3b).

`codic` (Core) and `codic-fleet` (Fleet) are separate surfaces. Every verb
is registered by exactly one package; `codic-fleet` builds its own parser
and composes nothing from the Core parser; the composed operator surface
(`codic`, via the composition shim) still exposes both so the single-binary
agent contract holds.

Run: python3 tests/test_surface_split.py
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

FAILURES: list[str] = []


def _choices(parser):
    for action in parser._actions:
        if hasattr(action, "choices") and getattr(action, "dest", "") == "cmd":
            return set(action.choices)
    return set()


def t_disjoint_registration():
    """Core and Fleet register disjoint top-level verb sets."""
    import codic.cli as core
    import codic_fleet.cli as fleet
    core_verbs = _choices(core.build_parser()[0])
    fleet_verbs = _choices(fleet.build_parser())
    overlap = core_verbs & fleet_verbs
    assert not overlap, f"verb registered by both packages: {overlap}"
    assert "submit" in core_verbs and "claim" in core_verbs, core_verbs
    assert "run" in fleet_verbs and "doctor" in fleet_verbs, fleet_verbs


def t_fleet_standalone():
    """codic_fleet.__main__ composes nothing from the Core parser: it must
    not import the composition shim, and its parser prog is codic-fleet."""
    import codic_fleet.__main__ as fm
    src = (REPO / "lib" / "codic_fleet" / "__main__.py").read_text()
    assert "codicil_cli" not in src, "__main__ must not use the shim"
    import codic_fleet.cli as fleet
    assert fleet.build_parser().prog == "codic-fleet"
    assert callable(fleet.main)


def t_composed_surface_preserved():
    """The operator/agent single-binary surface (codic) still carries both
    Core and Fleet verbs, so CODIC_BIN keeps working for submit AND
    evidence/resolve in one binary."""
    import codicil_cli
    composed = _choices(codicil_cli.build())
    assert {"submit", "claim", "verdict"} <= composed, composed
    assert {"run", "status", "doctor", "evidence", "resolve"} <= composed, composed


def t_fleet_cli_no_core_parser():
    """codic_fleet.cli must not import codic.cli.build_parser (it builds its
    own root); reusing Core helper FUNCTIONS is allowed."""
    src = (REPO / "lib" / "codic_fleet" / "cli.py").read_text()
    assert "build_parser" in src                       # its own
    assert "from codic.cli import" in src              # helpers reused
    # the import line must not pull build_parser
    for line in src.splitlines():
        if line.startswith("from codic.cli import"):
            assert "build_parser" not in line, line


if __name__ == "__main__":
    for name, fn in [
        ("Core and Fleet verbs are disjoint", t_disjoint_registration),
        ("codic-fleet is standalone (no Core parser)", t_fleet_standalone),
        ("composed codic surface preserved", t_composed_surface_preserved),
        ("fleet cli builds its own parser", t_fleet_cli_no_core_parser),
    ]:
        try:
            fn()
            print(f"  ok  {name}")
        except AssertionError as e:
            FAILURES.append(f"{name}: {e}")
            print(f"  FAIL {name}: {e}")
        except Exception as e:  # noqa: BLE001
            FAILURES.append(f"{name}: unexpected {type(e).__name__}: {e}")
            print(f"  ERR  {name}: {type(e).__name__}: {e}")
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
