"""codic.blockers — operational status vs actionable human decisions.

The controller resolves ordinary waits itself. A human decision is raised only
when progress needs authority, a judgment, or external repair that the
controller, planner, integrator or an authorized fallback cannot supply.

`compute()` returns actionable human decisions only. `operational()` returns
conditions the fleet is already expected to resolve, such as a pending planner
trigger. Both are derived from durable state; decisions are additionally
journaled by `sync()` with a stable id, creation time, severity, affected
objects, evidence and resolution actions.

Do not add a condition here merely because it is visible in state. If a planner
will run for the same exhaustion signature, or corrective integrator work is
already active, it is operational, not a human ask.
"""
from __future__ import annotations

import json

from . import laws, model, objectives, planning
from .fs import sha256_bytes

HUMAN = "human"


def _digest(kind: str, subject: str, seed) -> str:
    blob = json.dumps({"kind": kind, "subject": subject, "seed": seed},
                      sort_keys=True, separators=(",", ":"))
    h = sha256_bytes(blob.encode())
    return f"dec-{kind}-{h[:10]}"


def _condition(kind: str, subject: str, severity: str, reason: str,
               *, tickets=None, resources=None, evidence=None, actions=None,
               seed=None) -> dict:
    did = _digest(kind, subject, seed if seed is not None else subject)
    acts = list(actions or [])
    return {
        "id": did, "kind": kind, "severity": severity,
        "subject": subject, "reason": reason, "detail": reason,
        "tickets": [str(t) for t in (tickets or [])],
        "resources": [str(r) for r in (resources or [])],
        "evidence": dict(evidence or {}),
        "actions": acts,
        "action": (acts[0].get("command") or acts[0].get("label", "")) if acts else "",
        "blocker": True,
        "created_at": "", "generation": 0,
    }


def _attach_created(state, d: dict) -> dict:
    rec = state.decisions.get(d["id"])
    if rec is not None and rec.get("status") == "open":
        d["created_at"] = rec.get("opened_at", "")
        d["generation"] = int(rec.get("generation", 0))
        d["acked_at"] = rec.get("acked_at", "")
        d["ack_action"] = rec.get("ack_action", "")
    return d


def _planner_pending(state, report) -> tuple[bool, str]:
    """True when exhaustion is new for this signature, so the runner/planner
    will act without a human. A prior trigger means a planner was already
    invoked and did not resolve the state."""
    if not planning.exhausted(state, report):
        return False, ""
    sig = planning.trigger_signature(state, report)
    return (sig != state.plan_sig), sig


def project_acceptance_gap(objectives_declared) -> bool:
    """#265: milestones are declared but no project objective declares
    independent acceptance. This is statically knowable at configuration
    load; waiting until the first ticket completes to surface it (the
    project_acceptance_missing decision) is six hours too late."""
    return (any(o.kind == "milestone" for o in objectives_declared)
            and not any(o.kind == "project" and o.acceptance
                        for o in objectives_declared))


def operational(state, *, capacity, policy, laws_list, objectives_declared) -> list[dict]:
    out: list[dict] = []
    report = objectives.report(state, objectives_declared)
    if project_acceptance_gap(objectives_declared):
        out.append(_condition(
            "objectives_without_project_acceptance", "project", "warning",
            "milestone objectives are declared but no project objective "
            "declares independent acceptance against the SPEC; the first "
            "completed ticket opens the blocking project_acceptance_missing "
            "decision - declare the project objective now",
            actions=[{"label": "declare a project objective with SPEC acceptance",
                      "command": "edit objectives.toml"}],
            seed="no-project-acceptance"))
    pending, sig = _planner_pending(state, report)
    if pending:
        out.append(_condition(
            "planning_pending", "fleet", "info",
            "objectives are unmet with no claimable and no active work; "
            "the planner trigger is not yet acknowledged",
            evidence={"signature": sig},
            actions=[{"label": "planner runs automatically; acknowledge with "
                               "'codic plan trigger' only after manual planning",
                      "command": "codic plan trigger"}],
            seed=sig))
    return [_attach_created(state, d) for d in out]


# Extra detector callables installed by Fleet at composition:
# f(state, *, capacity, policy) -> list of condition dicts. Core carries no
# monetary or provider-quota semantics, so the monetary "authority" blocker
# is registered here by codic_fleet (empty registry = Core-only).
EXTRA: list = []


