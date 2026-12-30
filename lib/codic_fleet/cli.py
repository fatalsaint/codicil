"""codic_fleet.cli - Fleet-side verbs for the `codic` command surface.

These verbs execute or observe execution: the runner, agent launch, session
watching, reconciliation, device/resource windows, the query socket, planning
dispatch, and migration tooling. The composition shim (`codicil_cli`)
registers them onto the Core CLI, so the operator-facing `codic` surface is
identical to the pre-split one
(docs/design/core-fleet-interface.md 3b).
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

from codic import (contracts, eligibility, laws, model, projections,
                   resources as res_mod)
from codic.cli import (MAINT, SERVE_COMMANDS, _agent_env, _codic, _controller, _emit,
                       _exec_mode,
                       _findings, _op, _payload_text, _ready_ids)
from codic import __version__
from codic.controller import Controller, Outcome, Rejection
from . import handoff
from codic.journal import Journal, JournalError
from codic.paths import Codic
from . import fleet_capacity as fc


def register(sub, mut):
    """Register Fleet verbs onto the Core CLI subparser."""
    # Fleet policy rides every CLI-built Controller: monetary admission and
    # execution admission are installed as composition hooks (codic.cli
    # ._controller applies them). Core never imports Fleet; this is the
    # Fleet side of the composition seam.
    from codic.cli import CONTROLLER_HOOKS
    from . import exec_admission as _ea, spend as _spend
    for hook in (_spend.install, _ea.install):
        if hook not in CONTROLLER_HOOKS:
            CONTROLLER_HOOKS.append(hook)
    # --- registrations (moved from codic.cli.build_parser) ---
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
    atm.add_argument("id"); mut(atm); atm.set_defaults(fn=cmd_attempts)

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

    st = sub.add_parser("status"); st.set_defaults(fn=cmd_status)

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

    rc = sub.add_parser("resource"); rc.add_argument("action", choices=["drain", "resume"])
    rc.add_argument("name"); mut(rc); rc.set_defaults(fn=cmd_resource)

    ab = sub.add_parser("abort")
    ab.add_argument("session")
    ab.set_defaults(fn=cmd_abort)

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

    bt = sub.add_parser("boot"); mut(bt)
    bt.add_argument("--from", dest="from_", action="append")
    bt.add_argument("--plan", default="")
    bt.add_argument("--backend", default="", choices=["mock", "herdr", "none"])
    bt.add_argument("--no-run", dest="no_run", action="store_true")
    bt.set_defaults(fn=cmd_boot)

    pn = sub.add_parser("planner"); pn.set_defaults(fn=cmd_planner)
    dcs = sub.add_parser("decisions"); dcs.set_defaults(fn=cmd_decisions)

    ag = sub.add_parser("agents"); ag.add_argument("--focus", default="")
    ag.set_defaults(fn=cmd_agents)
    wt = sub.add_parser("watch"); wt.add_argument("name")
    wt.add_argument("--lines", type=int, default=60); wt.add_argument("--source", default="visible")
    wt.set_defaults(fn=cmd_watch)

    dc = sub.add_parser("doctor"); dc.add_argument("--now", default="")
    dc.add_argument("--lease-ttl", type=int, default=3600); dc.set_defaults(fn=cmd_doctor)


def build_parser():
    """Standalone `codic-fleet` parser: the execution plane's own surface.

    It builds its OWN argparse root and registers only Fleet verbs; it
    composes nothing from the Core parser (core-fleet-interface.md: the
    `codic-fleet` console script carries only execution verbs). Core
    helpers it reuses (_codic, _emit, _op) are plain functions, not the
    Core parser, so the one-directional dependency holds: Fleet imports
    Core, never the reverse."""
    import argparse
    p = argparse.ArgumentParser(
        prog="codic-fleet", description="Codicil execution plane (Fleet)")
    p.add_argument("--codic", default=".codic", help="path to the .codic root")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)

    def mut(sp):
        sp.add_argument("--op-id", dest="op_id", default="",
                        help="stable intent id; reuse to retry, omit for a "
                             "new execution")
        sp.add_argument("--token", default="",
                        help="launch-issued actor identity token")

    register(sub, mut)
    return p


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

def cmd_reconcile(f: Codic, a) -> int:
    from . import backend as backend_mod
    from .reconciler import reconcile
    c = _controller(f, lease_ttl_secs=a.lease_ttl)
    report = reconcile(c, backend_mod.get_backend(a.backend, f), now=a.now or None)
    print(json.dumps(report, sort_keys=True))
    return 0

def cmd_run(f: Codic, a) -> int:
    from . import backend as backend_mod
    from .merge import GitMergeBackend, MockMergeBackend
    from .runner import Runner
    c = _controller(f, lease_ttl_secs=a.lease_ttl)
    backend_name = a.backend or str(c.capacity.harness.get("backend", ""))
    if backend_name not in ("mock", "herdr", "none"):
        print("run: no backend configured; pass --backend or set [harness].backend",
              file=sys.stderr)
        return 2
    if backend_name == "herdr":
        if not fc.real_agent_ready(c.capacity, ):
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
                              hc.get("start_timeout_secs", 60) or 60),
                          spool_dir=str(Path(f.state) / "prompt-spool"),
                          settle_secs=float(
                              hc.get("model_settle_secs", 3.0) or 0))
        merge = GitMergeBackend(f.repo)
    else:
        be = backend_mod.get_backend(backend_name, f)
        merge = MockMergeBackend(f.sessions_dir / "refs")
    r = Runner(c, be, control=a.control, cwd=a.cwd or str(f.repo),
               max_workers=a.max_workers, merge_backend=merge)
    r.run(interval=a.interval, max_ticks=a.max_ticks)
    return 0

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

def cmd_resolve(f: Codic, a) -> int:
    """Integration recovery surface (issue #142): show state, claim the
    resolver role, submit a resolution for focused re-review, or escalate a
    non-mechanical conflict back to implementation."""
    from . import worktree
    c = _controller(f)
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
    from codic import fs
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
    re-arms architect scoping paused by repeated launch failures (#169)
    and stage guards held by deterministic launch halts (#271)."""
    from .runner import clear_scope_retries, clear_stage_guards
    c = _controller(f)
    out = c.attempts_clear(_op(a), a.id, actor=MAINT)
    scoped = clear_scope_retries(f, a.id)
    guarded = clear_stage_guards(f, a.id)   # #271: re-arm halted stages
    print(json.dumps({"cleared": (not out.deduped) or scoped or guarded,
                      "ok": True, "ticket": a.id}, sort_keys=True))
    return 0

def cmd_status(f: Codic, a) -> int:
    c = _controller(f)
    state = c.state()
    counts: dict[str, int] = {}
    work_states: dict[str, int] = {}
    for t in state.tickets.values():
        key = "ready" if model.is_ready(state, t) else (
            "blocked" if model.is_blocked(state, t) else t.status)
        counts[key] = counts.get(key, 0) + 1
        ws = model.work_state(state, t)
        work_states[ws] = work_states.get(ws, 0) + 1
    memo = eligibility.effective_priorities(state)
    ordered = eligibility.priority_order(state, state.tickets.values(), memo)
    from .runner import read_launch_failures, read_orphans
    orph = read_orphans(f)
    lfail = read_launch_failures(f)
    alnotes = {t.id: (t.fail_chain or {}) for t in state.tickets.values()}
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
        "seq": state.seq, "counts": counts, "work_states": work_states,
        "priorities": {"default": c.capacity.priority_default,
                       "classes": c.capacity.priority_classes,
                       "tickets": tickets},
        "profiles": {"default": c.capacity.profile_default,
                     "configured": {n: {s: v for s, v in p.items() if v}
                                    for n, p in c.capacity.profiles.items()},
                     "max_escalations": c.capacity.max_escalations},
    }, sort_keys=True))
    return 0

