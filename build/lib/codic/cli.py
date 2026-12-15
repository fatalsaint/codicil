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
import subprocess
import sys
import time
import uuid
from pathlib import Path

from . import (__version__, attloop, contracts, eligibility, handoff, laws,
               model, projections, resources as res_mod)
from .controller import Controller, Outcome, Rejection
from .journal import Journal, JournalError
from .paths import Codic

MAINT = {"role": "maintainer", "id": "cli"}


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
    c = Controller(f)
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
                                                    False)))


def cmd_ticket_scope(f: Codic, a) -> int:
    c = Controller(f)
    g = getattr(a, "guidance", "") or ""
    if getattr(a, "guidance_file", ""):
        g = Path(a.guidance_file).read_text(errors="replace")
    return _emit(c.ticket_scope(_op(a), a.id, by=a.by,
                                guidance=(g or None),
                                contract=(getattr(a, "contract", "") or None),
                                actor={"role": "architect", "id": str(a.by)}))


def cmd_ticket_qualify(f: Codic, a) -> int:
    c = Controller(f)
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
    c = Controller(f)
    return _emit(c.qual_override(_op(a), a.id, by=a.by, reason=a.reason,
                                 actor=MAINT))


def cmd_ticket_amend(f: Codic, a) -> int:
    c = Controller(f)
    if getattr(a, "clear_producer", False):
        if any(v not in (None, [], "") for v in (
                a.question, a.accept, a.file, a.blocked_by, a.resource,
                a.requires_device, getattr(a, "kind", None),
                getattr(a, "evidence_only", None),
                getattr(a, "workload", None),
                getattr(a, "workload_timeout", None),
                getattr(a, "amend_file", ""), getattr(a, "priority", None),
                getattr(a, "profile", None))) or \
                getattr(a, "replace_files", False) is True:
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
    return _emit(c.amend_ticket(_op(a), a.id, question=q, acceptance=acc,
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
                                                      None)))


def cmd_ticket_profile(f: Codic, a) -> int:
    return _emit(Controller(f).set_profile(_op(a), a.id, profile=a.profile,
                                           actor=MAINT))


def cmd_ticket_priority(f: Codic, a) -> int:
    return _emit(Controller(f).set_priority(_op(a), a.id, priority=a.priority, actor=MAINT))


def cmd_ticket_show(f: Codic, a) -> int:
    c = Controller(f)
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
    c = Controller(f)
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
    c = Controller(f)
    evidence = _payload_text(a.evidence, getattr(a, "evidence_file", ""))
    if evidence is None:
        print(f"submit: cannot read --evidence-file {a.evidence_file}",
              file=sys.stderr)
        return 2
    return _emit(c.submit(_op(a), a.id, worker=a.worker, lease_epoch=a.epoch,
                          commit=a.commit, evidence=evidence,
                          actor={"role": a.role, "id": a.worker}))


def cmd_evidence(f: Codic, a) -> int:
    """#256: run one gate command HERE (the implementer's worktree) and
    record its result - exit code, output, and the tree bytes it ran
    against - for the next finalize to ingest into the submission
    evidence. Ticket and epoch default to the worker session's
    CODIC_TICKET/CODIC_EPOCH, so an implementer needs no ledger identity
    beyond its own environment."""
    from . import attachments
    tid = a.id or os.environ.get("CODIC_TICKET", "")
    epoch = (a.epoch if a.epoch is not None
             else os.environ.get("CODIC_EPOCH", ""))
    if not tid or not str(epoch).isdigit():
        print("evidence attach: no ticket/epoch context - pass <id> --epoch N "
              "or run inside a worker session", file=sys.stderr)
        return 2
    cwd = Path.cwd()
    t0 = time.time()
    try:
        cp = subprocess.run(["bash", "-lc", a.cmd], cwd=str(cwd),
                            capture_output=True, text=True, timeout=a.timeout)
        code = cp.returncode
        out = (cp.stdout or "") + ("" if not (cp.stderr or "") else
                                   ("\n" if cp.stdout else "") + (cp.stderr or ""))
    except subprocess.TimeoutExpired:
        code, out = 124, f"<attachment: timed out after {a.timeout}s>"
    head, clean = attachments.head_state(cwd)
    rec = attachments.record(f, tid, int(epoch), cmd=a.cmd, exit_code=code,
                             output=out, head=head, clean=clean,
                             tree=attachments.tree_sha(cwd),
                             duration=time.time() - t0)
    print(json.dumps({"ok": True, "record": rec.name, "ticket": str(tid),
                      "epoch": int(epoch), "exit": code, "bytes": len(out),
                      "bound": "decided-at-collect"}, sort_keys=True))
    return 0 if code == 0 else 1


def cmd_scope(f: Codic, a) -> int:
    from . import model, planning
    c = Controller(f)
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
    c = Controller(f)
    return _emit(c.attempt_fail(_op(a), a.id, worker=a.worker, lease_epoch=a.epoch,
                                reason=a.reason, actor={"role": a.role, "id": a.worker},
                                substantive=getattr(a, "substantive", False)))


def cmd_heartbeat(f: Codic, a) -> int:
    c = Controller(f, lease_ttl_secs=a.lease_ttl)
    return _emit(c.heartbeat(_op(a), a.id, worker=a.worker, lease_epoch=a.epoch,
                             actor={"role": a.role, "id": a.worker}))


def cmd_checkpoint(f: Codic, a) -> int:
    c = Controller(f)
    return _emit(c.checkpoint(_op(a), a.id, worker=a.worker, lease_epoch=a.epoch,
                              note=a.note, actor={"role": a.role, "id": a.worker}))


def cmd_quarantine(f: Codic, a) -> int:
    return _emit(Controller(f).quarantine(_op(a), a.id, reason=a.reason, actor=MAINT))


def cmd_reconcile(f: Codic, a) -> int:
    from . import backend as backend_mod
    from .reconciler import reconcile
    c = Controller(f, lease_ttl_secs=a.lease_ttl)
    report = reconcile(c, backend_mod.get_backend(a.backend, f), now=a.now or None)
    print(json.dumps(report, sort_keys=True))
    return 0


def cmd_run(f: Codic, a) -> int:
    from . import backend as backend_mod
    from .merge import GitMergeBackend, MockMergeBackend
    from .runner import Runner
    c = Controller(f, lease_ttl_secs=a.lease_ttl)
    backend_name = a.backend or str(c.capacity.harness.get("backend", ""))
    if backend_name not in ("mock", "herdr", "none"):
        print("run: no backend configured; pass --backend or set [harness].backend",
              file=sys.stderr)
        return 2
    if backend_name == "herdr":
        if not c.capacity.real_agent_ready():
            print("run: [harness].backend=herdr but no real coding agent is configured "
                  "(every model needs agent_model and a [coding_agents.<kind>].launch); "
                  "refusing to fall back to mock", file=sys.stderr)
            return 2
        be = backend_mod.get_backend("herdr", f)
        if getattr(be, "name", "") != "herdr":
            print("run: herdr is not available in PATH", file=sys.stderr)
            return 2
        from .harness import AgentBackend
        hc = c.capacity.harness
        be = AgentBackend(session=str(hc.get("herdr_session", "")),
                          workspace=str(hc.get("workspace", "codic")),
                          start_timeout_secs=int(
                              hc.get("start_timeout_secs", 60) or 60))
        merge = GitMergeBackend(f.repo)
    else:
        be = backend_mod.get_backend(backend_name, f)
        merge = MockMergeBackend(f.sessions_dir / "refs")
    r = Runner(c, be, control=a.control, cwd=a.cwd or str(f.repo),
               max_workers=a.max_workers, merge_backend=merge)
    r.run(interval=a.interval, max_ticks=a.max_ticks)
    return 0


