"""python -m codic_fleet - the Fleet (execution plane) entry point.

Builds the standalone `codic-fleet` surface: its own parser carrying only
execution verbs. It composes nothing from the Core parser
(docs/design/core-fleet-interface.md)."""
from __future__ import annotations

import sys

from .cli import main


if __name__ == "__main__":
    sys.exit(main())
