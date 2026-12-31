"""codic.cli — the maintainer and worker command surface.

V1 command names are kept where their V2 semantics match (ticket, board,
status, verdict, claim, submit, approve, hold/resume/cancel). Free ticket
movement is gone: lifecycle advances only through validated transitions.
Fleet admission is explicit (start/pause/resume/drain/stop). Laws are edited
as files and applied directly, with no LLM in the loop.

Every mutation takes a stable intent id via --op-id. Omit it and the CLI
mints a fresh one (a new execution). Pass the same --op-id again to retry an
intent that may already have landed; the controller returns the prior result
instead of double-applying.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import sys
import time
import uuid
from pathlib import Path

from . import (__version__, contracts, eligibility, laws,
               model, projections, resources as res_mod)
from .controller import Controller, Outcome, Rejection, _parse
from .fs import now_utc
from .journal import Journal, JournalError
from .paths import Codic

MAINT = {"role": "maintainer", "id": "cli"}

# Composition hook registry: Fleet installs its admission hooks here (at CLI
# composition time) so every Controller the CLI builds carries Fleet policy
# — monetary admission (codic_fleet.spend) and execution admission
# (codic_fleet.exec_admission). Core never imports Fleet; an empty registry
# means a Core-only deployment, where claims carry no capacity or monetary
# admission (declared-mode behavior).
CONTROLLER_HOOKS: list = []


def _controller(f, **kw) -> Controller:
    """Build a Controller and apply the composition hooks. The single place
    the CLI obtains a Controller, so Fleet policy can never be bypassed by
    an operator verb in a Fleet deployment."""
    c = Controller(f, **kw)
    for hook in CONTROLLER_HOOKS:
        hook(c)
    return c


def _codic(args) -> Codic:
    return Codic(Path(args.codic).resolve())


def _op(args) -> str:
    return args.op_id or str(uuid.uuid4())


def _emit(out: Outcome) -> int:
    tag = "duplicate of prior op" if out.deduped else "committed"
    print(json.dumps({"ok": True, "op": tag, "seq": out.seq, **out.result}, sort_keys=True))
    return 0


# -- commands --------------------------------------------------------------
def cmd_init(f: Codic, a) -> int:
    f.ensure()
    written = f.write_defaults()
    print(f"initialized {f.root}")
    for p in written:
        print(f"  wrote {p}")
    print("next: edit capacity.toml (models, roles, [coding_agents]), then "
          "`codic boot --from SPEC.md`")
    return 0


def cmd_ticket_add(f: Codic, a) -> int:
    c = _controller(f)
    return _emit(c.add_ticket(_op(a), a.id, title=a.title, role=a.role,
                              question=a.question, acceptance=a.accept,
                              files=a.file or [], deps=a.blocked_by or [],
                              priority=a.priority, actor=MAINT,
                              objective=a.objective or "",
                              resources=a.resource or [],
                              kind=getattr(a, "kind", "") or "",
                              workload=getattr(a, "workload", "") or "",
                              workload_timeout=getattr(a, "workload_timeout", 0) or 0,
                              profile=getattr(a, "profile", None),
                              requires_device=getattr(a, "requires_device",
                                                      False),
                              evidence_only=getattr(a, "evidence_only",
                                                    False),
                              labels=getattr(a, "label", None)))


def cmd_ticket_scope(f: Codic, a) -> int:
    c = _controller(f)
    g = getattr(a, "guidance", "") or ""
    if getattr(a, "guidance_file", ""):
        g = Path(a.guidance_file).read_text(errors="replace")
    return _emit(c.ticket_scope(_op(a), a.id, by=a.by,
                                guidance=(g or None),
                                contract=(getattr(a, "contract", "") or None),
                                actor={"role": "architect", "id": str(a.by)}))


def cmd_ticket_qualify(f: Codic, a) -> int:
    c = _controller(f)
    g = getattr(a, "guidance", "") or ""
    if getattr(a, "guidance_file", ""):
        g = Path(a.guidance_file).read_text(errors="replace")
    return _emit(c.ticket_qualify(_op(a), a.id, by=a.by, outcome=a.outcome,
                                  guidance=(g or None),
                                  blocked_by=(getattr(a, "blocked_by", None)
                                              or None),
                                  reason=(getattr(a, "reason", "") or None),
                                  contract=(getattr(a, "contract", "") or None),
                                  source_revision=(getattr(a, "source_revision", "")
                                                   or None),
                                  actor={"role": "architect", "id": str(a.by)}))


def cmd_ticket_qual_override(f: Codic, a) -> int:
    c = _controller(f)
    return _emit(c.qual_override(_op(a), a.id, by=a.by, reason=a.reason,
                                 actor=MAINT))


def cmd_ticket_amend(f: Codic, a) -> int:
    c = _controller(f)
    if getattr(a, "clear_producer", False):
        if any(v not in (None, [], "") for v in (
                a.question, a.accept, a.file, a.blocked_by, a.resource,
                getattr(a, "label", None),
                a.requires_device, getattr(a, "kind", None),
                getattr(a, "evidence_only", None),
                getattr(a, "workload", None),
                getattr(a, "workload_timeout", None),
                getattr(a, "amend_file", ""), getattr(a, "priority", None),
                getattr(a, "profile", None))) or \
                getattr(a, "replace_files", False) is True or \
                getattr(a, "procedural", False) is True:
            print("ticket amend: --clear-producer cannot be combined with "
                  "contract edits; run them as separate ops", file=sys.stderr)
            return 2
        return _emit(c.producer_clear(_op(a), a.id, actor=MAINT))
    q, acc, files, deps, prio = a.question, a.accept, a.file, a.blocked_by, a.priority
    prof = getattr(a, "profile", None)
    af = getattr(a, "amend_file", "")
    if af:
        data = _parse_amend_doc(Path(af).read_text())
        q = data.get("question", q)
        acc = data.get("acceptance", acc)
        files = data.get("files", files)
        deps = data.get("deps", deps)
        prio = data.get("priority", prio)
        prof = data.get("profile", prof)
    replace = bool(getattr(a, "replace_files", False))
    labels = getattr(a, "label", None)
    if af:
        labels = data.get("labels", labels)
    return _emit(c.amend_ticket(_op(a), a.id, question=q, acceptance=acc,
                                labels=labels,
                                files=files, deps=deps, priority=prio, actor=MAINT,
                                replace_files=replace,
                                resources=(a.resource if a.resource else None),
                                kind=getattr(a, "kind", None),
                                workload=getattr(a, "workload", None),
                                workload_timeout=getattr(a, "workload_timeout", None),
                                profile=prof,
                                requires_device=getattr(a, "requires_device",
                                                        None),
                                evidence_only=getattr(a, "evidence_only",
                                                      None),
                                procedural=getattr(a, "procedural", False)))


def cmd_ticket_profile(f: Codic, a) -> int:
    return _emit(_controller(f).set_profile(_op(a), a.id, profile=a.profile,
                                           actor=MAINT))


def cmd_ticket_priority(f: Codic, a) -> int:
    return _emit(_controller(f).set_priority(_op(a), a.id, priority=a.priority, actor=MAINT))


def cmd_ticket_show(f: Codic, a) -> int:
    c = _controller(f)
    state = c.state()
    t = state.get(a.id)
    if t is None:
        print(f"no ticket {a.id}", file=sys.stderr)
        return 1
    out = t.projection()
    out["priority_class"] = (t.priority_class
                             or c.capacity.priority_class_name(t.priority))
    effective = eligibility.effective_priority(state, t.id)
    out["effective_priority"] = effective
    out["effective_priority_class"] = c.capacity.priority_class_name(effective)
    out["profile"] = t.profile or c.capacity.profile_default
    out["profile_effective"] = model.effective_profile(
        t, c.capacity.profile_default)
    print(json.dumps(out, sort_keys=True, indent=1))
    return 0


def cmd_ticket_move(f: Codic, a) -> int:
    print("free ticket movement is removed; use claim/submit/verdict/approve/"
          "requeue/hold/resume/cancel (validated transitions)", file=sys.stderr)
    return 2


def cmd_claim(f: Codic, a) -> int:
    c = _controller(f)
    tid = a.id
    if tid is None or a.next:
        ready = _ready_ids(c)
        if not ready:
            print("no claimable work", file=sys.stderr)
            return 1
        tid = ready[0]
    op = _op(a)
    return _emit(c.claim(op, tid, worker=a.worker, actor={"role": a.role, "id": a.worker},
                         model_id=a.model or None, session=f"m-{tid}-{op[:12]}"))


def _payload_text(inline: str, path: str) -> str | None:
    """#229: Linux refuses an exec whose single argv string exceeds 128 KiB
    (MAX_ARG_STRLEN) - a run-log sized `--evidence` on argv killed T26-e11
    with E2BIG. Short payloads stay inline; run-log sized ones ride a file.
    Returns None when a named file cannot be read."""
    if path:
        try:
            return Path(path).read_text(errors="replace")
        except OSError:
            return None
    return inline or ""


def cmd_submit(f: Codic, a) -> int:
    c = _controller(f)
    evidence = _payload_text(a.evidence, getattr(a, "evidence_file", ""))
    if evidence is None:
        print(f"submit: cannot read --evidence-file {a.evidence_file}",
              file=sys.stderr)
        return 2
    return _emit(c.submit(_op(a), a.id, worker=a.worker, lease_epoch=a.epoch,
                          commit=a.commit, evidence=evidence,
                          actor={"role": a.role, "id": a.worker}))




def cmd_scope(f: Codic, a) -> int:
    from . import model, planning
    c = _controller(f)
    if a.action == "show":
        t = c.state().get(a.id)
        if t is None:
            print(json.dumps({"error": f"no ticket {a.id}"}))
            return 2
        out = {"ticket": t.id, "status": t.status,
               "initial": list(t.contract.get("files", [])),
               "granted": list(t.res_paths),
               "write_scope": model.effective_scope(t),
               "lease_epoch": t.lease_epoch, "leased_to": t.leased_to}
        if a.check:
            state = c.state()
            # #259: only ACTIVE reservations block. A path merely declared
            # by an unclaimed proposed ticket is reported as a claim race,
            # not a hold - the architect must not park blocked_reservation
            # against declarations that arbitration (#259, at claim)
            # resolves on its own.
            hit = planning.reservation_conflict(state, a.check, exclude=t.id,
                                                active_only=True)
            checks = {}
            for p in a.check:
                if c.policy.is_protected(p):
                    checks[p] = "protected: maintainer amendment required"
                elif any(planning.patterns_overlap(p, h)
                         for h in model.effective_scope(t)):
                    checks[p] = "already held by this ticket"
                elif hit and any(r == p for r, _ in hit[1]):
                    checks[p] = {"blocked_by": hit[0],
                                 "held": [h for r, h in hit[1] if r == p],
                                 "holder": planning.holder_note(state, hit[0]).strip(" []")}
                else:
                    declared = sorted(
                        x.id for x in state.tickets.values()
                        if x.id != t.id and x.status == "proposed"
                        and not x.leased_to and not x.quarantined
                        and any(planning.patterns_overlap(p, h)
                                for h in model.effective_scope(x)))
                    checks[p] = ("free for claim; declared also by unclaimed "
                                 f"{', '.join(declared)} - first claim wins "
                                 "(#259)" if declared else "free")
            out["check"] = checks
        print(json.dumps(out, sort_keys=True))
        return 0
    if a.action == "request":
        return _emit(c.scope_request(
            _op(a), a.id, worker=a.worker, lease_epoch=a.epoch,
            add=a.add, drop=a.drop,
            actor={"role": a.role, "id": a.worker}))
    return 2


def cmd_attempt_fail(f: Codic, a) -> int:
    c = _controller(f)
    return _emit(c.attempt_fail(_op(a), a.id, worker=a.worker, lease_epoch=a.epoch,
                                reason=a.reason, actor={"role": a.role, "id": a.worker},
                                substantive=getattr(a, "substantive", False)))


def cmd_heartbeat(f: Codic, a) -> int:
    c = _controller(f, lease_ttl_secs=a.lease_ttl)
    return _emit(c.heartbeat(_op(a), a.id, worker=a.worker, lease_epoch=a.epoch,
                             actor={"role": a.role, "id": a.worker}))


def cmd_escalate(f: Codic, a) -> int:
    """#283: non-failing infrastructure escalation by the lease holder.
    Opens a visible decision for Operations; lease and window wait are
    untouched. See Controller.escalate."""
    c = _controller(f)
    try:
        out = c.escalate(_op(a), a.id, worker=a.worker, lease_epoch=a.epoch,
                         reason=a.reason,
                         actor={"role": a.role, "id": a.worker})
    except Rejection as e:
        print(json.dumps({"ok": False, "reason": str(e)}, sort_keys=True))
        return 1
    return _emit(out)


def cmd_checkpoint(f: Codic, a) -> int:
    c = _controller(f)
    return _emit(c.checkpoint(_op(a), a.id, worker=a.worker, lease_epoch=a.epoch,
                              note=a.note, actor={"role": a.role, "id": a.worker}))


def cmd_quarantine(f: Codic, a) -> int:
    return _emit(_controller(f).quarantine(_op(a), a.id, reason=a.reason, actor=MAINT))






def _exec_mode() -> str:
    return os.environ.get("CODIC_EXECUTION", "")


def _agent_env(f: Codic) -> None:
    """Set the env the agent driver reads when it runs in-process (planner)."""
    os.environ["CODIC_ROOT"] = str(f.root)
    os.environ.setdefault("CODIC_BIN", shutil.which("codic") or str(Path(sys.argv[0]).resolve()))








def _findings(a) -> tuple[list[str], str]:
    """#229: findings an agent types can exceed the 128 KiB single-argv cap
    too; --finding-file carries one finding per file (repeatable, order:
    inline first, then files). Returns (findings, unreadable-path-or-'')."""
    findings = list(a.finding or [])
    for fp in getattr(a, "finding_file", None) or []:
        try:
            findings.append(Path(fp).read_text(errors="replace"))
        except OSError:
            return findings, fp
    return findings, ""


def cmd_verdict(f: Codic, a) -> int:
    c = _controller(f)
    findings, bad = _findings(a)
    if bad:
        print(f"verdict: cannot read {bad}", file=sys.stderr)
        return 2
    return _emit(c.verdict(_op(a), a.id, reviewer=a.reviewer, decision=a.decision,
                           findings=findings, review_of=a.commit,
                           model_id=a.model or None,
                           actor={"role": "reviewer", "id": a.reviewer}))


def cmd_accept(f: Codic, a) -> int:
    """Close a milestone/project acceptance gate. Corrective proposals are
    applied through the normal proposal/authority path after a rejection."""
    c = _controller(f)
    actor = {"role": a.role, "id": a.actor_id or a.worker}
    try:
        evidence = (Path(a.evidence_file).read_text(errors="replace")
                    if getattr(a, "evidence_file", "") else "")
    except OSError:
        evidence = ""
    out = c.acceptance_decide(_op(a), a.id, worker=a.worker, lease_epoch=a.epoch,
                              decision=a.decision, reason=a.reason,
                              evidence=evidence, commit=a.commit, actor=actor)
    corrective = None
    # #273: corrective planning follows a SUBSTANTIVE rejection only. When
    # the controller overrode the decision as stale (objective scope moved),
    # the assessment was administratively invalidated - its corrective
    # proposals are evidence about a product that no longer exists.
    if (a.decision == "reject" and getattr(a, "corrective_file", "")
            and not out.result.get("stale")):
        try:
            data = json.loads(Path(a.corrective_file).read_text())
            prop = c.propose(_op(a) + "-corrective",
                             adds=data.get("add", []), amends=data.get("amend", []),
                             actor=actor)
            corrective = prop.result
        except (OSError, ValueError, Rejection) as e:
            corrective = {"error": str(e)}
    if corrective is not None:
        print(json.dumps({"acceptance": out.result, "corrective": corrective},
                         sort_keys=True))
    else:
        print(json.dumps(out.result, sort_keys=True))
    return 0


def cmd_approve(f: Codic, a) -> int:
    c = _controller(f)
    findings, bad = _findings(a)
    if bad:
        print(f"approve: cannot read {bad}", file=sys.stderr)
        return 2
    return _emit(c.approve(_op(a), a.id, approver=a.approver, decision=a.decision,
                           findings=findings, review_of=a.commit,
                           model_id=a.model or None,
                           actor={"role": "approver", "id": a.approver}))


def cmd_requeue(f: Codic, a) -> int:
    return _emit(_controller(f).requeue(_op(a), a.id, reason=a.reason, actor=MAINT))


def cmd_hold(f: Codic, a) -> int:
    return _emit(_controller(f).hold(_op(a), a.id, reason=a.reason, actor=MAINT))








def cmd_resume(f: Codic, a) -> int:
    # `codic resume` (no id) resumes the fleet; `codic resume <id>` the ticket.
    if not getattr(a, "id", None):
        return _emit(_controller(f).fleet_control(_op(a), admission="running", actor=MAINT))
    return _emit(_controller(f).resume(_op(a), a.id, actor=MAINT))


def cmd_cancel(f: Codic, a) -> int:
    return _emit(_controller(f).cancel(_op(a), a.id, reason=a.reason, actor=MAINT))


def cmd_fleet(f: Codic, a) -> int:
    return _emit(_controller(f).fleet_control(_op(a), admission=a.action, actor=MAINT))


def _ready_ids(c: Controller) -> list[str]:
    from . import eligibility, planning
    ready = eligibility.claimable(c.state())
    if c.capacity.qualification_enforced \
            and c.policy.precond_mode != "declared":
        # #179: `claim --next` must not pick a ticket the claim gate will
        # refuse; the unqualified stay visible on the board, off the queue.
        # #240: mechanical gate kinds ARE queue-ready - claim admits them
        # without qualification (ticket_qualify refuses to issue one).
        # #288: declared mode retires the gate at claim too, so the
        # ready queue must not filter on it either.
        ready = [t for t in ready if planning.skips_qualification(t)
                 or not planning.qualification_block(t)]
    return [t.id for t in ready]


def cmd_board(f: Codic, a) -> int:
    c = _controller(f)
    state = c.state()
    projections.render(f, state, capacity=c.capacity)
    print(f.board_path.read_text())
    return 0




def cmd_resources(f: Codic, a) -> int:
    c = _controller(f)
    state = c.state()
    cap = c.capacity
    out: dict[str, dict] = {}
    for name in sorted(set(cap.resources) | set(state.resource_ledger)):
        e = state.resource_ledger.get(name, {})
        out[name] = {
            "phase": e.get("phase", "free"),
            "capacity": cap.resource_capacity(name),
            "exclusive": cap.resource_exclusive(name),
            "in_use": res_mod.in_use(state.resource_ledger, name),
            "holders": e.get("holders", {}),
            "drained": bool(e.get("drained")),
            "drain_by": e.get("drain_by", ""),
            "drain_auto": bool(e.get("drain_auto")),
            "drain_reason": e.get("drain_reason", ""),
            "sup": e.get("sup"),
            "deadline": e.get("deadline", ""),
            "reason": e.get("reason", ""),
            "windows": e.get("windows", {}),
        }
    print(json.dumps(out, sort_keys=True))
    return 0


# -- execution-scoped resource windows (#267/#268) --------------------------


def cmd_window(f: Codic, a) -> int:
    """Execution-scoped acquisition: an agent takes a resource for one
    bounded workload instead of for the whole assignment. The lease fence
    authenticates every call; waiting for a busy resource is a bounded
    blocking poll, never a busy loop."""
    import time as _time
    c = _controller(f)
    if a.action == "status":
        state = c.state()
        wins = []
        for name, e in sorted(state.resource_ledger.items()):
            for sess, w in (e.get("windows") or {}).items():
                if a.ticket and w.get("ticket") != a.ticket:
                    continue
                wins.append({"resource": name, "ticket": w.get("ticket"),
                             "session": sess, "epoch": w.get("epoch"),
                             "opened_at": w.get("at", "")})
            queue = [{"ticket": x.get("ticket"), "session": x.get("session"),
                      "epoch": x.get("epoch"), "queued_at": x.get("at", ""),
                      "position": i + 1}
                     for i, x in enumerate(e.get("window_queue") or [])
                     if not a.ticket or x.get("ticket") == a.ticket]
            if queue:
                wins.append({"resource": name, "queue": queue,
                             "last_close": e.get("window_closed_at", "")})
        print(json.dumps({"windows": wins}, sort_keys=True))
        return 0
    if a.action == "cancel":
        try:
            out = c.window_dequeue(_op(a), a.ticket, resource=a.resource,
                                   lease_epoch=a.epoch, worker=a.worker,
                                   actor={"role": a.role, "id": a.worker})
        except Rejection as e:
            print(json.dumps({"ok": False, "reason": str(e)}, sort_keys=True))
            return 1
        return _emit(out)
    if a.action == "open":
        op = _op(a)
        deadline = _time.monotonic() + max(0, a.wait)
        if a.wait > 0:
            # #277: waiting takes a durable FIFO place BEFORE polling, so
            # acquisition order is journal order - an aggressive poller
            # cannot jump the queue, and the place survives restarts.
            try:
                c.window_enqueue(op + "-wait", a.ticket,
                                 resource=a.resource, worker=a.worker,
                                 lease_epoch=a.epoch,
                                 actor={"role": a.role, "id": a.worker})
            except Rejection as e:
                msg = str(e)
                if "already holds a window" in msg:
                    pass        # already acquired: fall through to open
                elif "already queued" in msg:
                    pass        # place retained from an earlier attempt
                else:
                    print(json.dumps({"ok": False, "reason": msg},
                                     sort_keys=True))
                    return 1
        while True:
            try:
                out = c.window_open(op, a.ticket, resource=a.resource,
                                    worker=a.worker, lease_epoch=a.epoch,
                                    actor={"role": a.role, "id": a.worker})
                print(json.dumps({"ok": True, "op": "committed",
                                  "seq": out.seq, **out.result},
                                 sort_keys=True), flush=True)
                break
            except Rejection as e:
                msg = str(e)
                if "already holds a window" in msg:
                    # an agent re-running open after a crash resumes the
                    # wait on its existing window instead of failing
                    break
                if "refused:" in msg and _time.monotonic() < deadline:
                    _time.sleep(a.interval)     # busy: bounded poll, not a spin
                    continue
                print(json.dumps({"ok": False, "reason": msg},
                                 sort_keys=True))
                return 1
        # the reservation is durable; the runner now brings the lane up
        # (pre-exec hooks). Wait for ready so the workload starts on a
        # prepared device, not alongside a still-running hook.
        if a.wait == 0:
            e = c.state().resource_ledger.get(a.resource, {})
            print(json.dumps({"ok": True, "resource": a.resource,
                              "phase": e.get("phase", "")}, sort_keys=True))
            return 0
        while True:
            e = c.state().resource_ledger.get(a.resource, {})
            phase = e.get("phase", "")
            if phase == "ready":
                print(json.dumps({"ok": True, "resource": a.resource,
                                  "phase": "ready"}, sort_keys=True))
                return 0
            if phase in ("quarantined", "draining"):
                print(json.dumps({"ok": False, "resource": a.resource,
                                  "phase": phase,
                                  "reason": e.get("reason", "")},
                                 sort_keys=True))
                return 1
            if _time.monotonic() >= deadline:
                print(json.dumps({
                    "ok": False, "resource": a.resource, "phase": phase,
                    "reason": f"window reserved but lane not ready within "
                              f"{a.wait}s; keep waiting with 'codic window "
                              f"status', or release with 'codic window "
                              f"close {a.ticket} --resource {a.resource} "
                              f"--worker {a.worker} --epoch {a.epoch}'"},
                    sort_keys=True))
                return 1
            _time.sleep(a.interval)
    if a.action == "close":
        try:
            out = c.window_close(_op(a), a.ticket, resource=a.resource,
                                 lease_epoch=a.epoch, worker=a.worker,
                                 actor={"role": a.role, "id": a.worker})
        except Rejection as e:
            print(json.dumps({"ok": False, "reason": str(e)}, sort_keys=True))
            return 1
        return _emit(out)
    return 2


# -- #248: authenticated handoff + authoritative read-only queries ---------







SERVE_COMMANDS = ("ping", "ticket", "resources", "admission", "handoff")






def cmd_budget(f: Codic, a) -> int:
    c = _controller(f)
    if a.action == "list":
        state = c.state()
        print(json.dumps({"currency": c.policy.currency,
                          "require_cap": c.policy.require_cap,
                          "caps": c.policy.caps,
                          "instances": state.budgets}, sort_keys=True))
        return 0
    if a.action == "spend":
        return _emit(c.budget_spend(_op(a), a.key, usd=a.usd, tokens=a.tokens,
                                    note=a.note, actor=MAINT))
    return 2




def cmd_policy(f: Codic, a) -> int:
    from . import policy as policy_mod
    action = getattr(a, "action", "show") or "show"
    try:
        p = policy_mod.Policy.load(f.policy_path)
    except Exception as e:  # noqa: BLE001
        print(json.dumps({"valid": False, "error": str(e)}, sort_keys=True))
        return 1
    summary = {"authority": {"spend_classes": p.spend_classes,
                             "auto_amend": p.auto_amend,
                             "scope_files": p.scope_files},
               "budget": {"metered": p.metered, "cap_claims": p.cap_claims},
               "preconditions": {"mode": p.precond_mode,
                                 "rules": len(p.precond_rules)},
               "grants": "policy-declared" if p.grants else "builtin-baseline"}
    if action == "validate":
        print(json.dumps({"valid": True, **summary}, sort_keys=True))
        return 0
    if action in ("apply", "revoke", "history"):
        import hashlib
        c = _controller(f)
        if action == "apply":
            digest = hashlib.sha256(
                f.policy_path.read_bytes() if f.policy_path.exists()
                else b"").hexdigest()
            return _emit(c.policy_apply(_op(a), digest=digest,
                                        reason=a.reason or "policy file applied",
                                        actor=_kactor(a)))
        if action == "revoke":
            return _emit(c.policy_revoke(_op(a), scope=a.scope or "",
                                         reason=a.reason or "",
                                         actor=_kactor(a)))
        from .journal import Journal
        for ev in Journal(f.events_dir).read():
            if ev.type == "policy.apply":
                print(f"rev {ev.payload['new_rev']}: apply digest="
                      f"{ev.payload['digest'][:12]} by {ev.payload['by']} "
                      f"at {ev.at}: {ev.payload['reason']}")
            elif ev.type == "policy.revoke":
                print(f"rev {c.state().policy_rev}: revoke {ev.payload['scope']} "
                      f"by {ev.payload['by']} at {ev.at}: {ev.payload['reason']}")
        return 0
    print(json.dumps(summary, sort_keys=True))
    return 0


def cmd_fact(f: Codic, a) -> int:
    c = _controller(f)
    act = _kactor(a, f, a.id)
    if a.action == "verdict":
        return _emit(c.verdict_record(_op(a), a.id, kind=a.kind,
                                      decision=a.decision,
                                      findings=a.findings or "",
                                      evidence=a.evidence or "", actor=act))
    if a.action == "integration":
        return _emit(c.integration_record(_op(a), a.id, target=a.target,
                                          commit=a.commit,
                                          target_commit=a.target_commit,
                                          actor=act))
    if a.action == "target":
        return _emit(c.target_record(_op(a), a.id, name=a.name,
                                     commit=a.commit, actor=act))
    if a.action == "scope-check":
        return _emit(c.scope_check_record(_op(a), a.id, ok=not a.fail,
                                          paths=a.path, actor=act))
    if a.action == "attestation":
        return _emit(c.attestation_record(_op(a), a.id,
                                          attestation_kind=a.kind,
                                          subject=a.subject, actor=act))
    if a.action == "check":
        return _emit(c.check_record(_op(a), a.id, name=a.name,
                                    ok=not a.fail, actor=act))
    raise SystemExit(f"unknown fact action {a.action!r}")


def cmd_override(f: Codic, a) -> int:
    c = _controller(f)
    return _emit(c.override_record(_op(a), a.id, precondition=a.precondition,
                                   reason=a.reason, actor=_kactor(a, f, a.id)))


def cmd_complete(f: Codic, a) -> int:
    c = _controller(f)
    return _emit(c.work_complete(_op(a), a.id, actor=_kactor(a, f, a.id)))


def cmd_objectives(f: Codic, a) -> int:
    from . import objectives as obj_mod
    c = _controller(f)
    declared = obj_mod.load(f.objectives_path)
    print(json.dumps(obj_mod.report(c.state(), declared), sort_keys=True))
    return 0






_ADMISSION = {"start": "running", "pause": "paused", "resume": "running",
              "drain": "draining", "stop": "stopped"}


def cmd_admission(f: Codic, a) -> int:
    """Top-level fleet verbs (SPEC 3): start/pause/resume/drain/stop."""
    a.action = a.admission
    return cmd_fleet(f, _map_admission(a))












def cmd_decide(f: Codic, a) -> int:
    """Resolve one decision by stable id (legacy: list index). Safe mechanical
    resolutions act; other decisions are acknowledged and print the action."""
    from . import blockers
    c = _controller(f)
    human = _human_decisions(c)
    blockers.sync(c, human, actor=MAINT)
    human = _human_decisions(c)
    target = str(getattr(a, "target", "") or "")
    b = next((d for d in human if d["id"] == target), None)
    if b is None and target.isdigit():
        idx = int(target)
        if 0 <= idx < len(human):
            b = human[idx]
    if b is None:
        # #283: producer-opened decisions (worker escalations, window
        # yields) are not derived blockers conditions, so they never
        # appear in the compute list above. An open decision addressed
        # by its stable id resolves directly.
        rec = c.state().decisions.get(target)
        if rec is not None and rec.get("status") == "open":
            try:
                c.decision_ack(f"decision-ack-{target}-{_op(a)}", target,
                               action="", actor=MAINT)
            except Rejection:
                pass
            out = c.decision_resolve(_op(a), target, actor=MAINT,
                                     resolution="resolved by maintainer")
            blockers.sync(c, _human_decisions(c), actor=MAINT)
            return _emit(out)
        print(f"no decision {target!r} (have {len(human)})", file=sys.stderr)
        return 1
    try:
        c.decision_ack(f"decision-ack-{b['id']}-{_op(a)}", b["id"],
                       action=b.get("action", ""), actor=MAINT)
    except Rejection:
        pass
    if b["kind"] == "resource_quarantine":
        out = c.resource_resume(_op(a), b["resources"][0], actor=MAINT)
    elif b["kind"] == "quarantine":
        tid = b["tickets"][0]
        out = c.resume(_op(a), tid, actor=MAINT)
        t = c.state().get(tid)
        if t is not None and t.status == "implementing":
            out = c.requeue(_op(a) + "-requeue", tid,
                            reason="quarantine resolved", actor=MAINT)
    else:
        print(json.dumps({"decision": b, "action": b["action"]}, sort_keys=True))
        out = None
    blockers.sync(c, _human_decisions(c), actor=MAINT)
    if out is not None:
        return _emit(out)
    return 0






RUNNER_HEARTBEAT_STALE_SECS = 120


def cmd_runner(f: Codic, a) -> int:
    pidp = f.runner_pid_path
    if a.action == "status":
        # #283: liveness comes from the durable heartbeat every runner
        # tick writes, falling back to the pidfile every launch mode now
        # writes. pid:null alone is never authoritative: a direct or
        # foreground runner registers both records, so null means no
        # runner has run (or has run since records were cleared).
        hb = {}
        try:
            hb = json.loads(f.runner_heartbeat_path.read_text())
        except (OSError, ValueError):
            hb = {}
        pid = hb.get("pid")
        if pid is None and pidp.exists():
            try:
                pid = int(pidp.read_text().strip())
            except ValueError:
                pid = None
        alive = False
        if pid:
            try:
                os.kill(int(pid), 0)
                alive = True
            except OSError:
                alive = False
        last_tick = str(hb.get("at") or "")
        age = None
        if last_tick:
            try:
                age = max(0, int((_parse(now_utc())
                                  - _parse(last_tick)).total_seconds()))
            except (ValueError, TypeError):
                age, last_tick = None, ""
        log = str(hb.get("log") or f.runner_log_path)
        # #291: surface a live synchronous gate (command, elapsed,
        # child liveness) so a healthy long gate is distinguishable
        # from a dead runner; the heartbeat thread keeps `at` fresh
        # while the gate runs, which is what `responsive` measures.
        gate_out = None
        gate = hb.get("gate") or {}
        if isinstance(gate, dict) and gate.get("cmd"):
            gpid = gate.get("pid") or 0
            child_alive = False
            if gpid:
                try:
                    os.kill(int(gpid), 0)
                    child_alive = True
                except (OSError, TypeError, ValueError):
                    child_alive = False
            elapsed = None
            try:
                if gate.get("started_at"):
                    elapsed = max(0, int(time.time()
                                         - float(gate["started_at"])))
            except (TypeError, ValueError):
                elapsed = None
            gate_out = {"command": str(gate.get("cmd")),
                        "pid": int(gpid) if gpid else None,
                        "elapsed_secs": elapsed,
                        "child_alive": child_alive}
        print(json.dumps({
            "running": alive, "pid": pid, "log": log,
            "last_tick": last_tick or None,
            "heartbeat_age_secs": age,
            "responsive": bool(alive and age is not None
                               and age <= RUNNER_HEARTBEAT_STALE_SECS),
            "gate": gate_out},
            sort_keys=True))
        return 0
    if a.action == "stop":
        if not pidp.exists():
            print(json.dumps({"stopped": False, "reason": "no pidfile"}))
            return 0
        pid = int(pidp.read_text().strip())
        try:
            os.kill(pid, signal.SIGTERM)
            print(json.dumps({"stopped": pid}))
        except OSError as e:
            print(json.dumps({"stopped": False, "error": str(e)}))
        pidp.unlink(missing_ok=True)
        return 0
    return 2


def cmd_ticket_prioritize(f: Codic, a) -> int:
    return _emit(_controller(f).set_priority(_op(a), a.id, priority=a.level,
                                            actor=MAINT))


def _parse_amend_doc(text: str) -> dict:
    """Parse an amendment file: JSON, or simple `key: value` lines."""
    if text.lstrip().startswith("{"):
        return json.loads(text)
    data: dict = {}
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        k, v = line.split(":", 1)
        k, v = k.strip(), v.strip()
        if k in ("files", "deps"):
            data[k] = [x.strip() for x in v.strip("[]").split(",") if x.strip()]
        elif k == "priority":
            data[k] = v
        else:
            data[k] = v
    return data


def cmd_law_history(f: Codic, a) -> int:
    for ev in Journal(f.events_dir).read():
        if ev.type == "law.apply":
            print(json.dumps({"seq": ev.seq, "at": ev.at, "law_rev": ev.payload["law_rev"],
                              "digest": ev.payload["digest"],
                              "laws": ev.payload.get("laws", [])}, sort_keys=True))
    return 0






def cmd_events(f: Codic, a) -> int:
    for ev in Journal(f.events_dir).read():
        print(json.dumps(ev.to_dict(), sort_keys=True))
    return 0


def cmd_law(f: Codic, a) -> int:
    if a.action == "list":
        for law in laws.load(f.laws_dir):
            print(json.dumps(law, sort_keys=True))
        return 0
    if a.action == "history":
        return cmd_law_history(f, a)
    if a.action == "apply":
        loaded = laws.load(f.laws_dir)  # validates schema; fails closed
        rev = max((l["revision"] for l in loaded), default=0)
        digest = contracts.digest({"laws": sorted(l["id"] for l in loaded)})
        return _emit(_controller(f).apply_law(_op(a), law_rev=rev, digest=digest,
                                             actor=MAINT, laws_summary=laws.summary(loaded)))
    if a.action == "validate":
        try:
            laws.load_file(Path(a.target))
        except Exception as e:  # noqa: BLE001
            print(json.dumps({"valid": False, "error": str(e)}, sort_keys=True))
            return 1
        print(json.dumps({"valid": True, "file": a.target}, sort_keys=True))
        return 0
    if a.action == "explain":
        for law in laws.load(f.laws_dir):
            if law["id"] == a.target:
                print(json.dumps(law, sort_keys=True))
                return 0
        print(f"no law {a.target}", file=sys.stderr)
        return 1
    return 2




# -- Phase 4: knowledge and context (core-side; docs/design/knowledge-model.md)


def _kactor(a, f=None, tid=None):
    """Actor for a mutating verb. A launch-issued --token overrides the
    self-asserted --by/--role: the identity is whatever Fleet signed, so a
    launched agent cannot claim a role it was not issued (policy-authority).
    """
    tok = str(getattr(a, "token", "") or "")
    if tok:
        from . import identity
        try:
            bound = identity.verify(f, tok, ticket=str(tid or ""))
        except identity.TokenError as e:
            raise SystemExit(f"launch token refused: {e}")
        return {"role": bound["role"], "id": bound["id"]}
    return {"role": getattr(a, "role", "maintainer") or "maintainer",
            "id": str(getattr(a, "by", "") or "cli")}


def _text_or_file(a, text_attr="body", file_attr="body_file"):
    text = getattr(a, text_attr, "") or ""
    if getattr(a, file_attr, ""):
        text = Path(getattr(a, file_attr)).read_text()
    return text


def _kv_pairs(pairs):
    out = {}
    for p in pairs or []:
        if "=" not in p:
            raise SystemExit(f"expected key=value, got {p!r}")
        k, v = p.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def cmd_knowledge(f: Codic, a) -> int:
    from . import knowledge as kmod
    c = _controller(f)
    act = _kactor(a)
    if a.action == "add":
        links = []
        for l in a.link or []:
            if ":" not in l:
                raise SystemExit(f"--link must be type:target, got {l!r}")
            t, tgt = l.split(":", 1)
            links.append({"type": t, "target": tgt})
        entry = {"id": a.id, "kind": a.kind, "title": a.title,
                 "body": _text_or_file(a), "scope": a.scope,
                 "conditions": _kv_pairs(a.cond),
                 "generalization": a.generalization or "",
                 "links": links, "evidence": list(a.evidence or [])}
        return _emit(c.knowledge_add(_op(a), entry, actor=act))
    if a.action == "list":
        rows, nxt = kmod.query(c.state(), kind=a.kind, scope=a.scope,
                               standing=a.standing, lifecycle=a.lifecycle,
                               limit=a.limit)
        return _print_entries(rows, nxt)
    if a.action == "query":
        rows, nxt = kmod.query(c.state(), kind=a.kind, scope=a.scope,
                               standing=a.standing, text=a.text,
                               since=a.since, ticket=a.ticket,
                               limit=a.limit, cursor=a.cursor or 0)
        return _print_entries(rows, nxt)
    if a.action == "show":
        e = c.state().knowledge.get(a.id)
        if e is None:
            print(f"no entry {a.id!r}", file=sys.stderr)
            return 1
        print(json.dumps(e.projection(), sort_keys=True, indent=1))
        return 0
    if a.action == "history":
        chain = kmod.history(c.state(), a.id)
        for e in chain:
            print(f"{e.id} [{e.kind}/{e.standing}/{e.lifecycle}] {e.title}")
            for v in e.validated_by:
                print(f"    standing -> {v['standing']} by {v['by']} "
                      f"at {v['at']}")
            for d in e.disputes:
                print(f"    disputed by {d['by']} at {d['at']}: {d['reason']}")
        return 0
    if a.action == "validate":
        return _emit(c.knowledge_validate(_op(a), a.id, standing=a.standing,
                                          evidence=a.evidence or "",
                                          actor=act))
    if a.action == "dispute":
        return _emit(c.knowledge_dispute(_op(a), a.id, reason=a.reason,
                                         evidence=a.evidence or "",
                                         actor=act))
    if a.action == "withdraw":
        return _emit(c.knowledge_withdraw(_op(a), a.id, reason=a.reason,
                                          actor=act))
    if a.action == "supersede":
        return _emit(c.knowledge_supersede(_op(a), a.id, a.old,
                                           reason=a.reason, actor=act))
    if a.action == "link":
        return _emit(c.knowledge_link(_op(a), a.id, link_type=a.type,
                                      target=a.target, actor=act))
    if a.action == "note":
        if a.note_action != "add":
            raise SystemExit("unknown note action")
        if not (a.text or a.text_file):
            raise SystemExit("note add needs --text or --text-file")
        return _emit(c.note_add(_op(a), session=a.session,
                                text=_text_or_file(a, "text", "text_file"),
                                ticket=a.ticket, worker=a.worker,
                                lease_epoch=a.epoch, actor=act))
    if a.action == "checkpoint":
        if a.checkpoint_action == "record":
            if not a.session:
                raise SystemExit("checkpoint record needs --session")
            if not (a.wip or a.wip_file):
                raise SystemExit("checkpoint record needs --wip or --wip-file")
            return _emit(c.checkpoint_record(
                _op(a), session=a.session, wip=_text_or_file(a, "wip", "wip_file"),
                sha=a.sha or "", artifacts=a.artifact, ticket=a.ticket,
                worker=a.worker, lease_epoch=a.epoch, actor=act))
        if a.checkpoint_action == "verify":
            if not a.id:
                raise SystemExit("checkpoint verify needs <id>")
            return _emit(c.checkpoint_verify(_op(a), a.id, ok=not a.missing,
                                             reason=a.reason or "",
                                             actor=act))
    raise SystemExit(f"unknown knowledge action {a.action!r}")


def _print_entries(rows, nxt) -> int:
    for e in rows:
        preview = (e.body or "").strip().splitlines()
        preview = preview[0][:100] if preview else ""
        print(f"{e.id} [{e.kind}/{e.standing}/{e.lifecycle}] "
              f"scope={e.scope} {e.title} :: {preview}")
    if nxt is not None:
        print(f"-- more: codic knowledge query --cursor {nxt}")
    return 0


def cmd_context(f: Codic, a) -> int:
    from . import context as ctx_mod, objectives as obj_mod
    c = _controller(f)
    pol = c.policy
    if a.ticket:
        view, budget_default = "ticket", pol.context_ticket
    elif a.objective:
        view, budget_default = "objective", pol.context_objective
    elif a.session or a.anchor:
        view, budget_default = "caller", pol.context_project
    else:
        view, budget_default = "project", pol.context_project
    budget = a.budget or budget_default
    objs = []
    try:
        objs = obj_mod.load(f.objectives_path)
    except Exception:
        pass
    try:
        bundle = ctx_mod.build_bundle(
            c.state(), view=view, ticket=a.ticket, objective=a.objective,
            session=a.session, anchors=a.anchor or (),
            excludes=a.exclude or (), budget=budget,
            notes_per_ticket=pol.context_notes_per_ticket,
            values=_kv_pairs(a.value), include_superseded=a.include_superseded,
            objectives=objs)
    except ValueError as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1
    if a.json:
        print(json.dumps(bundle, sort_keys=True, indent=1))
        return 3 if bundle["incomplete_context"] else 0
    if bundle["incomplete_context"]:
        print(json.dumps({"incomplete_context": True,
                          "mandatory_omitted": bundle["mandatory_omitted"],
                          "budget": bundle["budget"],
                          "mandatory_tokens": bundle["mandatory_tokens"]},
                         sort_keys=True))
        print("mandatory context does not fit the budget; raise --budget or "
              "narrow the view (never launch blind)", file=sys.stderr)
        return 3
    print(f"# codic context: view={bundle['view']} "
          f"estimated_tokens={bundle['estimated_tokens']}/{bundle['budget']}")
    cur = None
    for item in bundle["items"]:
        cls = item["class"]
        if cls != cur:
            cur = cls
            print(f"\n## {cls}")
        print(item["text"])
    if bundle["remainder_hint"]:
        print(f"\n{bundle['remainder_hint']}")
    return 0


def build_parser():
    """Build the Core parser; returns (parser, subparsers, mut).

    The composition shim (`codicil_cli`) lets `codic_fleet.cli.register`
    add Fleet verbs onto the same operator surface.
    """
    p = argparse.ArgumentParser(prog="codic", description="Codicil V2 control plane")
    p.add_argument("--codic", default=".codic", help="path to the .codic root")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    def mut(sp):
        sp.add_argument("--op-id", dest="op_id", default="",
                        help="stable intent id; reuse to retry, omit for a new execution")
        sp.add_argument("--token", default="",
                        help="launch-issued actor identity token; replaces "
                             "self-asserted --by/--role when present")

    s = sub.add_parser("init"); s.set_defaults(fn=cmd_init)

    t = sub.add_parser("ticket").add_subparsers(dest="action", required=True)
    ta = t.add_parser("add"); mut(ta)
    ta.add_argument("id"); ta.add_argument("--title", required=True)
    ta.add_argument("--role", required=True); ta.add_argument("--question", required=True)
    ta.add_argument("--accept", required=True); ta.add_argument("--file", action="append")
    ta.add_argument("--blocked-by", action="append")
    ta.add_argument("--priority", default=None,
                    help="priority class name or integer (default: normal)")
    ta.add_argument("--profile", default=None,
                    help="execution profile name (default: profile.default)")
    ta.add_argument("--resource", action="append", help="required managed resource")
    ta.add_argument("--requires-device", dest="requires_device",
                    action="store_true", default=False,
                    help="contract needs the device lane ([harness] "
                         "device_resource) for its whole attempt (#210)")
    ta.add_argument("--kind", default="", help="validation for a supervised window")
    ta.add_argument("--evidence-only", dest="evidence_only",
                    action="store_true", default=False,
                    help="verification-only contract: the run-log evidence is "
                         "the work product; zero tree changes may submit (#242)")
    ta.add_argument("--workload", default="", help="validation workload command")
    ta.add_argument("--workload-timeout", dest="workload_timeout", type=int, default=0)
    ta.add_argument("--objective", default="")
    ta.add_argument("--label", action="append", default=None,
                    help="ticket label (repeatable; comma-separated values are split)")
    ta.set_defaults(fn=cmd_ticket_add)
    tam = t.add_parser("amend"); mut(tam)
    tam.add_argument("id"); tam.add_argument("--question"); tam.add_argument("--accept")
    tam.add_argument("--file", action="append"); tam.add_argument("--blocked-by", action="append")
    tam.add_argument("--resource", action="append")
    tam.add_argument("--requires-device", dest="requires_device",
                     action="store_const", const=True, default=None,
                     help="declare the device obligation (#210)")
    tam.add_argument("--no-requires-device", dest="requires_device",
                     action="store_const", const=False,
                     help="drop the device obligation (#210)")
    tam.add_argument("--evidence-only", dest="evidence_only",
                     action="store_const", const=True, default=None,
                     help="declare the verification-only obligation (#242)")
    tam.add_argument("--no-evidence-only", dest="evidence_only",
                     action="store_const", const=False,
                     help="drop the verification-only obligation (#242)")
    tam.add_argument("--kind", default=None); tam.add_argument("--workload", default=None)
    tam.add_argument("--workload-timeout", dest="workload_timeout", type=int, default=None)
    tam.add_argument("--amend-file", dest="amend_file", default="")
    tam.add_argument("--label", action="append", default=None,
                     help="replace the ticket label list (repeatable; "
                          "comma-separated values are split; --label '' clears)")
    tam.add_argument("--replace-files", dest="replace_files", action="store_true",
                     help="replace the declared file list instead of adding to it "
                          "(default: --file unions with the existing scope, #175)")
    tam.add_argument("--priority", default=None,
                     help="priority class name or integer")
    tam.add_argument("--profile", default=None,
                     help="execution profile name")
    tam.add_argument("--procedural", action="store_true",
                     help="declare the amendment a procedural clarification "
                          "(evidence pointers, timing discipline): keeps the "
                          "active lease and the qualification. Refused if it "
                          "changes acceptance, scope, role, kind, gate "
                          "definition, resources, or deps (#269)")
    tam.add_argument("--clear-producer", dest="clear_producer",
                     action="store_true",
                     help="drop a stale producer commit + rejected_commit "
                          "pointer on a proposed ticket (#232); not "
                          "combinable with contract edits")
    tam.set_defaults(fn=cmd_ticket_amend)
    tp = t.add_parser("priority"); mut(tp)
    tp.add_argument("id"); tp.add_argument("priority")
    tp.set_defaults(fn=cmd_ticket_priority)
    tp2 = t.add_parser("profile"); mut(tp2)
    tp2.add_argument("id"); tp2.add_argument("profile")
    tp2.set_defaults(fn=cmd_ticket_profile)
    tpr = t.add_parser("prioritize"); mut(tpr)
    tpr.add_argument("id"); tpr.add_argument("level")
    tpr.set_defaults(fn=cmd_ticket_prioritize)
    ts = t.add_parser("show"); ts.add_argument("id"); ts.set_defaults(fn=cmd_ticket_show)
    tsc = t.add_parser("scope"); mut(tsc)
    tsc.add_argument("id")
    tsc.add_argument("--by", required=True, help="architect session name")
    tsc.add_argument("--guidance", default="", help="implementation plan text")
    tsc.add_argument("--guidance-file", dest="guidance_file", default="")
    tsc.add_argument("--contract", default="",
                     help="contract digest prefix the plan was written against")
    tsc.set_defaults(fn=cmd_ticket_scope)
    tq = t.add_parser("qualify"); mut(tq)
    tq.add_argument("id")
    tq.add_argument("--by", required=True, help="architect session name")
    tq.add_argument("--outcome", required=True,
                    help="qualified | self_sufficient | blocked_dependency | "
                         "blocked_reservation | research_required | "
                         "contract_correction | maintainer_decision")
    tq.add_argument("--guidance", default="", help="qualification report text")
    tq.add_argument("--guidance-file", dest="guidance_file", default="")
    tq.add_argument("--reason", default="",
                    help="required for blocked outcomes: what would unblock")
    tq.add_argument("--blocked-by", dest="blocked_by", action="append",
                    default=[], metavar="TICKET",
                    help="blocked_dependency only: name the blocking ticket(s) "
                         "(repeatable; ride the qualification, never overwrite "
                         "declared deps; the re-qualify runs on their real "
                         "completion)")
    tq.add_argument("--contract", default="",
                    help="contract digest prefix the report was written against")
    tq.add_argument("--source-revision", dest="source_revision", default="",
                    help="source revision investigated (binding for "
                         "interface-change revalidation)")
    tq.set_defaults(fn=cmd_ticket_qualify)
    tqo = t.add_parser("qual-override"); mut(tqo)
    tqo.add_argument("id")
    tqo.add_argument("--by", required=True, help="maintainer name")
    tqo.add_argument("--reason", required=True)
    tqo.set_defaults(fn=cmd_ticket_qual_override)
    tm = t.add_parser("move"); tm.add_argument("id"); tm.add_argument("state")
    tm.set_defaults(fn=cmd_ticket_move)

    for name, fn in (("requeue", cmd_requeue), ("hold", cmd_hold),
                     ("resume", cmd_resume), ("cancel", cmd_cancel)):
        sp = sub.add_parser(name); mut(sp)
        if name == "resume":
            sp.add_argument("id", nargs="?")
        else:
            sp.add_argument("id")
        if name in ("requeue", "hold", "cancel"):
            sp.add_argument("--reason", required=True)
        sp.set_defaults(fn=fn)

    cl = sub.add_parser("claim"); mut(cl)
    cl.add_argument("id", nargs="?"); cl.add_argument("--next", action="store_true")
    cl.add_argument("--worker", required=True); cl.add_argument("--role", default="implementer")
    cl.add_argument("--model", default=""); cl.set_defaults(fn=cmd_claim)

    sb = sub.add_parser("submit"); mut(sb)
    sb.add_argument("id"); sb.add_argument("--worker", required=True)
    sb.add_argument("--epoch", type=int, required=True); sb.add_argument("--commit", required=True)
    # #229: exactly one evidence form; the file form is the one that survives
    # a long-context session's run log (argv strings cap at 128 KiB).
    evg = sb.add_mutually_exclusive_group(required=True)
    evg.add_argument("--evidence", default="")
    evg.add_argument("--evidence-file", default="")
    sb.add_argument("--role", default="implementer")
    sb.set_defaults(fn=cmd_submit)


    wn = sub.add_parser("window")
    wa = wn.add_subparsers(dest="action", required=True)
    wo = wa.add_parser("open"); mut(wo)
    wo.add_argument("ticket"); wo.add_argument("--resource", required=True)
    wo.add_argument("--worker", required=True)
    wo.add_argument("--epoch", type=int, required=True)
    wo.add_argument("--role", default="implementer")
    wo.add_argument("--wait", type=int, default=3600,
                    help="seconds to wait for the lane to become ready; "
                         "0 returns as soon as the reservation is made")
    wo.add_argument("--interval", type=float, default=2.0,
                    help="poll interval while waiting")
    wo.set_defaults(fn=cmd_window)
    wc = wa.add_parser("close"); mut(wc)
    wc.add_argument("ticket"); wc.add_argument("--resource", required=True)
    wc.add_argument("--worker", required=True)
    wc.add_argument("--epoch", type=int, required=True)
    wc.add_argument("--role", default="implementer")
    wc.set_defaults(fn=cmd_window)
    wx = wa.add_parser("cancel"); mut(wx)
    wx.add_argument("ticket"); wx.add_argument("--resource", required=True)
    wx.add_argument("--worker", required=True)
    wx.add_argument("--epoch", type=int, required=True)
    wx.add_argument("--role", default="implementer")
    wx.set_defaults(fn=cmd_window)
    ws = wa.add_parser("status"); mut(ws)
    ws.add_argument("ticket", nargs="?", default="")
    ws.set_defaults(fn=cmd_window)

    af = sub.add_parser("attempt-fail"); mut(af)
    af.add_argument("id"); af.add_argument("--worker", required=True)
    af.add_argument("--epoch", type=int, required=True); af.add_argument("--reason", required=True)
    af.add_argument("--substantive", action="store_true",
                    help="work-product failure (eligible for profile escalation); "
                         "infra/provider/quota failures must not set this")
    af.add_argument("--role", default="implementer"); af.set_defaults(fn=cmd_attempt_fail)

    sc = sub.add_parser("scope")
    sc.add_argument("action", choices=["show", "request"])
    sc.add_argument("id")
    sc.add_argument("--add", action="append", default=[])
    sc.add_argument("--drop", action="append", default=[])
    sc.add_argument("--check", action="append", default=[])
    sc.add_argument("--worker", default="")
    sc.add_argument("--epoch", type=int, default=0)
    sc.add_argument("--role", default="implementer")
    mut(sc); sc.set_defaults(fn=cmd_scope)



    hb = sub.add_parser("heartbeat"); mut(hb)
    hb.add_argument("id"); hb.add_argument("--worker", required=True)
    hb.add_argument("--epoch", type=int, required=True); hb.add_argument("--role", default="implementer")
    hb.add_argument("--lease-ttl", type=int, default=3600); hb.set_defaults(fn=cmd_heartbeat)

    esc = sub.add_parser("escalate"); mut(esc)
    esc.add_argument("id"); esc.add_argument("--worker", required=True)
    esc.add_argument("--epoch", type=int, required=True); esc.add_argument("--role", default="implementer")
    esc.add_argument("--reason", required=True); esc.set_defaults(fn=cmd_escalate)

    ck = sub.add_parser("checkpoint"); mut(ck)
    ck.add_argument("id"); ck.add_argument("--worker", required=True)
    ck.add_argument("--epoch", type=int, required=True); ck.add_argument("--note", required=True)
    ck.add_argument("--role", default="implementer"); ck.set_defaults(fn=cmd_checkpoint)

    qz = sub.add_parser("quarantine"); mut(qz)
    qz.add_argument("id"); qz.add_argument("--reason", required=True)
    qz.set_defaults(fn=cmd_quarantine)




    vd = sub.add_parser("verdict"); mut(vd)
    vd.add_argument("id"); vd.add_argument("decision", choices=["accept", "reject"])
    vd.add_argument("--reviewer", required=True); vd.add_argument("--commit", required=True)
    vd.add_argument("--finding", action="append"); vd.add_argument("--model", default="")
    vd.add_argument("--finding-file", action="append", default=[])
    vd.set_defaults(fn=cmd_verdict)

    apv = sub.add_parser("approve"); mut(apv)
    apv.add_argument("id"); apv.add_argument("decision", choices=["accept", "reject"])
    apv.add_argument("--approver", required=True); apv.add_argument("--commit", required=True)
    apv.add_argument("--finding", action="append"); apv.add_argument("--model", default="")
    apv.add_argument("--finding-file", action="append", default=[])
    apv.set_defaults(fn=cmd_approve)

    acp = sub.add_parser("accept"); mut(acp)
    acp.add_argument("id"); acp.add_argument("--worker", required=True)
    acp.add_argument("--epoch", type=int, required=True)
    acp.add_argument("--decision", required=True, choices=["accept", "reject"])
    acp.add_argument("--commit", required=True); acp.add_argument("--reason", default="")
    acp.add_argument("--evidence-file", default="")
    acp.add_argument("--corrective-file", default="")
    acp.add_argument("--role", default="integrator"); acp.add_argument("--actor-id", default="")
    acp.set_defaults(fn=cmd_accept)

    fl = sub.add_parser("fleet"); mut(fl)
    fl.add_argument("action", choices=["start", "pause", "resume", "drain", "stop"])
    fl.set_defaults(fn=lambda f, a: cmd_fleet(f, _map_admission(a)))

    b = sub.add_parser("board"); b.set_defaults(fn=cmd_board)
    rs = sub.add_parser("resources"); rs.set_defaults(fn=cmd_resources)
    bd = sub.add_parser("budget")
    bd.add_argument("action", choices=["list", "spend"])
    bd.add_argument("key", nargs="?", default="")
    bd.add_argument("--usd", type=float, default=0.0)
    bd.add_argument("--tokens", type=int, default=0)
    bd.add_argument("--note", default="")
    mut(bd); bd.set_defaults(fn=cmd_budget)
    po = sub.add_parser("policy")
    po.add_argument("action", nargs="?", default="show",
                    choices=["show", "validate", "apply", "revoke", "history"])
    mut(po)
    po.add_argument("--reason", default="")
    po.add_argument("--scope", default="")
    po.add_argument("--by", default="cli")
    po.add_argument("--role", default="maintainer")
    po.set_defaults(fn=cmd_policy)
    ob = sub.add_parser("objectives"); ob.set_defaults(fn=cmd_objectives)
    ev = sub.add_parser("events"); ev.add_argument("--limit", type=int, default=0)
    ev.set_defaults(fn=cmd_events)

    lw = sub.add_parser("law")
    lw.add_argument("action", choices=["list", "apply", "history", "validate", "explain"])
    lw.add_argument("target", nargs="?", default="")
    mut(lw); lw.set_defaults(fn=cmd_law)


    dcd = sub.add_parser("decide"); mut(dcd); dcd.add_argument("target")
    dcd.set_defaults(fn=cmd_decide)
    rnr = sub.add_parser("runner"); rnr.add_argument("action", choices=["status", "stop"])
    rnr.set_defaults(fn=cmd_runner)
    for name in ("start", "pause", "drain", "stop"):
        sp = sub.add_parser(name); mut(sp)
        sp.set_defaults(fn=cmd_admission, admission=name)

    # Phase 4: knowledge and context (core verbs)
    kn = sub.add_parser("knowledge")
    ka = kn.add_subparsers(dest="action", required=True)
    kadd = ka.add_parser("add"); mut(kadd)
    kadd.add_argument("id"); kadd.add_argument("--kind", required=True)
    kadd.add_argument("--title", required=True)
    kadd.add_argument("--body", default="")
    kadd.add_argument("--body-file", default="")
    kadd.add_argument("--scope", default="project")
    kadd.add_argument("--cond", action="append", metavar="K=V")
    kadd.add_argument("--generalization", default="")
    kadd.add_argument("--link", action="append", metavar="TYPE:TARGET")
    kadd.add_argument("--evidence", action="append")
    kadd.add_argument("--by", default="cli"); kadd.add_argument("--role",
                                                               default="maintainer")
    kadd.set_defaults(fn=cmd_knowledge)
    kl = ka.add_parser("list")
    kl.add_argument("--kind", default=None); kl.add_argument("--scope", default=None)
    kl.add_argument("--standing", default=None); kl.add_argument("--lifecycle", default=None)
    kl.add_argument("--limit", type=int, default=50)
    kl.set_defaults(fn=cmd_knowledge)
    kq = ka.add_parser("query")
    kq.add_argument("--kind", default=None); kq.add_argument("--scope", default=None)
    kq.add_argument("--standing", default=None); kq.add_argument("--text", default="")
    kq.add_argument("--since", default=""); kq.add_argument("--ticket", default="")
    kq.add_argument("--limit", type=int, default=50)
    kq.add_argument("--cursor", type=int, default=0)
    kq.set_defaults(fn=cmd_knowledge)
    kshow = ka.add_parser("show"); kshow.add_argument("id")
    kshow.set_defaults(fn=cmd_knowledge)
    khist = ka.add_parser("history"); khist.add_argument("id")
    khist.set_defaults(fn=cmd_knowledge)
    for name, req in (("validate", True), ("dispute", True),
                      ("withdraw", True), ("supersede", True),
                      ("link", True)):
        kv = ka.add_parser(name); mut(kv); kv.add_argument("id")
        if name == "validate":
            kv.add_argument("--standing", required=True,
                            choices=["accepted", "refuted"])
            kv.add_argument("--evidence", default="")
        if name == "dispute":
            kv.add_argument("--reason", required=True)
            kv.add_argument("--evidence", default="")
        if name == "withdraw":
            kv.add_argument("--reason", required=True)
        if name == "supersede":
            kv.add_argument("--old", required=True)
            kv.add_argument("--reason", required=True)
        if name == "link":
            kv.add_argument("--type", required=True)
            kv.add_argument("--target", required=True)
        kv.add_argument("--by", default="cli")
        kv.add_argument("--role", default="maintainer")
        kv.set_defaults(fn=cmd_knowledge)
    knote = ka.add_parser("note"); mut(knote)
    knote.add_argument("note_action", choices=["add"])
    knote.add_argument("--session", required=True)
    knote.add_argument("--text", default="")
    knote.add_argument("--text-file", default="")
    knote.add_argument("--ticket", default=None)
    knote.add_argument("--worker", default=None)
    knote.add_argument("--epoch", type=int, default=None)
    knote.add_argument("--by", default="cli")
    knote.add_argument("--role", default="implementer")
    knote.set_defaults(fn=cmd_knowledge)
    kck = ka.add_parser("checkpoint"); mut(kck)
    kck.add_argument("checkpoint_action", choices=["record", "verify"])
    kck.add_argument("id", nargs="?")
    kck.add_argument("--session", default="")
    kck.add_argument("--wip", default="")
    kck.add_argument("--wip-file", default="")
    kck.add_argument("--sha", default="")
    kck.add_argument("--artifact", action="append")
    kck.add_argument("--ticket", default=None)
    kck.add_argument("--worker", default=None)
    kck.add_argument("--epoch", type=int, default=None)
    kck.add_argument("--missing", action="store_true")
    kck.add_argument("--reason", default="")
    kck.add_argument("--by", default="cli")
    kck.add_argument("--role", default="maintainer")
    kck.set_defaults(fn=cmd_knowledge)

    fa = sub.add_parser("fact")
    faa = fa.add_subparsers(dest="action", required=True)
    fv = faa.add_parser("verdict"); mut(fv); fv.add_argument("id")
    fv.add_argument("--kind", required=True)
    fv.add_argument("--decision", required=True, choices=["accept", "reject"])
    fv.add_argument("--findings", default="")
    fv.add_argument("--evidence", default="")
    fv.add_argument("--by", default="cli"); fv.add_argument("--role",
                                                           default="reviewer")
    fv.set_defaults(fn=cmd_fact)
    fi = faa.add_parser("integration"); mut(fi); fi.add_argument("id")
    fi.add_argument("--target", required=True); fi.add_argument("--commit", required=True)
    fi.add_argument("--target-commit", default="",
                    help="integration-target commit the check was bound to")
    fi.add_argument("--by", default="cli"); fi.add_argument("--role", default="integrator")
    fi.set_defaults(fn=cmd_fact)
    ftg = faa.add_parser("target"); mut(ftg); ftg.add_argument("id")
    ftg.add_argument("--name", required=True, help="integration target branch")
    ftg.add_argument("--commit", required=True,
                     help="the target's current commit (recorded by Fleet)")
    ftg.add_argument("--by", default="cli"); ftg.add_argument("--role", default="integrator")
    ftg.set_defaults(fn=cmd_fact)
    fs = faa.add_parser("scope-check"); mut(fs); fs.add_argument("id")
    fs.add_argument("--fail", action="store_true"); fs.add_argument("--path", action="append")
    fs.add_argument("--by", default="cli"); fs.add_argument("--role", default="supervisor")
    fs.set_defaults(fn=cmd_fact)
    ft = faa.add_parser("attestation"); mut(ft); ft.add_argument("id")
    ft.add_argument("--kind", required=True); ft.add_argument("--subject", required=True)
    ft.add_argument("--by", default="cli"); ft.add_argument("--role", default="supervisor")
    ft.set_defaults(fn=cmd_fact)
    fc = faa.add_parser("check"); mut(fc); fc.add_argument("id")
    fc.add_argument("--name", required=True); fc.add_argument("--fail", action="store_true")
    fc.add_argument("--by", default="cli"); fc.add_argument("--role", default="supervisor")
    fc.set_defaults(fn=cmd_fact)

    ov = sub.add_parser("override"); mut(ov); ov.add_argument("id")
    ov.add_argument("--precondition", required=True)
    ov.add_argument("--reason", required=True)
    ov.add_argument("--by", default="cli"); ov.add_argument("--role", default="maintainer")
    ov.set_defaults(fn=cmd_override)

    cp = sub.add_parser("complete"); mut(cp); cp.add_argument("id")
    cp.add_argument("--by", default="cli"); cp.add_argument("--role", default="implementer")
    cp.set_defaults(fn=cmd_complete)

    cx = sub.add_parser("context")
    cx.add_argument("--ticket", default=None)
    cx.add_argument("--objective", default=None)
    cx.add_argument("--session", default=None)
    cx.add_argument("--anchor", action="append")
    cx.add_argument("--exclude", action="append")
    cx.add_argument("--budget", type=int, default=0)
    cx.add_argument("--value", action="append", metavar="K=V")
    cx.add_argument("--include-superseded", action="store_true")
    cx.add_argument("--json", action="store_true")
    cx.set_defaults(fn=cmd_context)

    return p, sub, mut


ADMISSION_MAP = {"start": "running", "pause": "paused", "resume": "running",
                 "drain": "draining", "stop": "stopped"}


def _map_admission(a):
    a.action = ADMISSION_MAP[a.action]
    return a


def main(argv=None) -> int:
    p, _sub, _mut = build_parser()
    args = p.parse_args(argv)
    f = _codic(args)
    try:
        return args.fn(f, args)
    except Rejection as e:
        print(f"refused: {e}", file=sys.stderr)
        return 1
    except JournalError as e:
        print(f"journal error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