def _exec_mode() -> str:
    return os.environ.get("CODIC_EXECUTION", "")


def _agent_env(f: Codic) -> None:
    """Set the env the agent driver reads when it runs in-process (planner)."""
    os.environ["CODIC_ROOT"] = str(f.root)
    os.environ.setdefault("CODIC_BIN", shutil.which("codic") or str(Path(sys.argv[0]).resolve()))


def cmd_worker(f: Codic, a) -> int:
    mode = _exec_mode()
    if mode == "real":
        from .agent_worker import run_worker
        return run_worker()
    if mode == "mock":
        from .mock_worker import run_worker
        return run_worker()
    print("worker: CODIC_EXECUTION is unset; workers are launched by `codic run`/`codic boot`",
          file=sys.stderr)
    return 2


def cmd_reviewer(f: Codic, a) -> int:
    mode = _exec_mode()
    if mode == "real":
        from .agent_worker import run_reviewer
        return run_reviewer()
    if mode == "mock":
        from .mock_worker import run_reviewer
        return run_reviewer()
    print("reviewer: CODIC_EXECUTION is unset", file=sys.stderr)
    return 2


def cmd_approver(f: Codic, a) -> int:
    mode = _exec_mode()
    if mode == "real":
        from .agent_worker import run_approver
        return run_approver()
    if mode == "mock":
        from .mock_worker import run_approver
        return run_approver()
    print("approver: CODIC_EXECUTION is unset", file=sys.stderr)
    return 2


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
    c = Controller(f)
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
    c = Controller(f)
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
    if a.decision == "reject" and getattr(a, "corrective_file", ""):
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
    c = Controller(f)
    findings, bad = _findings(a)
    if bad:
        print(f"approve: cannot read {bad}", file=sys.stderr)
        return 2
    return _emit(c.approve(_op(a), a.id, approver=a.approver, decision=a.decision,
                           findings=findings, review_of=a.commit,
                           model_id=a.model or None,
                           actor={"role": "approver", "id": a.approver}))


def cmd_requeue(f: Codic, a) -> int:
    return _emit(Controller(f).requeue(_op(a), a.id, reason=a.reason, actor=MAINT))


def cmd_hold(f: Codic, a) -> int:
    return _emit(Controller(f).hold(_op(a), a.id, reason=a.reason, actor=MAINT))


def cmd_resolve(f: Codic, a) -> int:
    """Integration recovery surface (issue #142): show state, claim the
    resolver role, submit a resolution for focused re-review, or escalate a
    non-mechanical conflict back to implementation."""
    from . import worktree
    c = Controller(f)
    integrator = str(a.integrator or "").strip()
    actor = {"role": "integrator", "id": integrator or "integrator"}
    if a.action == "show":
        t = c.state().get(a.id)
        if t is None:
            print(json.dumps({"ok": False, "error": f"no ticket {a.id}"}))
            return 2
        print(json.dumps({"integration": dict(t.integration), "ok": True,
                          "status": t.status, "ticket": a.id}, sort_keys=True))
        return 0
    if a.action == "claim":
        if not integrator:
            print(json.dumps({"ok": False, "error": "--integrator is required"}))
            return 2
        return _emit(c.recover_claim(_op(a), a.id, integrator=integrator,
                                     actor=actor))
    if a.action == "escalate":
        if not integrator:
            print(json.dumps({"ok": False, "error": "--integrator is required"}))
            return 2
        return _emit(c.resolve_escalate(_op(a), a.id, integrator=integrator,
                                        reason=a.reason, actor=actor))
    # submit: validate the mechanical rules before the transition. The agent
    # commits in its recovery worktree, so collect the objects from CWD.
    if not integrator:
        print(json.dumps({"ok": False, "error": "--integrator is required"}))
        return 2
    t = c.state().get(a.id)
    integ = dict((t.integration or {}) if t else {})
    sha = str(a.commit or "").strip()
    cwd = Path.cwd()
    workdir = cwd if (cwd / ".git").exists() else None
    if workdir is not None:
        worktree.fetch_into(f.repo, cwd, sha)
    base = str(integ.get("recover_base") or integ.get("base") or "")
    if not base:
        base = subprocess.run(
            ["git", "-C", str(f.repo), "rev-parse",
             c.capacity.integration_branch],
            capture_output=True, text=True).stdout.strip()
    problems = worktree.validate_resolution(f.repo, workdir, sha,
                                            str(integ.get("impl_commit") or ""),
                                            base,
                                            list(integ.get("conflict_paths") or []))
    if problems:
        print(json.dumps({"errors": problems, "ok": False}, sort_keys=True))
        return 2
    evidence = _payload_text(a.evidence, getattr(a, "evidence_file", ""))
    if evidence is None:
        print(f"resolve: cannot read --evidence-file {a.evidence_file}",
              file=sys.stderr)
        return 2
    # #243: the mechanical/substantive call is computed HERE, from git, not
    # trusted from the caller: the comparison runs against the
    # already-reviewed implementation inside the validated objects.
    impl_c = str(integ.get("impl_commit") or "")
    try:
        substantive = not (impl_c and
                           worktree.delta_is_mechanical(f.repo, impl_c, sha,
                                                        target=base))
    except Exception:  # noqa: BLE001 - conservative
        substantive = True
    return _emit(c.resolve_submit(_op(a), a.id, integrator=integrator,
                                  commit=sha, evidence=evidence,
                                  model=getattr(a, "model", ""),
                                  substantive=substantive,
                                  actor=actor))


def cmd_launch(f: Codic, a) -> int:
    """`codic launch clear <id>`: after repairing the environment, re-enable
    claims for a ticket whose consecutive launch failures paused them
    (#140). A successful launch also clears the counter on its own."""
    from . import fs
    from .runner import read_launch_failures
    notes = read_launch_failures(f)
    cleared = a.id in notes
    if cleared:
        del notes[a.id]
        d = f.state / "lifecycle"
        d.mkdir(parents=True, exist_ok=True)
        fs.atomic_write(d / "launch.json", json.dumps(notes, sort_keys=True))
    print(json.dumps({"cleared": cleared, "ok": True, "ticket": a.id},
                     sort_keys=True))
    return 0


def cmd_attempts(f: Codic, a) -> int:
    """`codic attempts clear <id>`: re-enable dispatch for a ticket paused
    by consecutive non-substantive attempt failures (#158). Amending the
    contract already re-opens attempts (a new digest restarts the chain);
    use this when retrying the unchanged contract is now reasonable. Also
    re-arms architect scoping paused by repeated launch failures (#169)."""
    from .runner import clear_scope_retries
    cleared = attloop.clear(f, a.id)
    scoped = clear_scope_retries(f, a.id)
    print(json.dumps({"cleared": cleared or scoped, "ok": True, "ticket": a.id},
                     sort_keys=True))
    return 0