def admission_view(f: Codic, res: str):
    """Shared fail-closed admission answer for the CLI AND the socket:
    (view, None) when the journal is readable and the resource is known,
    else (None, reason). Missing journal, unreadable state, or unknown
    resource is never an admit."""
    try:
        c = _controller(f)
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
    state = _controller(f).state()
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
        c = _controller(f)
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

def cmd_resource(f: Codic, a) -> int:
    from datetime import datetime, timedelta, timezone
    c = _controller(f)
    if a.action == "drain":
        return _emit(c.resource_drain(_op(a), a.name, actor=MAINT))
    if a.action == "resume":
        state = c.state()
        e = state.resource_ledger.get(a.name, {})
        phase = e.get("phase")
        verifying = phase == "draining" and bool(e.get("verify"))
        if phase == "quarantined" or verifying:
            # #279: resume on an unverified resource means verified
            # restoration, never a flag clear. A draining+verify resource
            # whose supervisor already failed (or died) gets a fresh
            # recovery round under a new supervisor session; one whose
            # verification is still running is reported as such instead
            # of silently succeeding over the fence.
            cap = c.capacity
            hooks = ((cap.resource_hooks(a.name).get("restore") or [])
                     + (cap.resource_hooks(a.name).get("health") or []))
            if not hooks:
                print(f"resource {a.name} is quarantined and has no restore/health "
                      f"hooks; cannot verify safe state", file=sys.stderr)
                return 2
            from .supervisor import Supervisor
            sup = Supervisor(f.state / "supervisors")
            deadline = (datetime.now(timezone.utc)
                        + timedelta(seconds=cap.resource_recovery_deadline(a.name))
                        ).strftime("%Y-%m-%dT%H:%M:%SZ")
            if verifying:
                old = str(e.get("sup") or "")
                if old and sup.live(old):
                    print(json.dumps(
                        {"resource": a.name,
                         "verification": "already running",
                         "session": old,
                         "detail": ("restore/health verification is in "
                                    "progress; the resource frees only on "
                                    "its verified result")}, sort_keys=True))
                    return 0
                session = f"sup-{a.name}-verify-{int(e.get('gen', 0)) + 1}"
                out = c.resource_recover(_op(a), a.name, session=session,
                                         deadline=deadline, actor=MAINT)
            else:
                session = f"sup-{a.name}-verify"
                out = c.resource_verify(_op(a), a.name, session=session,
                                        deadline=deadline, actor=MAINT)
            sup.launch(session, hooks,
                       timeout=cap.resource_recovery_deadline(a.name))
            print(json.dumps({"resource": a.name, "verification": "started",
                              "session": session,
                              "result": out.result}, sort_keys=True))
            return 0
        return _emit(c.resource_resume(_op(a), a.name, actor=MAINT))
    return 2

