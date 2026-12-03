"""codic.resources — generic external-resource lifecycle (SPEC 8).

Resource mechanics live here, in Codicil, not in per-run agent scripts. A
resource is anything a worker needs that is not a worker slot: a GPU, a local
inference service, a device, a license. Nothing here knows what a GPU or a
particular provider is; those are just entries in capacity.toml used as test
fixtures.

The ledger is durable journal state (derived on replay), so a crash cannot
lose a reservation or double-book a resource. Each resource tracks:

    phase     free | acquiring | ready | draining | quarantined
    holders   {session: ticket}   active reservations (occupy capacity)
    drained   admission suspended (no NEW reservations; holders finish)
    sup       supervisor session running hooks (acquire or restore)
    deadline  ISO recovery deadline for the current hook phase
    reason    quarantine reason

Lifecycle: reserve (atomic, with dependency closure) -> acquire (pre-exec
hooks via a detached supervisor) -> ready (worker executes) -> release
(last holder leaves; if restoration is needed, drain) -> free (ONLY after
restore + health hooks verify a safe state). A resource is fenced against new
execution while draining or quarantined, and admission can be suspended by a
maintainer drain. Unrelated work that needs none of these resources keeps
scheduling.
"""
from __future__ import annotations

FREE, ACQUIRING, READY, DRAINING, QUARANTINED = (
    "free", "acquiring", "ready", "draining", "quarantined")

# phases that block admitting new execution against the resource
FENCED = (DRAINING, QUARANTINED)


def entry(ledger: dict, name: str) -> dict:
    e = ledger.get(name)
    if e is None:
        e = {"phase": FREE, "holders": {}, "drained": False,
             "sup": None, "deadline": "", "reason": ""}
        ledger[name] = e
    return e


def in_use(ledger: dict, name: str) -> int:
    """Occupied capacity: active holders, plus one while draining (restoration
    holds the resource even though its last holder has left)."""
    e = ledger.get(name)
    if not e:
        return 0
    held = len(e.get("holders", {}))
    if e.get("phase") == DRAINING:
        held += 1
    return held


def admit(cap, ledger: dict, resources: list[str]):
    """Whether every resource in the (already-closed) list can take one more
    holder right now. Fails closed on drained, fenced or full resources."""
    for name in resources:
        e = ledger.get(name, {})
        if e.get("drained"):
            return False, f"resource {name!r} is drained (admission suspended)"
        if e.get("phase") in FENCED:
            return False, f"resource {name!r} is {e['phase']} (fenced)"
        cap_n = cap.resource_capacity(name)
        if in_use(ledger, name) >= cap_n:
            return False, f"resource {name!r} at capacity {cap_n}"
    return True, ""


def reserve(ledger: dict, resources: list[str], session: str, ticket) -> None:
    for name in resources:
        entry(ledger, name)["holders"][session] = str(ticket)


def unreserve(ledger: dict, resources: list[str], session: str) -> None:
    for name in resources:
        ledger.get(name, {}).get("holders", {}).pop(session, None)


def release(cap, ledger: dict, name: str, session: str) -> str:
    """A holder leaves. If it was the last and the resource needs restoration,
    enter draining (capacity stays held); otherwise free it. Returns the new
    phase. Restoration is verified later by the supervisor result -> free."""
    e = entry(ledger, name)
    e["holders"].pop(session, None)
    if e["holders"]:
        return e["phase"]   # still in use by others
    if cap.resource_needs_restore(name):
        e["phase"] = DRAINING
        return DRAINING
    e["phase"] = FREE
    e["sup"] = None
    e["deadline"] = ""
    return FREE
