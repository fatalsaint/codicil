"""codic.eligibility — dependency DAG validation and ready-work ranking.

Cycles and dangling dependencies are rejected at plan/amend time and again
at claim time (defense in depth: the journal could be hand-edited between).

Scheduling is explicit ticket priority first. A ticket's effective priority is
its declared priority or the highest declared priority of any unfinished ticket
that transitively depends on it, so urgent downstream work accelerates its
prerequisites. Equal effective priorities are FIFO by creation sequence, then
ticket id for determinism. Eligibility (dependencies, holds, lifecycle) is
always checked before ranking; priority never makes a blocked ticket ready.
"""
from __future__ import annotations

from . import model

UNFINISHED = ("proposed", "implementing", "review_ready", "approval_ready",
              "merge_ready", "merging")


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


# Execution profile stages by worker role. Roles with no stage (e.g. the
# integrator judging acceptance gates) are never profile-restricted; a
# profile that lists no models for a stage imposes no restriction.
ROLE_STAGES = {"implementer": "implementation", "reviewer": "review",
               "approver": "approval"}


def stage_for_role(role: str) -> str:
    return ROLE_STAGES.get(str(role or ""), "")


def profile_models(cap, t, role: str) -> list[str] | None:
    """The ticket's effective execution profile: ordered eligible models for
    the role's stage (intersected with role configuration). None means
    unrestricted: the role's own model list applies unchanged."""
    stage = stage_for_role(role)
    if not stage:
        return None
    prof = model.effective_profile(t, cap.profile_default)
    return cap.profile_eligible(prof, stage, cap.role_models(role))


def effective_priorities(state: model.State) -> dict[str, int]:
    """Return declared-or-inherited priority for every ticket.

    Priority flows from an unfinished dependent to the dependencies it waits
    on. A ticket inherits the highest priority among itself and every
    unfinished ticket that transitively depends on it. Cancelled or done
    dependents confer nothing. The journal is validated as acyclic before
    claim; a hand-edited cycle is tolerated here by stopping at the repeat.
    """
    dependents: dict[str, list[str]] = {}
    for t in state.tickets.values():
        for dep in t.deps:
            dependents.setdefault(str(dep), []).append(t.id)

    memo: dict[str, int] = {}
    visiting: set[str] = set()

    def value(tid: str) -> int:
        tid = str(tid)
        if tid in memo:
            return memo[tid]
        if tid in visiting:
            return -(2 ** 63)       # cycle guard; acyclic journals never hit it
        visiting.add(tid)
        t = state.get(tid)
        if t is None:
            best = 0
        else:
            best = int(t.priority)
            if t.status not in ("done", "cancelled"):
                for child in dependents.get(tid, []):
                    ct = state.get(child)
                    if ct is None or ct.status in ("done", "cancelled"):
                        continue
                    best = max(best, value(child))
        visiting.discard(tid)
        memo[tid] = best
        return best

    for tid in state.tickets:
        value(str(tid))
    return memo


def effective_priority(state: model.State, tid: str,
                       memo: dict[str, int] | None = None) -> int:
    if memo is None:
        memo = effective_priorities(state)
    key = str(tid)
    if key in memo:
        return memo[key]
    t = state.get(key)
    return int(t.priority) if t else 0


def priority_order(state: model.State, tickets,
                   memo: dict[str, int] | None = None) -> list[model.Ticket]:
    """Deterministic schedule order: effective priority desc, FIFO, id."""
    if memo is None:
        memo = effective_priorities(state)
    return sorted(tickets, key=lambda t: (-memo.get(t.id, t.priority),
                                          t.created_seq, str(t.id)))


def claimable(state: model.State) -> list[model.Ticket]:
    ready = [t for t in state.tickets.values() if model.is_ready(state, t)]
    return priority_order(state, ready)