def cmd_abort(f: Codic, a) -> int:
    """#263: repair command for orphaned sessions. Closes the pane when one
    is recorded, then runs [harness] abort_command (the server-side session
    abort). Use when a worker outlived its lease and the pane is already
    gone: pane-targeted stop commands cannot reach a headless server session."""
    c = _controller(f)
    from . import backend as backend_mod
    out: dict = {"session": a.session}
    backend_name = str(c.capacity.harness.get("backend", ""))
    if backend_name in ("herdr", "mock"):
        try:
            backend_mod.get_backend(backend_name, f).terminate(a.session)
            out["pane"] = "closed"
        except Exception as e:  # noqa: BLE001 - best-effort
            out["pane"] = f"not closed: {e}"
    else:
        out["pane"] = "no pane backend"
    hook_cmd = str(c.capacity.harness.get("abort_command", "") or "")
    note = backend_mod.run_abort_hook(c.capacity, a.session, f.root)
    out["hook"] = note or ("ran" if hook_cmd else "not configured")
    print(json.dumps(out, sort_keys=True))
    return 1 if note else 0


def cmd_blockers(f: Codic, a) -> int:
    from codic import blockers, objectives as obj_mod
    from .runner import (read_launch_failures, read_merge_infra,
                         read_orphans)
    c = _controller(f)
    state = c.state()
    out = blockers.compute(state, capacity=c.capacity, policy=c.policy,
                           laws_list=laws.load(f.laws_dir),
                           objectives_declared=obj_mod.load(f.objectives_path),
                           worker_orphans=read_orphans(f),
                           launch_failures=read_launch_failures(f),
                           merge_infra=read_merge_infra(f),
)
    print(json.dumps(out, sort_keys=True))
    return 1 if out else 0

def cmd_plan(f: Codic, a) -> int:
    from codic import objectives as obj_mod, planning
    c = _controller(f)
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
        from codic import objectives as obj_mod
        if data.get("objectives") and not obj_mod.load(f.objectives_path):
            try:
                planned = obj_mod.from_plan(data.get("objectives") or [])
                # #282: validate references BEFORE writing or proposing:
                # a typo ticket id must fail closed here, not persist as
                # a permanent missing entry in objectives.toml.
                known = set(c.state().tickets) | {
                    str(x["id"]) for x in (data.get("add") or [])
                    if isinstance(x, dict) and x.get("id")}
                obj_mod.validate_ticket_refs(planned, known)
                f.objectives_path.write_text(obj_mod.render(planned))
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

