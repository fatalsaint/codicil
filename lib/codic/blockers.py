"""codic.blockers — the specific things that genuinely need a maintainer.

Derived from durable state, never from a guess, and deduplicated by
(kind, subject) so the same problem is not reported twice. Ordinary waits
(concurrency full, dependency not done, resource held by an active worker) are
NOT blockers — the fleet resolves those itself. A blocker is raised only when
progress requires a decision or authority the fleet cannot grant itself:
a quarantine, an exhausted repair budget, work with no authorized model, a
quarantined resource, or a stagnant objective.
"""
from __future__ import annotations

from . import laws, model, objectives, planning


def compute(state, *, capacity, policy, laws_list, objectives_declared) -> list[dict]:
    out: list[dict] = []

    cap = laws.max_attempts(laws_list)
    for t in sorted(state.tickets.values(), key=lambda x: int(x.id) if x.id.isdigit() else 0):
        if t.quarantined:
            out.append({"kind": "quarantine", "subject": f"ticket {t.id}",
                        "detail": "external ownership is uncertain; the ticket is fenced",
                        "action": f"codic ticket resume {t.id} after resolving the worker"})
        if cap is not None and t.repairs >= cap and t.status == "proposed":
            out.append({"kind": "repair_limit", "subject": f"ticket {t.id}",
                        "detail": f"{t.repairs} unsuccessful repairs at the max_attempts "
                                  f"limit of {cap}; further attempts fail closed",
                        "action": f"amend the contract, requeue with new evidence, or "
                                  f"raise the max_attempts law for ticket {t.id}"})
        if capacity.enabled and model.is_ready(state, t):
            usable = [m for m in capacity.role_models(t.role) if capacity.model_usable(m)]
            if usable and all(not policy.authorize_spend(capacity.model_cost(m))[0]
                              for m in usable):
                out.append({"kind": "authority", "subject": f"ticket {t.id}",
                            "detail": f"role {t.role!r} has only metered/unknown models and "
                                      f"no standing spend authority",
                            "action": "grant spend authority in policy.toml or assign a "
                                      "free model to the role"})

    for name in sorted(state.resource_ledger):
        e = state.resource_ledger[name]
        if e.get("phase") == "quarantined":
            out.append({"kind": "resource_quarantine", "subject": f"resource {name}",
                        "detail": e.get("reason", "") or "restoration could not be verified",
                        "action": f"codic resource resume {name} after checking the device"})

    for p in objectives.report(state, objectives_declared):
        if p["stagnant"]:
            out.append({"kind": "objective_stagnation", "subject": f"objective {p['id']}",
                        "detail": f"{p['remaining']} of {p['total']} tickets remain with no "
                                  f"active or eligible work (blocked/held/missing)",
                        "action": f"unblock, amend or replan the tickets of objective {p['id']}"})

    # genuine exhaustion with no prior trigger for this exact state: a planner
    # is warranted. A prior identical trigger means we already asked (loop guard).
    report = objectives.report(state, objectives_declared)
    if planning.exhausted(state, report):
        sig = planning.trigger_signature(state, report)
        if sig != state.plan_sig:
            out.append({"kind": "needs_planning", "subject": "fleet",
                        "detail": "objectives are unmet with no claimable and no active work",
                        "action": "invoke a planner (codic plan apply) or add work; "
                                  "codic plan trigger to acknowledge this state"})

    # dedup by (kind, subject), keeping the first occurrence
    seen: set[tuple] = set()
    deduped: list[dict] = []
    for b in out:
        key = (b["kind"], b["subject"])
        if key not in seen:
            seen.add(key)
            deduped.append(b)
    return deduped
