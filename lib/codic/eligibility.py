"""codic.eligibility — dependency DAG validation and ready-work ranking.

Cycles and dangling dependencies are rejected at plan/amend time and again
at claim time (defense in depth: the journal could be hand-edited between).
Ready work is ranked by priority (high first), then by age (oldest first,
using the ticket's creation sequence) to avoid starvation.
"""
from __future__ import annotations

from . import model


class EligibilityError(Exception):
    pass


def assert_acyclic(state: model.State, tid: str) -> None:
    """DFS over the dependency edges reachable from tid; raise on a cycle."""
    seen: set[str] = set()
    stack: set[str] = set()

    def visit(node: str) -> None:
        if node in stack:
            raise EligibilityError(f"dependency cycle at ticket {node}")
        if node in seen:
            return
        t = state.tickets.get(node)
        if t is None:
            return  # dangling dep handled by check_deps
        seen.add(node)
        stack.add(node)
        for d in t.deps:
            visit(str(d))
        stack.discard(node)

    visit(str(tid))


def check_deps(state: model.State, deps: list[str]) -> None:
    for d in deps:
        if str(d) not in state.tickets:
            raise EligibilityError(f"unknown dependency {d}")


def claimable(state: model.State) -> list[model.Ticket]:
    ready = [t for t in state.tickets.values() if model.is_ready(state, t)]
    ready.sort(key=lambda t: (-t.priority, t.created_seq, int(t.id)))
    return ready