def cmd_resume(f: Codic, a) -> int:
    # `codic resume` (no id) resumes the fleet; `codic resume <id>` the ticket.
    if not getattr(a, "id", None):
        return _emit(Controller(f).fleet_control(_op(a), admission="running", actor=MAINT))
    return _emit(Controller(f).resume(_op(a), a.id, actor=MAINT))


def cmd_cancel(f: Codic, a) -> int:
    return _emit(Controller(f).cancel(_op(a), a.id, reason=a.reason, actor=MAINT))


def cmd_fleet(f: Codic, a) -> int:
    return _emit(Controller(f).fleet_control(_op(a), admission=a.action, actor=MAINT))


def _ready_ids(c: Controller) -> list[str]:
    from . import eligibility, planning
    ready = eligibility.claimable(c.state())
    if c.capacity.qualification_enforced:
        # #179: `claim --next` must not pick a ticket the claim gate will
        # refuse; the unqualified stay visible on the board, off the queue.
        # #240: mechanical gate kinds ARE queue-ready - claim admits them
        # without qualification (ticket_qualify refuses to issue one).
        ready = [t for t in ready if planning.skips_qualification(t)
                 or not planning.qualification_block(t)]
    return [t.id for t in ready]


def cmd_board(f: Codic, a) -> int:
    c = Controller(f)
    state = c.state()
    projections.render(f, state, capacity=c.capacity)
    print(f.board_path.read_text())
    return 0


def cmd_status(f: Codic, a) -> int:
    c = Controller(f)
    state = c.state()
    counts: dict[str, int] = {}
    for t in state.tickets.values():
        key = "ready" if model.is_ready(state, t) else (
            "blocked" if model.is_blocked(state, t) else t.status)
        counts[key] = counts.get(key, 0) + 1
    memo = eligibility.effective_priorities(state)
    ordered = eligibility.priority_order(state, state.tickets.values(), memo)
    from .runner import read_launch_failures, read_orphans
    orph = read_orphans(f)
    lfail = read_launch_failures(f)
    alnotes = attloop.read(f)
    tickets = [
        {"id": t.id, "status": t.status,
         "orphaned": (t.status == "implementing"
                      and f"{t.id}|e{t.lease_epoch}" in orph),
         "launch_blocked": (int((lfail.get(t.id) or {}).get("count") or 0)
                            >= model.LAUNCH_LIMIT),
         "attempt_loop": int((alnotes.get(t.id) or {}).get("count") or 0)
                         or None,
         "orphaned_commit": dict(t.orphaned) or None,
         "integration": (dict(t.integration) if t.integration else None),
         "reservations": list(t.res_paths),
         "declared": t.priority,
         "declared_class": (t.priority_class
                            or c.capacity.priority_class_name(t.priority)),
         "effective": memo.get(t.id, t.priority),
         "effective_class": c.capacity.priority_class_name(
             memo.get(t.id, t.priority)),
         "profile": t.profile or c.capacity.profile_default,
         "profile_effective": model.effective_profile(
             t, c.capacity.profile_default),
         "model_degraded": dict(t.degraded) or None,
         "scope_fail": dict(t.scope_fail) or None,
         "escalations": t.escalations}
        for t in ordered
    ]
    print(json.dumps({
        "admission": state.admission, "law_rev": state.law_rev,
        "seq": state.seq, "counts": counts,
        "priorities": {"default": c.capacity.priority_default,
                       "classes": c.capacity.priority_classes,
                       "tickets": tickets},
        "profiles": {"default": c.capacity.profile_default,
                     "configured": {n: {s: v for s, v in p.items() if v}
                                    for n, p in c.capacity.profiles.items()},
                     "max_escalations": c.capacity.max_escalations},
    }, sort_keys=True))
    return 0


def cmd_resources(f: Codic, a) -> int:
    c = Controller(f)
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
        }
    print(json.dumps(out, sort_keys=True))
    return 0


# -- #248: authenticated handoff + authoritative read-only queries ---------

def admission_view(f: Codic, res: str):
    """Shared fail-closed admission answer for the CLI AND the socket:
    (view, None) when the journal is readable and the resource is known,
    else (None, reason). Missing journal, unreadable state, or unknown
    resource is never an admit."""
    try:
        c = Controller(f)
        if not f.events_dir.exists():
            return None, f"admission-unknown: no journal at {f.events_dir}"
        state = c.state()
        if res not in state.resource_ledger \
                and res not in c.capacity.resources:
            return None, ("admission-unknown: no such resource in capacity "
                          "or ledger")
        return handoff.admission(state, res), None
    except Exception as e:
        return None, f"admission-unknown: {e}"


def cmd_handoff_verify(f: Codic, a) -> int:
    """Verify a supervisor handoff against the authoritative journal. The
    reason for every refusal is recorded in the reply (signature,
    stale-epoch, future-epoch, quarantine-drift, fenced-since-issue,
    drain-drift, unknown-ticket)."""
    state = Controller(f).state()
    ok, reason, payload = handoff.verify(f, a.payload, a.sig, state=state)
    rep: dict = {"ok": ok, "reason": reason, "handoff": payload}
    if ok and payload.get("resource"):
        rep["admission"] = handoff.admission(state, payload["resource"])
    print(json.dumps(rep, sort_keys=True))
    return 0 if ok else 1


def cmd_query(f: Codic, a) -> int:
    """Authoritative, read-only admission query - journal replay only, no
    writer lock, no appends. FAILS CLOSED: a missing/unreadable journal or
    an unknown resource answers admission-unknown with exit 2, so hooks and
    watchdogs cannot treat "could not check" as "not quarantined". With
    --admit the exit code is the decision: 0 admit, 1 deny, 2 unknown."""
    out, unknown = admission_view(f, str(a.resource))
    if out is None:
        print(json.dumps({"resource": str(a.resource), "admit": False,
                          "reason": unknown}, sort_keys=True))
        return 2
    print(json.dumps(out, sort_keys=True))
    return 0 if (out["admit"] or not a.admit) else 1


SERVE_COMMANDS = ("ping", "ticket", "resources", "admission", "handoff")


