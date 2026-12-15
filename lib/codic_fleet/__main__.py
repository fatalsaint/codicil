"""python -m codic_fleet - Fleet-side entry point.

Temporary seam: until Phase 5 splits the operator surface, this composes the
same CLI as `codic` (Core parser + Fleet verbs via the shim). Removal phase:
Phase 5, when `codic-fleet` carries only execution verbs.
"""
from __future__ import annotations

import sys

from codicil_cli import main


if __name__ == "__main__":
    sys.exit(main())