def compute(state, *, capacity, policy, laws_list, objectives_declared,
            worker_orphans=None, launch_failures=None,
            merge_infra=None) -> list[dict]:
    """Actionable human decisions only, deduplicated by stable id."""
    out: list[dict] = []
    report = objectives.report(state, objectives_declared)
    pending, _sig = _planner_pending(state, report)

    cap = laws.max_attempts(laws_list)
    for t in sorted(state.tickets.values(), key=lambda x: int(x.id) if x.id.isdigit() else 0):
        if t.quarantined:
            out.append(_condition(
                "quarantine", f"ticket {t.id}", "critical",
                "external ownership is uncertain; the ticket is fenced",
                tickets=[t.id],
                evidence={"reason": "quarantine", "lease_epoch": t.lease_epoch,
                          "status": t.status},
                actions=[{"label": "resolve the worker, then clear quarantine",
                          "command": f"codic resume {t.id}"}],
                seed={"lease_epoch": t.lease_epoch}))
        note = (worker_orphans or {}).get(f"{t.id}|e{t.lease_epoch}")
        if note and t.status == "implementing":
            # Issue #135: the claim is live but no intent points at its
            # session. The runner cannot finalize or fence it; committed work
            # may be sitting in the attempt worktree unseen.
            out.append(_condition(
                "worker_orphaned", f"ticket {t.id}", "high",
                str(note.get("reason", "worker session left with no intent")),
                tickets=[t.id],
                evidence={"agent": note.get("agent", ""),
                          "at": note.get("at", ""),
                          "lease_epoch": t.lease_epoch},
                actions=[{"label": "check the attempt worktree, then requeue",
                          "command": f"codic requeue {t.id}"}],
                seed={"lease_epoch": t.lease_epoch}))
        lf = (launch_failures or {}).get(t.id)
        if lf and int(lf.get("count") or 0) >= model.LAUNCH_LIMIT \
                and t.status == "proposed":
            # Issue #140: the environment cannot start an agent for this
            # ticket (broken base commit, clone/checkout failure). Claims are
            # paused; attempts stop burning until a human repairs the cause.
            out.append(_condition(
                "launch_blocked", f"ticket {t.id}", "high",
                f"{int(lf['count'])} consecutive launch failures; claims "
                f"paused: {lf.get('reason', '')}",
                tickets=[t.id],
                evidence={"consecutive": int(lf["count"]),
                          "last_error": lf.get("reason", ""),
                          "at": lf.get("at", ""),
                          "lease_epoch": t.lease_epoch},
                actions=[{"label": "repair the launch cause, then clear the "
                                   "counter",
                          "command": f"codic launch clear {t.id}"}],
                seed={"at": lf.get("at", "")}))
        orph = t.orphaned
        if orph and t.status != "done" and str(orph.get("commit", "")) != t.commit:
            # Issue #161: a lease expired under a live session; the agent
            # finished and committed, but submit is fenced out. The work
            # exists; only a human can decide whether to keep it.
            out.append(_condition(
                "work_orphaned", f"ticket {t.id}", "high",
                f"unsubmitted commit {str(orph.get('commit', ''))[:12]} from "
                f"lost attempt e{orph.get('lease_epoch')} "
                f"({orph.get('cwd', '')}): {orph.get('reason', '')}",
                tickets=[t.id],
                evidence={"commit": str(orph.get("commit", "")),
                          "lease_epoch": orph.get("lease_epoch"),
                          "cwd": orph.get("cwd", ""),
                          "reason": orph.get("reason", "")},
                actions=[{"label": "review the commit, then cherry-pick it "
                                   "or requeue the ticket",
                          "command": f"codic ticket show {t.id}"}],
                seed={"commit": str(orph.get("commit", ""))}))
        integ = t.integration or {}
        if (t.status == "integration_conflict"
                and int(integ.get("attempts") or 0) > model.RECOVER_CAP):
            # Issue #142: recovery is bounded separately from implementation
            # repair. The accepted implementation is preserved; a human
            # decides between manual resolution and a contract change.
            out.append(_condition(
                "integration_unresolved", f"ticket {t.id}", "high",
                f"{int(integ['attempts'])} integration recovery attempts "
                f"(cap {model.RECOVER_CAP}); accepted commit "
                f"{str(integ.get('impl_commit') or '')[:12]} is preserved "
                f"and waiting: {str(integ.get('reason') or '')[:160]}",
                tickets=[t.id],
                evidence={"classification": integ.get("classification"),
                          "conflict_paths": list(integ.get("conflict_paths") or []),
                          "impl_commit": integ.get("impl_commit"),
                          "accepted_reviewer":
                              (integ.get("accepted") or {}).get("review",
                                                                {}).get("reviewer")},
                actions=[{"label": "resolve by hand and submit",
                          "command": f"codic resolve claim {t.id} "
                                     "--integrator maint-<name>"},
                         {"label": "or amend the contract and requeue",
                          "command": f"codic ticket amend {t.id} ..."}],
                seed={"attempts": int(integ["attempts"])}))
        mi = (merge_infra or {}).get(t.id)
        if (mi and t.status == "merging"
                and str(mi.get("commit") or "") == str(t.commit or "")
                and int(mi.get("count") or 0) >= 3):
            out.append(_condition(
                "integration_infra", f"ticket {t.id}", "high",
                "integration keeps failing for infrastructure reasons; "
                f"the ticket stays merging: {str(mi.get('reason') or '')[:200]}",
                tickets=[t.id],
                evidence={"consecutive": int(mi["count"]),
                          "commit": t.commit, "at": mi.get("at", "")},
                actions=[{"label": "repair the integration environment; the "
                                   "next tick retries",
                          "command": "codic run"}],
                seed={"at": mi.get("at", "")}))
        if cap is not None and t.repairs >= cap and t.status == "proposed":
            out.append(_condition(
                "repair_limit", f"ticket {t.id}", "high",
                f"{t.repairs} unsuccessful repairs at max_attempts={cap}; "
                f"further attempts fail closed",
                tickets=[t.id],
                evidence={"repairs": t.repairs, "max_attempts": cap,
                          "last_findings": t.findings[-3:]},
                actions=[{"label": "amend or requeue with new evidence",
                          "command": f"codic amend {t.id} ..."},
                         {"label": "raise the repair law", "command": "codic law apply ..."}],
                seed={"repairs": t.repairs, "cap": cap}))
    # Fleet-registered detectors (codic_fleet.spend.authority_blocker and
    # any other execution-policy blocker). Core carries no monetary or
    # provider-quota vocabulary; the registry is empty in a Core-only
    # deployment.
    for extra in EXTRA:
        out.extend(extra(state, capacity=capacity, policy=policy))

    for name in sorted(state.resource_ledger):
        e = state.resource_ledger[name]
        if e.get("phase") == "quarantined":
            out.append(_condition(
                "resource_quarantine", f"resource {name}", "critical",
                e.get("reason", "") or "restoration could not be verified",
                resources=[name],
                evidence={"phase": e.get("phase"), "reason": e.get("reason", ""),
                          "deadline": e.get("deadline", "")},
                actions=[{"label": "check the device, then verified resume",
                          "command": f"codic resource resume {name}"}],
                seed={"reason": e.get("reason", ""),
                      "deadline": e.get("deadline", "")}))
        elif e.get("phase") == "draining" and e.get("verify"):
            # #279: a verify/recover round in flight is not a cleared
            # condition. Until resource.free verifies the restoration the
            # resource stays fenced and the human decision stays open;
            # omitting it here made sync auto-resolve the decision the
            # moment verification started.
            out.append(_condition(
                "resource_quarantine", f"resource {name}", "critical",
                "restoration under verification; the resource stays "
                "fenced until restore/health hooks pass",
                resources=[name],
                evidence={"phase": e.get("phase"),
                          "reason": e.get("reason", ""),
                          "deadline": e.get("deadline", ""),
                          "sup": e.get("sup") or ""},
                actions=[{"label": "check the device, then verified resume",
                          "command": f"codic resource resume {name}"}],
                seed={"verify": name}))

    for p in report:
        if p["gated"] and not p["met"]:
            if p["attempts"] >= p["max_attempts"]:
                out.append(_condition(
                    "acceptance_exhausted", f"objective {p['id']}", "high",
                    f"{p['attempts']} acceptance attempts at "
                    f"max_attempts={p['max_attempts']}",
                    tickets=[p["gate"]["id"]] if p.get("gate") else [],
                    evidence={"gate": p.get("gate"), "acceptance": p.get("acceptance")},
                    actions=[{"label": "review evidence; amend criteria or add work",
                              "command": f"codic objectives"}],
                    seed={"gate": (p.get("gate") or {}).get("id"),
                          "scope": (p.get("gate") or {}).get("scope_digest")}))
            elif (p.get("gate") and p["gate"]["status"] == "cancelled"
                  and not p["gate"].get("stale") and p["all_done"]
                  and not p["active"] and not p["eligible"] and not pending):
                out.append(_condition(
                    "acceptance_failed", f"objective {p['id']}", "high",
                    p["blocked_reason"] or "acceptance gate rejected",
                    tickets=[p["gate"]["id"]],
                    evidence={"gate": p["gate"], "acceptance": p.get("acceptance")},
                    actions=[{"label": "add corrective tickets or amend criteria",
                              "command": f"codic objectives"}],
                    seed={"gate": p["gate"]["id"],
                          "scope": p["gate"].get("scope_digest")}))
        if (p["stagnant"] and p["deps_met"]
                and not (p["gated"] and p["gate"]
                         and p["gate"]["status"] == "cancelled")
                and not pending):
            out.append(_condition(
                "objective_stagnation", f"objective {p['id']}", "warning",
                f"{p['remaining']} of {p['total']} tickets remain with no active "
                f"or eligible work (blocked/held/missing)",
                tickets=list(p.get("outstanding") or p.get("missing") or []),
                evidence={"objective": p["id"], "remaining": p["remaining"],
                          "missing": p.get("missing"), "gate": p.get("gate")},
                actions=[{"label": "unblock, amend or replan the objective",
                          "command": "codic plan apply --file proposals.json"}],
                seed={"objective": p["id"], "remaining": p["remaining"],
                      "missing": sorted(p.get("missing") or [])}))

    if (not any(o.kind == "project" and o.acceptance for o in objectives_declared)
            and any(t.status == "done" for t in state.tickets.values())):
        out.append(_condition(
            "project_acceptance_missing", "project", "high",
            "tickets are done but no project objective declares independent "
            "acceptance against the SPEC",
            tickets=sorted(t.id for t in state.tickets.values()
                           if t.status == "done"),
            evidence={"done_tickets": sorted(
                t.id for t in state.tickets.values() if t.status == "done")},
            actions=[{"label": "declare a project objective with SPEC acceptance",
                      "command": "edit objectives.toml"}],
            seed="project"))

    seen: set[str] = set()
    deduped: list[dict] = []
    for d in out:
        if d["id"] in seen:
            continue
        seen.add(d["id"])
        deduped.append(_attach_created(state, d))
    return deduped