def serve_respond(f: Codic, req: dict, peer_uid) -> dict:
    """One read-only query round. Everything that could mutate - claim,
    submit, verdict, drain, amend - is unreachable from here by
    construction: this dispatch only ever reads replayed state. The peer
    uid (SO_PEERCRED) is echoed for attribution. Like the CLI, every
    "cannot read state" answer is an error, never a permissive default."""
    out: dict = {"peer_uid": peer_uid}
    cmd = str(req.get("cmd") or "")
    if cmd not in SERVE_COMMANDS:
        out.update({"ok": False,
                    "error": f"{cmd!r} is not a read-only command "
                             f"(allowed: {', '.join(SERVE_COMMANDS)})"})
        return out
    if cmd != "ping" and not f.events_dir.exists():
        # a wrong or empty --codic root must not masquerade as a healthy
        # all-free ledger (fail CLOSED, same contract as the CLI exit 2)
        out.update({"ok": False,
                    "error": f"state unavailable: no journal at {f.events_dir}"})
        return out
    try:
        c = Controller(f)
        if cmd == "ping":
            out.update({"ok": True, "pong": True})
        elif cmd == "ticket":
            t = c.state().get(str(req.get("id") or ""))
            if t is None:
                out.update({"ok": False, "error": "no such ticket"})
            else:
                out.update({"ok": True, "ticket": t.projection()})
        elif cmd == "resources":
            ledger = c.state().resource_ledger
            out.update({"ok": True, "resources": {
                n: {"phase": e.get("phase", "free"),
                    "holders": e.get("holders", {}),
                    "drained": bool(e.get("drained")),
                    "drain_by": e.get("drain_by", ""),
                    "reason": e.get("reason", "")}
                for n, e in sorted(ledger.items())}})
        elif cmd == "admission":
            view, unknown = admission_view(f, str(req.get("resource") or ""))
            if view is None:
                out.update({"ok": False, "error": unknown})
            else:
                out.update({"ok": True, "admission": view})
        elif cmd == "handoff":
            ok, reason, payload = handoff.verify(
                f, str(req.get("payload") or ""), str(req.get("sig") or ""))
            out.update({"ok": ok, "reason": reason, "handoff": payload})
    except Exception as e:
        # fail closed: a query that cannot read state reports unavailability,
        # never a permissive default
        out.update({"ok": False, "error": f"state unavailable: {e}"})
    return out


def cmd_serve(f: Codic, a) -> int:
    """Read-only query socket for the #248 deploy split: run this under the
    controller identity, which owns .codic state at 0600; worker sessions
    get only the socket - they can ask, never write. One newline-delimited
    JSON request per connection: {"cmd": "ticket"|"resources"|"admission"
    |"handoff"|"ping", ...}. Never takes the writer lock, never appends."""
    import socket
    import struct
    path = Path(a.socket)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        # bind(2) follows symlinks: a planted link in a shared dir would
        # move the controller's socket to an attacker-chosen path
        print(f"{path}: refusing to bind through a symlink", file=sys.stderr)
        return 2
    if path.exists():
        try:    # never steal a live socket: probe before unlinking
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            probe.connect(str(path))
            probe.close()
            print(f"{path}: a server already answers there", file=sys.stderr)
            return 1
        except OSError:
            path.unlink()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        srv.bind(str(path))
        # mode BEFORE listen: no window where a loose umask admits strangers
        os.chmod(path, 0o660 if a.group_readable else 0o600)
    except OSError as e:
        print(f"{path}: bind failed: {e}", file=sys.stderr)
        srv.close()
        return 2
    srv.listen(8)

    def _bye(signum, frame):
        raise KeyboardInterrupt      # run the finally block: drop the socket
    signal.signal(signal.SIGTERM, _bye)
    print(json.dumps({"serving": str(path), "read_only": True,
                      "commands": list(SERVE_COMMANDS)}), flush=True)
    try:
        while True:
            conn, _ = srv.accept()
            try:
                conn.settimeout(5)   # a silent peer cannot starve the
                uid = None           # surface for everyone else
                try:
                    _pid, uid, _gid = struct.unpack(
                        "iII", conn.getsockopt(socket.SOL_SOCKET,
                                               socket.SO_PEERCRED, 12))
                except OSError:
                    pass
                with conn.makefile("rwb") as rf:
                    line = rf.readline(65536)
                    if line:
                        try:
                            req = json.loads(line)
                        except Exception:
                            req = {}
                        rep = serve_respond(f, req if isinstance(req, dict)
                                            else {}, uid)
                        rf.write((json.dumps(rep, sort_keys=True)
                                  + "\n").encode())
                        rf.flush()
            except Exception:      # one broken or hostile connection must
                pass               # never take the query surface down
            finally:
                conn.close()
    except KeyboardInterrupt:
        pass
    finally:
        srv.close()
        path.unlink(missing_ok=True)
    return 0


def cmd_budget(f: Codic, a) -> int:
    c = Controller(f)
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


def cmd_resource(f: Codic, a) -> int:
    from datetime import datetime, timedelta, timezone
    c = Controller(f)
    if a.action == "drain":
        return _emit(c.resource_drain(_op(a), a.name, actor=MAINT))
    if a.action == "resume":
        state = c.state()
        e = state.resource_ledger.get(a.name, {})
        if e.get("phase") == "quarantined":
            cap = c.capacity
            hooks = ((cap.resource_hooks(a.name).get("restore") or [])
                     + (cap.resource_hooks(a.name).get("health") or []))
            if not hooks:
                print(f"resource {a.name} is quarantined and has no restore/health "
                      f"hooks; cannot verify safe state", file=sys.stderr)
                return 2
            session = f"sup-{a.name}-verify"
            deadline = (datetime.now(timezone.utc)
                        + timedelta(seconds=cap.resource_recovery_deadline(a.name))
                        ).strftime("%Y-%m-%dT%H:%M:%SZ")
            out = c.resource_verify(_op(a), a.name, session=session,
                                    deadline=deadline, actor=MAINT)
            from .supervisor import Supervisor
            Supervisor(f.state / "supervisors").launch(
                session, hooks, timeout=cap.resource_recovery_deadline(a.name))
            print(json.dumps({"resource": a.name, "verification": "started",
                              "session": session,
                              "result": out.result}, sort_keys=True))
            return 0
        return _emit(c.resource_resume(_op(a), a.name, actor=MAINT))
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
               "budget": {"metered": p.metered, "cap_claims": p.cap_claims}}
    if action == "validate":
        print(json.dumps({"valid": True, **summary}, sort_keys=True))
        return 0
    print(json.dumps(summary, sort_keys=True))
    return 0


def cmd_objectives(f: Codic, a) -> int:
    from . import objectives as obj_mod
    c = Controller(f)
    declared = obj_mod.load(f.objectives_path)
    print(json.dumps(obj_mod.report(c.state(), declared), sort_keys=True))
    return 0


def cmd_blockers(f: Codic, a) -> int:
    from . import blockers, objectives as obj_mod
    from .runner import (read_launch_failures, read_merge_infra,
                         read_orphans)
    c = Controller(f)
    state = c.state()
    out = blockers.compute(state, capacity=c.capacity, policy=c.policy,
                           laws_list=laws.load(f.laws_dir),
                           objectives_declared=obj_mod.load(f.objectives_path),
                           worker_orphans=read_orphans(f),
                           launch_failures=read_launch_failures(f),
                           merge_infra=read_merge_infra(f),
                           attempt_loop=attloop.read(f))
    print(json.dumps(out, sort_keys=True))
    return 1 if out else 0