def _plan_native(f: Codic, c: Controller, specs: list[Path]) -> dict:
    """Run the planning agent as a named, visible Herdr agent (OMP/opencode)
    with its model passed on the CLI, then read the JSON plan it writes."""
    from . import agent_worker
    from .harness import HerdrAgents
    cap = c.capacity
    model = agent_worker._planner_model(cap)
    kind = fc.agent_kind(cap, model)
    if not fc.agent_model(cap, model):
        raise SystemExit("planner has no agent_model")
    spec_text = "\n\n".join(Path(p).read_text() for p in specs if Path(p).exists())
    roles = sorted(cap.roles.keys())
    prompt = agent_worker._build_planner_prompt(spec_text, roles)
    from .runner import project_context_text
    prompt += project_context_text(c)
    prompt += ("\n\nWrite the fenced JSON block to a file named "
               "bootstrap-plan.json in the current directory, then print "
               "CODIC_PLAN_DONE on its own line.")
    base = f.root / "state" / "planner" / f"boot-{uuid.uuid4().hex[:8]}"
    base.mkdir(parents=True, exist_ok=True)
    for p in specs:
        shutil.copy2(p, base / Path(p).name)
    if not fc.coding_agent(cap, kind).get("cli_model"):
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
        if fc.coding_agent(cap, kind).get("submit_enter"):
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
    c = _controller(f)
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
    if backend == "herdr" and not fc.real_agent_ready(c.capacity, ):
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
    from codic import objectives as obj_mod
    if data.get("objectives") and not obj_mod.load(f.objectives_path):
        try:
            planned = obj_mod.from_plan(data.get("objectives") or [])
            # #282: same fail-closed reference validation as plan apply,
            # before objectives.toml is written or anything is proposed.
            known = set(c.state().tickets) | {
                str(x["id"]) for x in adds
                if isinstance(x, dict) and x.get("id")}
            obj_mod.validate_ticket_refs(planned, known)
            f.objectives_path.write_text(obj_mod.render(planned))
        except obj_mod.ObjectiveError as e:
            print(f"boot: invalid planned objectives: {e}", file=sys.stderr)
            return 2
    from codic import blockers as blockers_mod
    if blockers_mod.project_acceptance_gap(obj_mod.load(f.objectives_path)):
        print("boot: warning: milestones declared with no project objective "
              "declaring acceptance; the first completed ticket will open the "
              "blocking project_acceptance_missing decision - declare one in "
              "objectives.toml", file=sys.stderr)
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
    c = _controller(f)
    specs = [p for p in (f.spec_path, f.repo / "PLAN.md") if Path(p).exists()]
    if not specs:
        print("planner: no SPEC.md", file=sys.stderr)
        return 2
    try:
        _agent_env(f)
        ctx = os.environ.get("CODIC_PLAN_CONTEXT", "")
        if not ctx:
            from .runner import project_context_text
            ctx = project_context_text(c)
        data = plan_from_spec(specs, f.repo, context=ctx)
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
    from codic import blockers, objectives as obj_mod
    from .runner import (read_launch_failures, read_merge_infra,
                         read_orphans)
    return blockers.compute(
        c.state(), capacity=c.capacity, policy=c.policy,
        laws_list=laws.load(c.f.laws_dir),
        objectives_declared=obj_mod.load(c.f.objectives_path),
        worker_orphans=read_orphans(c.f),
        launch_failures=read_launch_failures(c.f),
        merge_infra=read_merge_infra(c.f),
)

def cmd_decisions(f: Codic, a) -> int:
    """Journal new human decisions, resolve cleared ones, then list live ones."""
    from codic import blockers
    c = _controller(f)
    blockers.sync(c, _human_decisions(c), actor=MAINT)
    print(json.dumps(_human_decisions(c), sort_keys=True))
    return 0

def cmd_agents(f: Codic, a) -> int:
    """List Codicil's native agents (role, ticket, model, status, pane) in its
    own workspace; --focus brings one into view."""
    from .harness import HerdrAgents
    from .intents import Intents
    c = _controller(f)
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
    c = _controller(f)
    hc = c.capacity.harness
    h = HerdrAgents(session=str(hc.get("herdr_session", "")),
                    workspace=str(hc.get("workspace", "codic")))
    ok, text = h.observe(a.name, lines=a.lines, source=a.source)
    print(text)
    return 0 if ok else 1

def _migrate_legacy(f: Codic, a, root: Path) -> int:
    from . import legacy as legacy_mod
    from codic.fs import sha256_bytes
    c = _controller(f)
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
    from codic.fs import sha256_bytes
    c = _controller(f)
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

def cmd_doctor(f: Codic, a) -> int:
    from codic import blockers, objectives as obj_mod
    try:
        c = _controller(f, lease_ttl_secs=a.lease_ttl)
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
    # Phase 5 (policy-authority.md 6.6): the policy identity in effect and
    # every revocation act must be visible to an operator here.
    report["policy"] = {
        "revision": st.policy_rev,
        "preconditions": c.policy.precond_mode,
        "declared_rules": len(c.policy.precond_rules),
        "grants": "policy-declared" if c.policy.grants else "builtin-baseline",
        "revocations": [{"scope": r["scope"], "by": r["by"], "at": r["at"],
                         "reason": r["reason"]} for r in st.revocations],
    }
    # Generic lifecycle view (V3 kernel states) beside the methodology view:
    # an operator sees work state at a glance regardless of the project's
    # declared methodology.
    lc: dict[str, int] = {}
    for t_ in st.tickets.values():
        k = model.work_state(st, t_)
        lc[k] = lc.get(k, 0) + 1
    report["lifecycle"] = {"mode": c.policy.precond_mode, "states": lc}
    report["resources_quarantined"] = sorted(
        n for n, e in st.resource_ledger.items() if e.get("phase") == "quarantined")
    if c.capacity.qualification_enforced:
        # #179: proposed work waiting on qualification is an operational
        # state an operator must be able to see without reading tickets.
        from codic import planning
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