def sync(controller, decisions: list[dict], *, actor) -> list[str]:
    """Journal newly opened decisions and resolve open ones that cleared.
    Returns the decision ids opened in this pass. Idempotent across restarts."""
    from .controller import Rejection
    state = controller.state()
    live = {d["id"]: d for d in decisions}
    opened: list[str] = []
    for did, d in live.items():
        rec = state.decisions.get(did)
        if rec is not None and rec.get("status") == "open":
            continue
        gen = int(rec.get("generation", 0)) + 1 if rec is not None else 1
        try:
            controller.decision_open(f"decision-open-{did}-g{gen}", d, actor=actor)
            opened.append(did)
        except Rejection:
            continue
    for did, rec in list(state.decisions.items()):
        # Only blockers-owned decisions auto-resolve when they leave `live`.
        # Operational decisions opened directly by the reconciler or runner
        # (drain-block, window-fail, qualification, approver-capacity) are
        # resolved by their producers when the underlying condition clears -
        # they are never in `live`, and auto-resolving them here made every
        # such decision vanish on the next tick (issue #185).
        if (rec.get("status") == "open" and did not in live
                and rec.get("blocker")):
            try:
                controller.decision_resolve(
                    f"decision-resolve-{did}-g{rec.get('generation', 1)}", did,
                    resolution="condition cleared", actor=actor)
            except Rejection:
                pass
    return opened