def cmd_plan(f: Codic, a) -> int:
    from . import objectives as obj_mod, planning
    c = Controller(f)
    actor = {"role": a.role, "id": a.actor_id or "planner"}
    if getattr(a, "from_", None):
        from .agent_worker import plan_from_spec
        try:
            _agent_env(f)
            data = plan_from_spec([Path(p) for p in a.from_], f.repo)
        except SystemExit as e:
            print(f"plan: {e}", file=sys.stderr)
            return 2
        if not getattr(a, "apply", False):
            print(json.dumps({"proposals": data}, sort_keys=True))
            return 0
        from . import objectives as obj_mod
        if data.get("objectives") and not obj_mod.load(f.objectives_path):
            try:
                f.objectives_path.write_text(obj_mod.render(
                    obj_mod.from_plan(data.get("objectives") or [])))
            except obj_mod.ObjectiveError as e:
                print(f"plan: invalid objectives: {e}", file=sys.stderr)
                return 2
        return _emit(c.propose(_op(a), adds=data.get("add", []),
                               amends=data.get("amend", []), actor=MAINT))
    if a.action == "apply":
        raw = Path(a.file).read_text() if a.file else sys.stdin.read()
        data = json.loads(raw)
        return _emit(c.propose(_op(a), adds=data.get("add", []),
                               amends=data.get("amend", []), actor=actor))
    if a.action == "status":
        st = c.state()
        report = obj_mod.report(st, obj_mod.load(f.objectives_path))
        needs, sig = c.needs_planning(st)
        print(json.dumps({"exhausted": planning.exhausted(st, report),
                          "needs_planning": needs, "signature": sig,
                          "last_sig": st.plan_sig, "objectives": report},
                         sort_keys=True))
        return 0
    if a.action == "trigger":
        needs, sig = c.needs_planning()
        if not sig:
            print(json.dumps({"triggered": False, "reason": "not exhausted"}))
            return 0
        return _emit(c.plan_trigger(_op(a), sig=sig, actor=actor))
    return 2


_ADMISSION = {"start": "running", "pause": "paused", "resume": "running",
              "drain": "draining", "stop": "stopped"}


def cmd_admission(f: Codic, a) -> int:
    """Top-level fleet verbs (SPEC 3): start/pause/resume/drain/stop."""
    a.action = a.admission
    return cmd_fleet(f, _map_admission(a))


def _plan_native(f: Codic, c: Controller, specs: list[Path]) -> dict:
    """Run the planning agent as a named, visible Herdr agent (OMP/opencode)
    with its model passed on the CLI, then read the JSON plan it writes."""
    from . import agent_worker
    from .harness import HerdrAgents
    cap = c.capacity
    model = agent_worker._planner_model(cap)
    kind = cap.agent_kind(model)
    if not cap.agent_model(model):
        raise SystemExit("planner has no agent_model")
    spec_text = "\n\n".join(Path(p).read_text() for p in specs if Path(p).exists())
    roles = sorted(cap.roles.keys())
    prompt = agent_worker._build_planner_prompt(spec_text, roles)
    prompt += ("\n\nWrite the fenced JSON block to a file named "
               "bootstrap-plan.json in the current directory, then print "
               "CODIC_PLAN_DONE on its own line.")
    base = f.root / "state" / "planner" / f"boot-{uuid.uuid4().hex[:8]}"
    base.mkdir(parents=True, exist_ok=True)
    for p in specs:
        shutil.copy2(p, base / Path(p).name)
    if not cap.coding_agent(kind).get("cli_model"):
        # #194: a config-file launcher takes no --model on the CLI; without
        # this project pin the TUI resolves the operator's global config -
        # a possibly metered model the fleet never provisioned. The plan
        # would be drafted by the wrong model with nothing surfacing it.
        agent_worker.write_agent_model(cap, base, model)
    h = HerdrAgents(session=str(cap.harness.get("herdr_session", "") or ""),
                    workspace=str(cap.harness.get("workspace", "") or "codic"),
                    start_timeout_secs=int(
                        cap.harness.get("start_timeout_secs", 60) or 60))
    name = "planner-boot"
    h.start(name, kind, str(base),
            args=agent_worker.native_agent_args(cap, model))
    data: dict = {}
    try:
        h.prompt(name, prompt)
        if cap.coding_agent(kind).get("submit_enter"):
            try:
                h.press_enter(name)
            except Exception:  # noqa: BLE001
                pass
        deadline = time.time() + int(os.environ.get("CODIC_PLAN_TIMEOUT", "900"))
        while time.time() < deadline:
            path = base / "bootstrap-plan.json"
            if path.exists():
                data = agent_worker.extract_json(path.read_text())
                if data.get("add") or data.get("amend"):
                    break
            a = h.get(name) or {}
            if a.get("agent_status") in ("exited", "stopped"):
                break
            time.sleep(2)
        if not data:
            try:
                data = agent_worker.extract_json(h.read(name, 400))
            except Exception:  # noqa: BLE001
                data = {}
    finally:
        h.stop(name)
    if not data:
        raise SystemExit(f"planner agent produced no JSON proposals (cwd={base})")
    shutil.rmtree(base, ignore_errors=True)
    return data


def cmd_boot(f: Codic, a) -> int:
    """Bootstrap from SPEC.md via a temporary planning agent, then launch the
    autonomous runner in the background (detached, with a pidfile and log)."""
    from .agent_worker import plan_from_spec
    f.ensure()
    f.write_defaults()
    c = Controller(f)
    specs = [Path(p) for p in (getattr(a, "from_", None) or [])] or [f.spec_path]
    if getattr(a, "plan", ""):
        specs.append(Path(a.plan))
    specs = [p for p in specs if p.exists()]
    if not specs:
        print("boot: no SPEC.md found (pass --from)", file=sys.stderr)
        return 2
    backend = getattr(a, "backend", "") or str(c.capacity.harness.get("backend", ""))
    if backend not in ("mock", "herdr", "none"):
        print("boot: no backend; pass --backend or set [harness].backend", file=sys.stderr)
        return 2
    if backend == "herdr" and not c.capacity.real_agent_ready():
        print("boot: herdr requires a configured real coding agent; refusing mock fallback",
              file=sys.stderr)
        return 2
    try:
        _agent_env(f)
        data = (_plan_native(f, c, specs) if backend == "herdr"
                else plan_from_spec(specs, f.repo))
    except SystemExit as e:
        print(f"boot: {e}", file=sys.stderr)
        return 2
    adds, amends = data.get("add") or [], data.get("amend") or []
    from . import objectives as obj_mod
    if data.get("objectives") and not obj_mod.load(f.objectives_path):
        try:
            f.objectives_path.write_text(obj_mod.render(
                obj_mod.from_plan(data.get("objectives") or [])))
        except obj_mod.ObjectiveError as e:
            print(f"boot: invalid planned objectives: {e}", file=sys.stderr)
            return 2
    try:
        out = c.propose(_op(a), adds=adds, amends=amends, actor=MAINT)
        print(json.dumps({"booted": out.result}, sort_keys=True))
    except Rejection as e:
        print(json.dumps({"booted": False, "reason": str(e)}, sort_keys=True))
    if getattr(a, "no_run", False):
        return 0
    binp = (os.environ.get("CODIC_BIN") or shutil.which("codic")
            or str(Path(sys.argv[0]).resolve()))
    f.runner_log_path.parent.mkdir(parents=True, exist_ok=True)
    log = open(f.runner_log_path, "ab")
    argv = [sys.executable, binp, "--codic", str(f.root), "run",
            "--backend", backend, "--cwd", str(f.repo)]
    proc = subprocess.Popen(argv, stdout=log, stderr=log,
                            start_new_session=True, cwd=str(f.repo))
    f.runner_pid_path.write_text(f"{proc.pid}\n")
    print(json.dumps({"runner_pid": proc.pid, "log": str(f.runner_log_path)}, sort_keys=True))
    return 0


