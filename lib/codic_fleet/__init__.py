"""codic_fleet - optional execution layer for Codicil Core.

Scheduling, agent launching, session rotation, supervision, budgets,
and device execution. Depends on `codic` (Core); Core never imports
this package. See docs/adr/0001 and docs/design/core-fleet-interface.md.
"""


def install(c):
    """Install Fleet policy on a Core Controller: monetary admission
    (codic_fleet.spend) and execution admission (codic_fleet.exec_admission).

    This is the single Fleet composition point. A Core-only controller never
    gets these hooks and claims with no capacity or monetary admission (the
    declared-mode behavior); a Fleet deployment installs them on every
    controller it builds (runner, CLI composition, tests)."""
    from . import exec_admission, spend
    spend.install(c)
    exec_admission.install(c)
    return c
