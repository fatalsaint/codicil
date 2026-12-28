"""codicil_cli - composition shim for the `codic` command surface.

Builds the Core CLI parser and, when `codic_fleet` is importable, lets Fleet
register its verbs onto the same parser. This keeps the operator-facing
`codic` surface identical across the package split while preserving the
one-directional dependency: `codic` never imports `codic_fleet`
(docs/design/core-fleet-interface.md 3b). Temporary seam; removal phase:
Phase 5, when the CLI surface splits into `codic` and `codic-fleet`.
"""
from __future__ import annotations

import sys

from codic import cli as _core


def build():
    p, sub, mut = _core.build_parser()
    try:
        from codic_fleet import cli as _fleet
        _fleet.register(sub, mut)
        # Core cmd_decide resolves decisions through a helper whose
        # fleet-aware inputs (orphans, launch failures, merge infra)
        # live in Fleet. Inject it at composition (the temporary seam);
        # without this the composed `codic decide` raised NameError.
        _core._human_decisions = _fleet._human_decisions
    except ImportError:
        pass
    return p


def main(argv=None) -> int:
    args = build().parse_args(argv)
    f = _core._codic(args)
    try:
        return args.fn(f, args)
    except _core.Rejection as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1
    except _core.JournalError as e:
        print(f"journal error: {e}", file=sys.stderr)
        return 1
