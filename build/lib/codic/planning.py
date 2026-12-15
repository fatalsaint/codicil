"""codic.planning — genuine exhaustion detection and proposal validation (SPEC 8).

The planner and architect are short-lived external agents; the controller never
runs a model. What the controller owns is deciding WHEN planning is genuinely
needed and validating what a planner proposes.

Exhaustion is narrow on purpose: an objective is unmet AND there is no
claimable work AND nothing is active. A resource wait, a held ticket or an
in-flight worker is NOT exhaustion — the fleet is still progressing and must
not be sent to a planner. The trigger signature lets the caller deduplicate:
re-planning the same unmet state without new evidence is a loop, so the same
signature must not re-fire.

Proposal validation is mechanical: dependency existence and acyclicity, and
write-scope conflicts against open work. Overlapping write scopes are refused
unless the same ticket owns them (SPEC 6: parallel scopes overlap only under an
explicitly supported coordination policy).
"""
from __future__ import annotations

import fnmatch
import json

from . import eligibility, model
from .fs import sha256_bytes

ACTIVE = ("implementing", "review_ready", "approval_ready", "merge_ready", "merging")
_GLOB_CHARS = set("*?[]")


def exhausted(state, objectives_report) -> bool:
    """True only when objectives are unmet and the fleet has literally nothing
    to run and nothing running. Resource waits and active work are excluded."""
    if not any((not p["met"]) and p["total"] > 0 for p in objectives_report):
        return False
    # A milestone boundary with a not-yet-created acceptance gate is work the
    # controller will do; it is not exhaustion.
    if any(p.get("ready") for p in objectives_report):
        return False
    if eligibility.claimable(state):
        return False
    if any(t.status in ACTIVE for t in state.tickets.values()):
        return False
    return True


def trigger_signature(state, objectives_report) -> str:
    """A stable digest of the exhaustion context. It changes only when the
    facts a planner would act on change (which objectives are unmet, how much
    remains, how many tickets exist, how many repairs have failed) — so an
    identical re-trigger carries no new evidence and must be suppressed."""
    unmet = sorted((p["id"], p["remaining"]) for p in objectives_report
                   if not p["met"] and p["total"] > 0)
    repairs = sum(t.repairs for t in state.tickets.values())
    gates = sorted((t.id, t.status, str(t.contract.get("scope_digest", "")),
                    len(t.findings))
                   for t in state.tickets.values()
                   if str(t.contract.get("kind", "")) == "acceptance")
    blob = json.dumps({"unmet": unmet, "tickets": len(state.tickets),
                       "repairs": repairs, "gates": gates},
                      sort_keys=True, separators=(",", ":"))
    return sha256_bytes(blob.encode())


def write_conflict(state, files, exclude=None):
    """Return (ticket_id, [overlapping files]) if these files collide with an
    open (not done/cancelled) ticket other than `exclude`; else None."""
    want = set(files or [])
    for t in state.tickets.values():
        if exclude is not None and t.id == str(exclude):
            continue
        if t.status in ("done", "cancelled"):
            continue
        overlap = want & set(t.contract.get("files", []))
        if overlap:
            return t.id, sorted(overlap)
    return None


def patterns_overlap(a: str, b: str) -> bool:
    """Whether two write-scope patterns can authorize the same path. Covers
    exact equality, glob-vs-concrete in both directions (fnmatch `*` spans
    path separators), and a glob-free directory root against anything below
    it. Deterministic; no path IO."""
    def norm(s):
        s = str(s).strip().rstrip("/")
        while s.startswith("./"):
            s = s[2:]
        return s
    a, b = norm(a), norm(b)
    if not a or not b:
        return False
    if a == b or fnmatch.fnmatch(a, b) or fnmatch.fnmatch(b, a):
        return True
    if not _GLOB_CHARS.intersection(a) and b.startswith(a + "/"):
        return True
    if not _GLOB_CHARS.intersection(b) and a.startswith(b + "/"):
        return True
    return False


def reservation_conflict(state, patterns, exclude=None, active_only=False):
    """Return (ticket_id, [(requested, held_pattern), ...]) if any requested
    pattern overlaps the effective write scope (declared files + granted
    reservations) of an open ticket other than `exclude`. Pending-integration
    work (review/merge states) keeps ownership; done/cancelled releases.

    #175: a QUARANTINED ticket is fenced - its worker is dead, it cannot
    progress until a maintainer resolves it - so it must not silently hold
    live work hostage either: quarantined scope is dormant here. A merely
    held ticket still reserves (a hold is a pause, not a death), but the
    holder's state is surfaced via holder_note so a conflict names why the
    holder cannot move.

    #259 (`active_only`): DECLARED scope is not an actively held
    reservation - an unclaimed proposed ticket's contract files become a
    reservation at claim. Five mutually-declared proposed tickets counted
    each other's declarations as reservations, so no requalify could ever
    clear and the first claim was unreachable (fleet: T18/T19/T21/T23/T28
    over one shared manifest). With active_only, only tickets that can
    move work or hold integration block; claim-time arbitration in
    Controller.claim decides races over declared-only overlaps."""
    for t in state.tickets.values():
        if exclude is not None and t.id == str(exclude):
            continue
        if t.status in ("done", "cancelled"):
            continue
        if getattr(t, "quarantined", False):
            continue
        if active_only and not holds_reservation(t):
            continue
        held = model.effective_scope(t)
        hits = [(p, h) for p in patterns or [] for h in held
                if patterns_overlap(p, h)]
        if hits:
            return t.id, hits
    return None


