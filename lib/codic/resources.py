"""codic.resources — generic external-resource lifecycle (SPEC 8).

Resource mechanics live here, in Codicil, not in per-run agent scripts. A
resource is anything a worker needs that is not a worker slot: an accelerator,
a local inference service, a device, a license. Nothing here knows what any
particular resource or provider is; those are just entries in capacity.toml
used as test fixtures.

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
             "sup": None, "deadline": "", "reason": "",
             "drain_by": "", "drain_auto": False, "drain_reason": "",
             "verify": False, "windows": {}, "window_queue": [],
             "window_closed_at": ""}
        ledger[name] = e
    # execution-scoped windows (#267/#268): {session: {ticket, epoch, at}}
    # records the live attempts holding this resource for a bounded workload
    # instead of a whole assignment. Old journals replay without the key.
    e.setdefault("windows", {})
    # #277: durable FIFO waiter queue + last-close stamp (fairness gate).
    e.setdefault("window_queue", [])
    e.setdefault("window_closed_at", "")
    return e


def open_windows(ledger: dict) -> list[tuple[str, str, dict]]:
    """Every live execution-scoped window as (resource, session, record)."""
    out = []
    for name, e in ledger.items():
        for session, w in (e or {}).get("windows", {}).items():
            out.append((name, session, w))
    return out


def ticket_open_window(ledger: dict, ticket) -> list[str]:
    """Resources this ticket currently holds through an open window."""
    return sorted({name for name, e in ledger.items()
                   for w in (e or {}).get("windows", {}).values()
                   if w.get("ticket") == str(ticket)})


def ticket_window_wait(ledger: dict, ticket) -> list:
    """(resource, place) durable FIFO window waits this ticket holds (#281).

    A queued place means the ticket's required window workload has not
    run yet; submitting past it would silently drop the place and the
    lease with it."""
    out = []
    for name, e in ledger.items():
        for q in (e or {}).get("window_queue") or []:
            if q.get("ticket") == str(ticket):
                out.append((name, q))
    return out


# #277: assessment stages whose pending work a window's drains can displace.
_STAGE_ROLE = {"review_ready": "reviewer", "approval_ready": "approver",
               "merge_ready": "integrator"}


def lane_displaced(state, cap, resource: str, drains: list[str],
                   exclude_ticket=None) -> list:
    """Pending assessment work that a window on `resource` displaces by
    draining `drains`: tickets in review/approval/merge-ready (or an
    unclaimed acceptance gate) whose every eligible model route depends on
    at least one drained resource. Work with an alternative route outside
    the drains is not displaced. Tickets that themselves need the lane
    (validation work requiring the exclusive resource, held or
    quarantined tickets that cannot dispatch anyway) are excluded, so
    the fairness gate can never circular-wait on lane work."""
    out = []
    for t in state.tickets.values():
        if exclude_ticket is not None and t.id == str(exclude_ticket):
            continue
        if getattr(t, "quarantined", False) or getattr(t, "held", False):
            continue
        is_gate = (t.status == "proposed" and not t.leased_to
                   and str(t.contract.get("kind", "")) == "acceptance")
        if t.status not in _STAGE_ROLE and not is_gate:
            continue
        if resource in (getattr(t, "resources", None) or []):
            continue    # the ticket needs the lane itself: not displaced
        if t.contract.get("requires_device") and \
                getattr(cap, "device_resource", "") == resource:
            continue
        role = _STAGE_ROLE.get(t.status, t.role)
        models = cap.role_models(role) or cap.role_models(t.role)
        if not models:
            continue
        drain_set = set(drains)
        if all(drain_set & set(cap.model_resources(m)) for m in models):
            out.append(t)
    return out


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


def mark_drained(ledger: dict, name: str, *, by: str, reason: str) -> None:
    e = entry(ledger, name)
    e["drained"] = True
    e["drain_by"] = str(by)
    e["drain_auto"] = True
    e["drain_reason"] = reason


def undrain(ledger: dict, name: str, *, by: str | None = None) -> bool:
    """Lift a drain. An automatic window drain may only be lifted by the
    ticket that requested it (or by explicit maintainer action with by=None).
    A manual drain (drain_auto false) is lifted only explicitly: a window
    release must never clear it (#275/#276)."""
    e = entry(ledger, name)
    if by is not None:
        if not e.get("drain_auto"):
            return False
        if e.get("drain_by") not in (None, "", str(by)):
            return False
    e["drained"] = False
    e["drain_by"] = ""
    e["drain_reason"] = ""
    e["drain_auto"] = False
    return True


def drains_clear(ledger: dict, names: list[str],
                 exclude_tickets=()) -> tuple[bool, str]:
    """True when every drained dependency has no holders left. Holders are
    productive workers; we wait for them, never terminate them.

    #284: `exclude_tickets` names tickets whose holdings do not count
    for a window supervisor's launch gate: the window opener itself and
    tickets queued for that lane. Those agents are already parked
    (blocked in `window open --wait` or idle-deferred behind their
    queue place) and cannot finish or release without the window the
    supervisor is about to run; counting them deadlocks the supervisor
    behind its own waiters. Their holders stay recorded for admission,
    and stopping the service under them is the planned-outage shape
    (#270). Non-excluded holders still gate exactly as before."""
    excluded = {str(t) for t in (exclude_tickets or ())}
    for name in names:
        e = ledger.get(name, {})
        n = sum(1 for _sess, tid in (e.get("holders") or {}).items()
                if str(tid) not in excluded)
        if n:
            return False, f"resource {name!r} still has {n} holder(s)"
    return True, ""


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