def cmd_planner(f: Codic, a) -> int:
    """Adaptive/bootstrap planner entry point: the same temporary planning agent
    as `codic boot`, applied under standing authority, then the exhaustion
    trigger is recorded and the planner slot released."""
    from .agent_worker import plan_from_spec
    c = Controller(f)
    specs = [p for p in (f.spec_path, f.repo / "PLAN.md") if Path(p).exists()]
    if not specs:
        print("planner: no SPEC.md", file=sys.stderr)
        return 2
    try:
        _agent_env(f)
        data = plan_from_spec(specs, f.repo,
                              context=os.environ.get("CODIC_PLAN_CONTEXT", ""))
    except SystemExit as e:
        print(f"planner: {e}", file=sys.stderr)
        return 2
    adds, amends = data.get("add") or [], data.get("amend") or []
    actor = {"role": "planner", "id": "planner"}
    if adds or amends:
        try:
            out = c.propose(f"planner-{uuid.uuid4().hex[:8]}", adds=adds, amends=amends,
                            actor=actor)
            print(json.dumps({"proposed": out.result}, sort_keys=True))
        except Rejection as e:
            print(json.dumps({"proposed": False, "reason": str(e)}, sort_keys=True))
    sig = os.environ.get("CODIC_PLAN_SIG", "")
    if sig:
        try:
            c.plan_trigger(f"plan-ack-{sig[:12]}", sig=sig, actor=actor)
        except Rejection:
            pass
    try:
        c.worker_end(f"wend-planner-{uuid.uuid4().hex[:8]}", "planner", actor=actor)
    except Rejection:
        pass
    return 0


def _human_decisions(c: Controller) -> list[dict]:
    from . import blockers, objectives as obj_mod
    from .runner import (read_launch_failures, read_merge_infra,
                         read_orphans)
    return blockers.compute(
        c.state(), capacity=c.capacity, policy=c.policy,
        laws_list=laws.load(c.f.laws_dir),
        objectives_declared=obj_mod.load(c.f.objectives_path),
        worker_orphans=read_orphans(c.f),
        launch_failures=read_launch_failures(c.f),
        merge_infra=read_merge_infra(c.f),
        attempt_loop=attloop.read(c.f))


def cmd_decisions(f: Codic, a) -> int:
    """Journal new human decisions, resolve cleared ones, then list live ones."""
    from . import blockers
    c = Controller(f)
    blockers.sync(c, _human_decisions(c), actor=MAINT)
    print(json.dumps(_human_decisions(c), sort_keys=True))
    return 0


def cmd_decide(f: Codic, a) -> int:
    """Resolve one decision by stable id (legacy: list index). Safe mechanical
    resolutions act; other decisions are acknowledged and print the action."""
    from . import blockers
    c = Controller(f)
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


def cmd_agents(f: Codic, a) -> int:
    """List Codicil's native agents (role, ticket, model, status, pane) in its
    own workspace; --focus brings one into view."""
    from .harness import HerdrAgents
    from .intents import Intents
    c = Controller(f)
    hc = c.capacity.harness
    h = HerdrAgents(session=str(hc.get("herdr_session", "")),
                    workspace=str(hc.get("workspace", "codic")))
    if not h.available():
        print("agents: herdr not available", file=sys.stderr)
        return 2
    intents = Intents(f.intents_dir).by_session()
    degraded = {t.degraded.get("session"): t.degraded
                for t in c.state().tickets.values() if t.degraded}
    try:
        ws = h.workspace_id()
    except Exception:  # noqa: BLE001
        ws = None
    rows = []
    if not ws:
        # Never list the whole session: an unknown workspace means we cannot
        # tell our agents from anyone else's.
        print(json.dumps(rows, sort_keys=True))
        return 0
    for name, ag in h.list().items():
        if ag.get("workspace_id") != ws:
            continue
        it = intents.get(name, {})
        rows.append({"name": name, "role": it.get("kind"), "ticket": it.get("ticket"),
                     "model": (it.get("env") or {}).get("model"),
                     "model_degraded": degraded.get(name),
                     "status": ag.get("agent_status"), "pane": ag.get("pane_id"),
                     "cwd": ag.get("cwd")})
    print(json.dumps(rows, sort_keys=True))
    if getattr(a, "focus", ""):
        h.focus(a.focus)
    return 0


def cmd_watch(f: Codic, a) -> int:
    """Print an agent's live viewport (safe while it is working)."""
    from .harness import HerdrAgents
    c = Controller(f)
    hc = c.capacity.harness
    h = HerdrAgents(session=str(hc.get("herdr_session", "")),
                    workspace=str(hc.get("workspace", "codic")))
    ok, text = h.observe(a.name, lines=a.lines, source=a.source)
    print(text)
    return 0 if ok else 1