#: #259: the statuses that constitute an ACTIVE reservation - work in
#: flight or integration pending. Everything else (proposed, blocked in
#: the architect queue) declares scope but does not hold it.
#: integration_conflict belongs here: the accepted commit is unmerged and
#: recovery re-claims THIS ticket's own scope (ticket.recover_claim).
ACTIVE_RESERVATION_STATUSES = ("implementing", "review_ready",
                               "approval_ready", "merge_ready", "merging",
                               "integration_conflict")


def holds_reservation(t) -> bool:
    """True when this ticket's scope is an actively held reservation:
    claimed/implementing or in review/approval/merge (#259). Reservations
    survive correction turns and the review rounds because the ticket
    stays in these states; they die with the rejection requeue (back to
    proposed), completion, and cancellation."""
    return t.status in ACTIVE_RESERVATION_STATUSES


def holder_note(state, tid) -> str:
    """Why a conflict holder cannot progress right now, if that is the case
    (#175): a zombie holder with no hint was the whole debugging cost."""
    t = state.tickets.get(str(tid))
    if t is None:
        return ""
    if getattr(t, "quarantined", False):
        return " [quarantined: fenced and cannot progress - resolve or cancel it to free its scope]"
    if t.held:
        return " [held: it cannot progress while held - release the hold or cancel it to free its scope]"
    return ""


# #179: the architect's explicit qualification outcomes. A ticket is
# implementation-eligible only under qualified/self_sufficient (or a
# maintainer override); every other outcome is a visible, named block.
QUAL_OUTCOMES = ("qualified", "self_sufficient", "blocked_dependency",
                 "blocked_reservation", "research_required",
                 "contract_correction", "maintainer_decision")
QUAL_ELIGIBLE = ("qualified", "self_sufficient")


def skips_qualification(t) -> bool:
    """#240 (issue #239): mechanical gate-contract kinds are exempt from
    architectural qualification everywhere - ticket_qualify refuses to
    qualify them ('mechanical, not qualified'), ticket_scope refuses to
    scope them, and the #181 auto-bypass skips them. Any admission or
    reporting path that consults qualification must use this predicate or
    it dead-ends gate tickets that can never produce a qualification."""
    return str(t.contract.get("kind", "")) in ("acceptance", "validation")


def qualification_block(t) -> str:
    """'' when the ticket may be admitted to implementation; otherwise the
    reason it may not (#179). Digest-bound: an amendment invalidates the
    qualification automatically. Source-revision freshness is a runner
    concern (it owns git); this is the deterministic state-only check."""
    from . import contracts
    d = contracts.digest(t.contract)
    ov = getattr(t, "qual_override", None) or {}
    if ov and ov.get("digest") == d:
        return ""
    # #181: bounded visible escape - the qualification stage itself died
    # (launch/protocol failures at the guard cap) and the runner recorded a
    # ticket.qual_bypass for THIS digest: admission proceeds, but the
    # bypass is journalled, projected and listed by `codic doctor`.
    qb = getattr(t, "qual_bypass", None) or {}
    if qb.get("digest") == d:
        return ""
    q = getattr(t, "qualification", None) or {}
    if not q:
        return ("no architectural qualification for this contract "
                "(architect qualification, or a maintainer override, is "
                "required before implementation)")
    if q.get("digest") != d:
        return ("architect qualification is stale: the contract was amended "
                f"after it was written ({str(q.get('digest', ''))[:12]} -> "
                f"{d[:12]})")
    o = str(q.get("outcome", ""))
    if o in QUAL_ELIGIBLE:
        return ""
    why = str(q.get("reason", "")).strip()
    return (f"architect outcome {o!r}"
            + (f": {why}" if why else " (not implementation-eligible)"))


def qual_requalify(state, t) -> bool:
    """True when a blocked qualification outcome's blocking condition has
    verifiably cleared, so the architect should look again (#179). Only the
    two mechanically re-checkable blocks qualify; the rest wait for an
    amendment, a new digest, or a maintainer action."""
    q = getattr(t, "qualification", None) or {}
    o = str(q.get("outcome", ""))
    if o == "blocked_reservation":
        # #259: only ACTIVE reservations block. An unclaimed proposed
        # peer's declared contract files are not a reservation until it
        # claims, so mutually-declared proposed tickets must not keep each
        # other parked. Claim-time arbitration (Controller.claim) owns the
        # race once the first ticket actually moves; the loser falls back
        # to this parked outcome and is reconsidered when the holder
        # completes. Reservations through review/correction/integration
        # still hold (active statuses), so a clear here cannot let a
        # second ticket steal a path mid-flight.
        return reservation_conflict(state, model.effective_scope(t),
                                    exclude=t.id, active_only=True) is None
    if o in ("blocked_dependency", "research_required"):
        # #244: deps_done is VACUOUSLY true for an empty deps list, so a
        # blocked_dependency that never named its blocker re-dispatched the
        # architect forever (fleet: one sol architect session every ~5 min
        # on T53/T52). Without a STRUCTURAL blocker there is nothing that
        # can verifiably clear: park until an amendment/new digest/
        # maintainer action, per this function's own contract. The
        # architect names blockers via `ticket qualify --blocked-by`
        # (they ride the qualification and never overwrite declared
        # deps); the mechanical re-check watches declared deps AND
        # blockers.
        blockers = list(t.deps) + [str(b) for b in (q.get("blockers") or [])]
        return bool(blockers) and model.deps_satisfied(state, blockers)
    return False
