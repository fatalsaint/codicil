"""codic.events — the versioned, typed event journal schema.

Every operational mutation is one atomic logical transition expressed as a
single event. The envelope is fixed; the payload is validated per type
against a declared field spec. Unknown schema versions, unknown event types,
and unknown or missing payload fields are rejected on read (fail closed): a
controller must never silently apply an event it does not understand.

Events carry a recorded `at` timestamp. Reducers consume that recorded time;
they never consult the wall clock during replay, so replay is deterministic.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SCHEMA_VERSION = 1

# Envelope keys present on every event.
ENVELOPE = ("v", "seq", "op_id", "type", "at", "actor", "ticket", "payload", "result")

# Per-type payload spec: field -> required? . A type not listed here is
# unknown and rejected. This is the allowlisted schema; there is no general
# policy language and no free-form event.
PAYLOAD_SPEC: dict[str, dict[str, bool]] = {
    "ticket.add":       {"contract": True, "deps": False, "priority": False,
                         "priority_class": False, "profile": False,
                         "role": True, "title": True, "objective": False},
    "ticket.claim":     {"worker": True, "lease_epoch": True, "contract_digest": True,
                         "law_rev": True, "lease_deadline": False, "session": False,
                         "model": False, "provider": False, "resources": False,
                         "family": False, "resource_restore": False,
                         "cap_locks": False,
                         "kind": False, "drains": False, "drain_reason": False,
                         "charge_role": False,
                         "workload": False, "workload_timeout": False, "policy_rev": False},
    "budget.spend":     {"key": True, "usd": True, "tokens": True,
                         "report_usd": False, "report_tokens": False,
                         "note": False},
    "ticket.scope_grant": {"worker": True, "lease_epoch": True, "add": True,
                           "drop": False},
    "ticket.window_complete": {"worker": True, "lease_epoch": True, "commit": True,
                               "evidence": True, "drains": False},
    "ticket.window_fail": {"worker": True, "lease_epoch": True, "reason": True,
                           "restored": True, "drains": False, "phase": False,
                           "evidence": False, "commit": False},
    "ticket.acceptance_evidence": {"worker": True, "lease_epoch": True,
                                   "commit": True, "evidence": True, "ok": True,
                                   "restored": False, "drains": False},
    "ticket.acceptance": {"worker": True, "lease_epoch": True, "decision": True,
                          "reason": True, "evidence": True, "commit": True,
                          "stale": True, "scope_digest": True},
    "ticket.submit":    {"worker": True, "lease_epoch": True, "commit": True,
                         "evidence": True, "contract_digest": True},
    "ticket.scoped":    {"by": True, "contract_digest": True,
                         "guidance": False},
    "ticket.qualified": {"by": True, "contract_digest": True, "outcome": True,
                         "guidance": False, "reason": False,
                         "source_revision": False, "blocked_by": False},
    "ticket.qual_override": {"by": True, "contract_digest": True,
                             "reason": True},
    "ticket.qual_bypass": {"by": True, "contract_digest": True,
                           "reason": True, "count": True},
    "verdict.record":   {"reviewer": True, "decision": True, "findings": False,
                         "review_of": True, "contract_digest": True,
                         "evidence_digest": False, "model": False, "family": False,
                         "escalation": False},
    "model.degraded":   {"session": True, "model": True, "requested": True,
                         "effective": True},
    "scope.launch_failed": {"session": True, "model": True, "reason": True},
    "work.orphaned":    {"lease_epoch": True, "commit": True, "cwd": False,
                         "reason": False},
    "ticket.approve":   {"approver": True, "decision": True, "findings": False,
                         "review_of": True, "contract_digest": True,
                         "evidence_digest": False, "model": False, "family": False,
                         "escalation": False},
    "ticket.merge_start":   {},
    "ticket.merge_verified": {"commit": True, "merge_commit": True,
                              "base": True, "evidence": True},
    "ticket.merge_complete": {"merge_commit": True},
    "ticket.merge_fail":    {"reason": True, "evidence": False},
    "ticket.integration_conflict": {"classification": True, "reason": True,
                                    "evidence": False, "base": False,
                                    "conflict_paths": False, "impl_commit": True},
    "ticket.recover_claim": {"integrator": True, "resolve_epoch": True,
                             "base": False},
    "ticket.resolution_submit": {"integrator": True, "commit": True,
                                 "evidence": True,
                                 "model": False, "delta_family": False,
                                 "substantive": False,
                                 "review_status": False},
    "ticket.integration_escalate": {"integrator": True, "reason": True},
    "ticket.requeue":   {"reason": True},
    "ticket.producer_clear": {"by": False},
    "ticket.amend":     {"contract": True, "contract_digest": True,
                         "contract_rev": True, "by": False, "deps": False,
                         "priority": False, "priority_class": False,
                         "profile": False, "procedural": False},
    "ticket.priority":  {"priority": True, "priority_class": False},
    "ticket.profile":   {"profile": True, "by": False},
    "ticket.hold":      {"reason": True},
    "ticket.resume":    {},
    "ticket.cancel":    {"reason": True},
    "attempt.fail":     {"worker": True, "lease_epoch": True, "reason": True,
                         "substantive": False, "escalation": False},
    "attempt.chain_clear": {},   # maintainer re-arm of the #158 failure chain
    "lease.expire":     {"lease_epoch": True},
    "ticket.heartbeat":  {"worker": True, "lease_epoch": True, "deadline": True},
    "ticket.lease_reclaim": {"worker": True, "lease_epoch": True,
                             "session": True, "deadline": False, "by": False},
    "ticket.checkpoint": {"worker": True, "lease_epoch": True, "note": True},
    "ticket.quarantine": {"reason": True},
    "worker.start":     {"session": True, "role": True, "kind": True, "ticket": True,
                         "model": False, "provider": False, "resources": False,
                         "resource_restore": False},
    "worker.end":       {"session": True},
    "resource.acquire":   {"resource": True, "session": True, "deadline": True},
    "resource.ready":     {"resource": True},
    "resource.busy":      {"resource": True, "reason": True},
    "resource.release":   {"resource": True, "session": True, "deadline": False,
                           "sup": False, "drain": False},
    "resource.restore":   {"resource": True, "session": True, "deadline": True},
    "resource.free":      {"resource": True, "resume": False},
    "resource.quarantine": {"resource": True, "reason": True},
    "resource.verify":    {"resource": True, "session": True, "deadline": True},
    "resource.recover":   {"resource": True, "session": True, "deadline": True},
    "resource.drain":     {"resource": True, "by": False, "auto": False,
                           "reason": False},
    "resource.resume":    {"resource": True},
    # execution-scoped windows (#267/#268): a bounded workload hold bound to
    # one lease generation; closure follows the ordinary release path.
    "window.open":        {"ticket": True, "resource": True, "session": True,
                           "lease_epoch": True, "closure": True,
                           "drains": False},
    "window.close":       {"ticket": True, "resource": True, "session": True,
                           "restore": False, "closure": False},
    # #277: durable FIFO waiter queue for execution-scoped windows.
    "window.enqueue":     {"ticket": True, "resource": True, "session": True,
                           "lease_epoch": True},
    "window.dequeue":     {"ticket": True, "resource": True, "session": True,
                           "lease_epoch": True, "reason": False},
    "law.apply":        {"law_rev": True, "digest": True, "laws": False},
    "fleet.control":    {"admission": True},
    "plan.apply":       {"adds": True, "amends": True},
    "plan.trigger":     {"sig": True},
    "decision.open":    {"id": True, "kind": True, "severity": True,
                         "subject": True, "reason": True, "tickets": False,
                         "resources": False, "evidence": False,
                         "actions": False, "generation": True, "blocker": False},
    "decision.ack":     {"id": True, "action": True},
    "decision.resolve": {"id": True, "resolution": True},
    "notification.intent": {"key": True, "kind": True, "payload": True},
    # Phase 4 (knowledge model): additive continuity events. Old readers
    # reject unknown types fail-closed; replay of pre-Phase-4 journals is
    # unaffected.
    "knowledge.add":      {"entry": True},
    "knowledge.validate": {"entry_id": True, "standing": True, "by": True,
                           "evidence": False},
    "knowledge.dispute":  {"entry_id": True, "reason": True, "by": True,
                           "evidence": False},
    "knowledge.withdraw": {"entry_id": True, "reason": True, "by": True},
    "knowledge.supersede": {"new_id": True, "old_id": True, "reason": True,
                            "by": True},
    "knowledge.link":     {"entry_id": True, "link_type": True, "target": True,
                           "by": True},
    "note.add":           {"id": True, "session": True, "text": True,
                           "ticket": False, "lease_epoch": False},
    "checkpoint.record":  {"id": True, "session": True, "wip": True,
                           "sha": False, "artifacts": False, "ticket": False,
                           "lease_epoch": False},
    "checkpoint.verify":  {"checkpoint_id": True, "ok": True, "by": True,
                           "reason": False},
    # Phase 5 (policy-authority.md): policy identity/revocation, generic
    # recorded facts replacing hardcoded stage enforcement in declared mode,
    # and audited overrides.
    "policy.apply":       {"old_rev": True, "new_rev": True, "digest": True,
                           "reason": True, "by": True},
    "policy.revoke":      {"scope": True, "reason": True, "by": True,
                           "rev": False},
    "verdict.fact":       {"kind": True, "decision": True, "by": True,
                           "bound": True, "findings": False, "evidence": False},
    "integration.fact":   {"target": True, "commit": True, "by": True,
                           "bound": False, "target_commit": False},
    "target.fact":        {"name": True, "commit": True, "by": True,
                           "bound": False},
    "scope_check.fact":   {"result": True, "by": True, "bound": False,
                           "paths": False},
    "attestation.fact":   {"attestation_kind": True, "subject": True,
                           "by": True, "bound": False},
    "check.fact":         {"name": True, "result": True, "by": True,
                           "bound": False},
    "override.record":    {"precondition": True, "reason": True, "by": True,
                           "bound": False},
    "work.complete":      {"by": True, "bound": False},
}

ACTOR_ROLES = ("maintainer", "controller", "implementer", "reviewer",
               "approver", "architect", "planner", "supervisor", "integrator")

ADMISSIONS = ("running", "paused", "draining", "stopped")


class EventError(Exception):
    pass


@dataclass
class Event:
    v: int
    seq: int
    op_id: str
    type: str
    at: str
    actor: dict
    ticket: str | None
    payload: dict
    result: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"v": self.v, "seq": self.seq, "op_id": self.op_id, "type": self.type,
                "at": self.at, "actor": self.actor, "ticket": self.ticket,
                "payload": self.payload, "result": self.result}

    @staticmethod
    def from_dict(obj: dict) -> "Event":
        if not isinstance(obj, dict):
            raise EventError(f"event is not an object: {obj!r}")
        missing = [k for k in ENVELOPE if k not in obj]
        if missing:
            raise EventError(f"event missing envelope keys {missing}")
        extra = [k for k in obj if k not in ENVELOPE]
        if extra:
            raise EventError(f"event has unknown envelope keys {extra}")
        if obj["v"] != SCHEMA_VERSION:
            raise EventError(f"unsupported schema version {obj['v']!r} (want {SCHEMA_VERSION})")
        etype = obj["type"]
        if etype not in PAYLOAD_SPEC:
            raise EventError(f"unknown event type {etype!r}")
        actor = obj["actor"]
        if not isinstance(actor, dict) or actor.get("role") not in ACTOR_ROLES:
            raise EventError(f"event actor invalid: {actor!r}")
        payload = obj["payload"]
        if not isinstance(payload, dict):
            raise EventError(f"event payload not an object: {payload!r}")
        spec = PAYLOAD_SPEC[etype]
        for req, required in spec.items():
            if required and req not in payload:
                raise EventError(f"{etype} payload missing required field {req!r}")
        unknown = [k for k in payload if k not in spec]
        if unknown:
            raise EventError(f"{etype} payload has unknown fields {unknown}")
        if etype == "fleet.control" and payload.get("admission") not in ADMISSIONS:
            raise EventError(f"fleet.control admission must be one of {ADMISSIONS}")
        if etype in ("verdict.record", "ticket.acceptance") and payload.get(
                "decision") not in ("accept", "reject"):
            raise EventError(f"{etype} decision must be accept or reject")
        # #243: resolution_submit's carry-forward flag writes t.status
        # directly; keep the stage-tuple invariant (same precedent as
        # fleet.control admission / decision above).
        rs = payload.get("review_status")
        if etype == "ticket.resolution_submit" and rs is not None \
                and rs not in ("review_ready", "approval_ready"):
            raise EventError(f"{etype} review_status must be review_ready "
                             "or approval_ready")
        return Event(v=obj["v"], seq=obj["seq"], op_id=str(obj["op_id"]), type=etype,
                     at=obj["at"], actor=actor, ticket=obj["ticket"],
                     payload=payload, result=obj["result"] or {})


def make(etype: str, *, op_id: str, actor: dict, ticket: str | None,
         payload: dict, at: str, seq: int = 0, result: dict | None = None) -> Event:
    """Build and validate an event before it is committed."""
    ev = Event(v=SCHEMA_VERSION, seq=seq, op_id=op_id, type=etype, at=at,
               actor=actor, ticket=ticket, payload=payload, result=result or {})
    # Round-trip through from_dict to enforce the schema at write time too.
    return Event.from_dict(ev.to_dict())