def cmd_runner(f: Codic, a) -> int:
    pidp = f.runner_pid_path
    if a.action == "status":
        pid = int(pidp.read_text().strip()) if pidp.exists() else None
        alive = False
        if pid:
            try:
                os.kill(pid, 0)
                alive = True
            except OSError:
                alive = False
        print(json.dumps({"running": alive, "pid": pid, "log": str(f.runner_log_path)}))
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
    return _emit(Controller(f).set_priority(_op(a), a.id, priority=a.level,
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


def _migrate_legacy(f: Codic, a, root: Path) -> int:
    from . import legacy as legacy_mod
    from .fs import sha256_bytes
    c = Controller(f)
    project = legacy_mod.read(root)
    data = legacy_mod.plan(project, c.state())
    if not getattr(a, "apply", False):
        print(json.dumps({"dry_run": True, "legacy": str(root),
                          "capacity_report": data["capacity_report"],
                          "tickets_report": data["tickets_report"],
                          "laws": [n for n, _ in data["laws"]],
                          "adds": data["adds"]}, sort_keys=True))
        return 0
    f.ensure()
    force = bool(getattr(a, "force", False))
    files = []
    for path, text in ((f.capacity_path, data["capacity"]),
                       (f.policy_path, data["policy"])):
        if path.exists() and not force:
            files.append({"file": str(path), "written": False, "reason": "exists"})
        else:
            path.write_text(text)
            files.append({"file": str(path), "written": True})
    for name, text in data["laws"]:
        path = f.laws_dir / name
        if path.exists() and not force:
            files.append({"file": str(path), "written": False, "reason": "exists"})
        else:
            path.write_text(text)
            files.append({"file": str(path), "written": True})
    if data["adds"] and not f.objectives_path.exists():
        f.objectives_path.write_text(data["objectives"])
        files.append({"file": str(f.objectives_path), "written": True})
    proposed = None
    if data["adds"]:
        op = _op(a) or ("migrate-legacy-" + sha256_bytes(
            json.dumps(sorted(x["id"] for x in data["adds"])).encode()).hexdigest()[:16])
        proposed = c.propose(op, adds=data["adds"], amends=[], actor=MAINT).result
    print(json.dumps({"applied": True, "legacy": str(root), "files": files,
                      "proposed": proposed,
                      "tickets_report": data["tickets_report"],
                      "capacity_report": data["capacity_report"]},
                     sort_keys=True))
    return 0


def cmd_migrate(f: Codic, a) -> int:
    from . import legacy as legacy_mod, migration
    from .fs import sha256_bytes
    c = Controller(f)
    source = getattr(a, "legacy", "") or getattr(a, "from_path", "")
    legacy_root = legacy_mod.find(Path(source)) if source else None
    if legacy_root is not None:
        return _migrate_legacy(f, a, legacy_root)
    if not getattr(a, "from_path", ""):
        print("migrate: pass --from <export> or --legacy <v1 .codic>",
              file=sys.stderr)
        return 2
    export = migration.load_export(Path(a.from_path))
    adds, report = migration.plan(c.state(), export)
    if not a.apply:
        print(json.dumps({"dry_run": True, "report": report, "adds": adds}, sort_keys=True))
        return 0
    if not adds:
        print(json.dumps({"applied": False, "reason": "nothing importable", "report": report}))
        return 0
    op = _op(a) or ("migrate-" + sha256_bytes(
        json.dumps(sorted(x["id"] for x in adds)).encode()).hexdigest()[:16])
    out = c.propose(op, adds=adds, amends=[], actor=MAINT)
    return _emit(out)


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
        return _emit(Controller(f).apply_law(_op(a), law_rev=rev, digest=digest,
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


def cmd_doctor(f: Codic, a) -> int:
    from . import blockers, objectives as obj_mod
    try:
        c = Controller(f, lease_ttl_secs=a.lease_ttl)
        report = c.reconcile(now=a.now)
    except JournalError as e:
        print(f"journal unrecoverable: {e}", file=sys.stderr)
        return 1
    st = c.state()
    declared = obj_mod.load(f.objectives_path)
    report["blockers"] = blockers.compute(
        st, capacity=c.capacity, policy=c.policy, laws_list=laws.load(f.laws_dir),
        objectives_declared=declared)
    report["operational"] = blockers.operational(
        st, capacity=c.capacity, policy=c.policy, laws_list=laws.load(f.laws_dir),
        objectives_declared=declared)
    report["objectives"] = obj_mod.report(st, obj_mod.load(f.objectives_path))
    report["needs_planning"], _ = c.needs_planning(st)
    report["resources_quarantined"] = sorted(
        n for n, e in st.resource_ledger.items() if e.get("phase") == "quarantined")
    if c.capacity.qualification_enforced:
        # #179: proposed work waiting on qualification is an operational
        # state an operator must be able to see without reading tickets.
        from . import planning
        report["unqualified"] = [
            {"ticket": t.id, "reason": planning.qualification_block(t)}
            for t in eligibility.claimable(st)
            if planning.qualification_block(t)
            and not planning.skips_qualification(t)]   # #240
        # #181: tickets admitted WITHOUT qualification because the stage
        # died - visible, never silent.
        report["qual_bypassed"] = sorted(
            t.id for t in st.tickets.values()
            if (t.qual_bypass or {}).get("digest") == contracts.digest(t.contract))
    # #195: a worker.start with no worker.end whose session is gone is a
    # leaked role slot. The runner's reconcile self-heals these while it
    # runs; a stopped runner leaks silently and a restart cannot help -
    # usage is recomputed from the durable ledger. Surface exactly what
    # the sweep would release. Omitted when no backend is reachable.
    backend_name = str(c.capacity.harness.get("backend", ""))
    if backend_name in ("herdr", "mock"):
        try:
            from . import backend as backend_mod
            be = backend_mod.get_backend(backend_name, f)
            if be.available():
                from .intents import Intents
                from .reconciler import sweepable
                live = set(be.list_sessions())
                report["leaked_workers"] = [
                    {"session": s, "role": r.get("role", ""),
                     "kind": r.get("kind", ""), "ticket": r.get("ticket", "")}
                    for s, r in sorted(st.reservations.items())
                    if sweepable(st, s, r, live)]
                # #198: the mirror invariant - every live controller-owned
                # session must hold a ledger slot. A session with a launch
                # intent, alive in the backend, and no reservation runs
                # uncounted against role, model, provider and global limits
                # (the replayed-worker_start shape). A pane that outlived
                # its retired intent shows here too - briefly during
                # teardown, permanently when teardown failed.
                owned = set(Intents(f.intents_dir).by_session())
                report["uncounted_sessions"] = sorted(
                    s for s in live if s in owned and s not in st.reservations)
        except Exception:  # noqa: BLE001 - best effort; never fail doctor
            pass
    print(json.dumps(report, sort_keys=True))
    return 1 if report["projection_drift"] else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="codic", description="Codicil V2 control plane")
    p.add_argument("--codic", default=".codic", help="path to the .codic root")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    def mut(sp):
        sp.add_argument("--op-id", dest="op_id", default="",
                        help="stable intent id; reuse to retry, omit for a new execution")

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
    ta.add_argument("--objective", default=""); ta.set_defaults(fn=cmd_ticket_add)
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
    tam.add_argument("--replace-files", dest="replace_files", action="store_true",
                     help="replace the declared file list instead of adding to it "
                          "(default: --file unions with the existing scope, #175)")
    tam.add_argument("--priority", default=None,
                     help="priority class name or integer")
    tam.add_argument("--profile", default=None,
                     help="execution profile name")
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

    ev = sub.add_parser("evidence")
    evs = ev.add_subparsers(dest="action", required=True)
    ea = evs.add_parser("attach")
    ea.add_argument("id", nargs="?", default="",
                    help="ticket id (default: the session's CODIC_TICKET)")
    ea.add_argument("--cmd", required=True,
                    help="exact command line to run in the current directory")
    ea.add_argument("--epoch", type=int, default=None,
                    help="lease epoch (default: the session's CODIC_EPOCH)")
    ea.add_argument("--timeout", type=int, default=1800,
                    help="command timeout seconds (default 1800)")
    ea.set_defaults(fn=cmd_evidence)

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

    rs = sub.add_parser("resolve")
    rs.add_argument("action", choices=["show", "claim", "submit", "escalate"])
    rs.add_argument("id")
    rs.add_argument("--integrator", default="")
    rs.add_argument("--commit", default="")
    rs.add_argument("--evidence", default="")
    rs.add_argument("--evidence-file", default="")
    rs.add_argument("--reason", default="")
    rs.add_argument("--model", default="",
                    help="model that authored the resolution (#243)")
    mut(rs); rs.set_defaults(fn=cmd_resolve)

    ln = sub.add_parser("launch")
    ln.add_argument("action", choices=["clear"])
    ln.add_argument("id"); ln.set_defaults(fn=cmd_launch)
    atm = sub.add_parser("attempts")
    atm.add_argument("action", choices=["clear"])
    atm.add_argument("id"); atm.set_defaults(fn=cmd_attempts)

    hb = sub.add_parser("heartbeat"); mut(hb)
    hb.add_argument("id"); hb.add_argument("--worker", required=True)
    hb.add_argument("--epoch", type=int, required=True); hb.add_argument("--role", default="implementer")
    hb.add_argument("--lease-ttl", type=int, default=3600); hb.set_defaults(fn=cmd_heartbeat)

    ck = sub.add_parser("checkpoint"); mut(ck)
    ck.add_argument("id"); ck.add_argument("--worker", required=True)
    ck.add_argument("--epoch", type=int, required=True); ck.add_argument("--note", required=True)
    ck.add_argument("--role", default="implementer"); ck.set_defaults(fn=cmd_checkpoint)

    qz = sub.add_parser("quarantine"); mut(qz)
    qz.add_argument("id"); qz.add_argument("--reason", required=True)
    qz.set_defaults(fn=cmd_quarantine)

    rc = sub.add_parser("reconcile")
    rc.add_argument("--backend", default="mock", choices=["mock", "herdr", "none"])
    rc.add_argument("--now", default=""); rc.add_argument("--lease-ttl", type=int, default=3600)
    rc.set_defaults(fn=cmd_reconcile)

    rn = sub.add_parser("run")
    rn.add_argument("--backend", default="", choices=["mock", "herdr", "none"])
    rn.add_argument("--control", default=""); rn.add_argument("--cwd", default="")
    rn.add_argument("--max-workers", type=int, default=3)
    rn.add_argument("--interval", type=float, default=1.0)
    rn.add_argument("--max-ticks", type=int, default=0)
    rn.add_argument("--lease-ttl", type=int, default=3600); rn.set_defaults(fn=cmd_run)

    wk = sub.add_parser("worker"); wk.set_defaults(fn=cmd_worker)
    rv = sub.add_parser("reviewer"); rv.set_defaults(fn=cmd_reviewer)
    ap = sub.add_parser("approver"); ap.set_defaults(fn=cmd_approver)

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
    st = sub.add_parser("status"); st.set_defaults(fn=cmd_status)
    rs = sub.add_parser("resources"); rs.set_defaults(fn=cmd_resources)
    # #248: authenticated handoff verification + read-only admission query
    hd = sub.add_parser("handoff")
    hds = hd.add_subparsers(dest="action", required=True)
    hv = hds.add_parser("verify")
    hv.add_argument("payload", help="base64 CODIC_HANDOFF blob")
    hv.add_argument("--sig", required=True, help="CODIC_HANDOFF_SIG value")
    hv.set_defaults(fn=cmd_handoff_verify)
    qy = sub.add_parser("query")
    qys = qy.add_subparsers(dest="kind", required=True)
    qa = qys.add_parser("admission")
    qa.add_argument("resource")
    qa.add_argument("--admit", action="store_true",
                    help="exit code is the decision: 0 admit, 1 deny, "
                         "2 admission-unknown (fails closed)")
    qa.set_defaults(fn=cmd_query)
    sv = sub.add_parser("serve")
    sv.add_argument("--socket", required=True,
                    help="unix socket path for the read-only query surface")
    sv.add_argument("--group-readable", action="store_true",
                    help="mode 0660 so a workers group may connect "
                         "(default 0600, controller uid only)")
    sv.set_defaults(fn=cmd_serve)
    bd = sub.add_parser("budget")
    bd.add_argument("action", choices=["list", "spend"])
    bd.add_argument("key", nargs="?", default="")
    bd.add_argument("--usd", type=float, default=0.0)
    bd.add_argument("--tokens", type=int, default=0)
    bd.add_argument("--note", default="")
    mut(bd); bd.set_defaults(fn=cmd_budget)
    rc = sub.add_parser("resource"); rc.add_argument("action", choices=["drain", "resume"])
    rc.add_argument("name"); mut(rc); rc.set_defaults(fn=cmd_resource)
    po = sub.add_parser("policy")
    po.add_argument("action", nargs="?", default="show", choices=["show", "validate", "apply"])
    po.set_defaults(fn=cmd_policy)
    ob = sub.add_parser("objectives"); ob.set_defaults(fn=cmd_objectives)
    bl = sub.add_parser("blockers"); bl.set_defaults(fn=cmd_blockers)
    pl = sub.add_parser("plan")
    pl.add_argument("action", nargs="?", default="",
                    choices=["apply", "status", "trigger"])
    pl.add_argument("--file", default=""); pl.add_argument("--role", default="planner")
    pl.add_argument("--from", dest="from_", action="append")
    pl.add_argument("--apply", action="store_true")
    pl.add_argument("--actor-id", default=""); mut(pl); pl.set_defaults(fn=cmd_plan)
    mg2 = sub.add_parser("migrate"); mg2.add_argument("--from", dest="from_path", default="")
    mg2.add_argument("--legacy", default="",
                     help="path to a V1 .codic (or its repository) to import")
    mg2.add_argument("--force", action="store_true",
                     help="overwrite existing capacity/policy/laws")
    mg2.add_argument("--apply", action="store_true"); mut(mg2); mg2.set_defaults(fn=cmd_migrate)
    ev = sub.add_parser("events"); ev.add_argument("--limit", type=int, default=0)
    ev.set_defaults(fn=cmd_events)

    lw = sub.add_parser("law")
    lw.add_argument("action", choices=["list", "apply", "history", "validate", "explain"])
    lw.add_argument("target", nargs="?", default="")
    mut(lw); lw.set_defaults(fn=cmd_law)

    bt = sub.add_parser("boot"); mut(bt)
    bt.add_argument("--from", dest="from_", action="append")
    bt.add_argument("--plan", default="")
    bt.add_argument("--backend", default="", choices=["mock", "herdr", "none"])
    bt.add_argument("--no-run", dest="no_run", action="store_true")
    bt.set_defaults(fn=cmd_boot)

    pn = sub.add_parser("planner"); pn.set_defaults(fn=cmd_planner)
    dcs = sub.add_parser("decisions"); dcs.set_defaults(fn=cmd_decisions)
    dcd = sub.add_parser("decide"); mut(dcd); dcd.add_argument("target")
    dcd.set_defaults(fn=cmd_decide)
    rnr = sub.add_parser("runner"); rnr.add_argument("action", choices=["status", "stop"])
    rnr.set_defaults(fn=cmd_runner)
    ag = sub.add_parser("agents"); ag.add_argument("--focus", default="")
    ag.set_defaults(fn=cmd_agents)
    wt = sub.add_parser("watch"); wt.add_argument("name")
    wt.add_argument("--lines", type=int, default=60); wt.add_argument("--source", default="visible")
    wt.set_defaults(fn=cmd_watch)
    for name in ("start", "pause", "drain", "stop"):
        sp = sub.add_parser(name); mut(sp)
        sp.set_defaults(fn=cmd_admission, admission=name)

    dc = sub.add_parser("doctor"); dc.add_argument("--now", default="")
    dc.add_argument("--lease-ttl", type=int, default=3600); dc.set_defaults(fn=cmd_doctor)
    return p


ADMISSION_MAP = {"start": "running", "pause": "paused", "resume": "running",
                 "drain": "draining", "stop": "stopped"}


def _map_admission(a):
    a.action = ADMISSION_MAP[a.action]
    return a


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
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
