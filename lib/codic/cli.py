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
import sys
import uuid
from pathlib import Path

from . import __version__, contracts, laws, model, projections, resources as res_mod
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
    print(f"initialized {f.root}")
    return 0


def cmd_ticket_add(f: Codic, a) -> int:
    c = Controller(f)
    return _emit(c.add_ticket(_op(a), a.id, title=a.title, role=a.role,
                              question=a.question, acceptance=a.accept,
                              files=a.file or [], deps=a.blocked_by or [],
                              priority=a.priority, actor=MAINT,
                              objective=a.objective or ""))


def cmd_ticket_amend(f: Codic, a) -> int:
    c = Controller(f)
    return _emit(c.amend_ticket(_op(a), a.id, question=a.question,
                                acceptance=a.accept, files=a.file,
                                deps=a.blocked_by, priority=a.priority, actor=MAINT))


def cmd_ticket_priority(f: Codic, a) -> int:
    return _emit(Controller(f).set_priority(_op(a), a.id, priority=a.priority, actor=MAINT))


def cmd_ticket_show(f: Codic, a) -> int:
    t = Controller(f).state().get(a.id)
    if t is None:
        print(f"no ticket {a.id}", file=sys.stderr)
        return 1
    print(json.dumps(t.projection(), sort_keys=True, indent=1))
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


def cmd_submit(f: Codic, a) -> int:
    c = Controller(f)
    return _emit(c.submit(_op(a), a.id, worker=a.worker, lease_epoch=a.epoch,
                          commit=a.commit, evidence=a.evidence,
                          actor={"role": a.role, "id": a.worker}))


def cmd_attempt_fail(f: Codic, a) -> int:
    c = Controller(f)
    return _emit(c.attempt_fail(_op(a), a.id, worker=a.worker, lease_epoch=a.epoch,
                                reason=a.reason, actor={"role": a.role, "id": a.worker}))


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
    from .runner import Runner
    c = Controller(f, lease_ttl_secs=a.lease_ttl)
    r = Runner(c, backend_mod.get_backend(a.backend, f), control=a.control,
               cwd=a.cwd, max_workers=a.max_workers)
    r.run(interval=a.interval, max_ticks=a.max_ticks)
    return 0


def cmd_worker(f: Codic, a) -> int:
    from .mock_worker import run_worker
    return run_worker()


def cmd_reviewer(f: Codic, a) -> int:
    from .mock_worker import run_reviewer
    return run_reviewer()


def cmd_approver(f: Codic, a) -> int:
    from .mock_worker import run_approver
    return run_approver()


def cmd_verdict(f: Codic, a) -> int:
    c = Controller(f)
    return _emit(c.verdict(_op(a), a.id, reviewer=a.reviewer, decision=a.decision,
                           findings=a.finding or [], review_of=a.commit,
                           model_id=a.model or None,
                           actor={"role": "reviewer", "id": a.reviewer}))


def cmd_approve(f: Codic, a) -> int:
    c = Controller(f)
    return _emit(c.approve(_op(a), a.id, approver=a.approver, decision=a.decision,
                           findings=a.finding or [], review_of=a.commit,
                           model_id=a.model or None,
                           actor={"role": "approver", "id": a.approver}))


def cmd_merge(f: Codic, a) -> int:
    """Record an integration the operator has performed out-of-band: move the
    approved ticket through merging and, once done, to done. The autonomous
    runner performs the git-verified path itself; this is the manual entry."""
    c = Controller(f)
    base = _op(a)
    c.merge_start(base + ":start", a.id, actor=MAINT)
    mc = a.merge_commit or f"merge-{a.id}"
    return _emit(c.merge_complete(base + ":done", a.id, merge_commit=mc, actor=MAINT))


def cmd_requeue(f: Codic, a) -> int:
    return _emit(Controller(f).requeue(_op(a), a.id, reason=a.reason, actor=MAINT))


def cmd_hold(f: Codic, a) -> int:
    return _emit(Controller(f).hold(_op(a), a.id, reason=a.reason, actor=MAINT))


def cmd_resume(f: Codic, a) -> int:
    return _emit(Controller(f).resume(_op(a), a.id, actor=MAINT))


def cmd_cancel(f: Codic, a) -> int:
    return _emit(Controller(f).cancel(_op(a), a.id, reason=a.reason, actor=MAINT))


def cmd_fleet(f: Codic, a) -> int:
    return _emit(Controller(f).fleet_control(_op(a), admission=a.action, actor=MAINT))


def _ready_ids(c: Controller) -> list[str]:
    from . import eligibility
    return [t.id for t in eligibility.claimable(c.state())]


def cmd_board(f: Codic, a) -> int:
    state = Controller(f).state()
    projections.render(f, state)
    print(f.board_path.read_text())
    return 0


def cmd_status(f: Codic, a) -> int:
    state = Controller(f).state()
    counts: dict[str, int] = {}
    for t in state.tickets.values():
        key = "ready" if model.is_ready(state, t) else (
            "blocked" if model.is_blocked(state, t) else t.status)
        counts[key] = counts.get(key, 0) + 1
    print(json.dumps({"admission": state.admission, "law_rev": state.law_rev,
                      "seq": state.seq, "counts": counts}, sort_keys=True))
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
            "sup": e.get("sup"),
            "deadline": e.get("deadline", ""),
            "reason": e.get("reason", ""),
        }
    print(json.dumps(out, sort_keys=True))
    return 0


def cmd_resource(f: Codic, a) -> int:
    c = Controller(f)
    if a.action == "drain":
        return _emit(c.resource_drain(_op(a), a.name, actor=MAINT))
    if a.action == "resume":
        return _emit(c.resource_resume(_op(a), a.name, actor=MAINT))
    return 2


def cmd_policy(f: Codic, a) -> int:
    from . import policy as policy_mod
    p = policy_mod.Policy.load(f.policy_path)
    print(json.dumps({"authority": {"spend_classes": p.spend_classes,
                                    "auto_amend": p.auto_amend,
                                    "scope_files": p.scope_files},
                      "budget": {"metered": p.metered, "cap_claims": p.cap_claims}},
                     sort_keys=True))
    return 0


def cmd_objectives(f: Codic, a) -> int:
    from . import objectives as obj_mod
    c = Controller(f)
    declared = obj_mod.load(f.objectives_path)
    print(json.dumps(obj_mod.report(c.state(), declared), sort_keys=True))
    return 0


def cmd_blockers(f: Codic, a) -> int:
    from . import blockers, objectives as obj_mod
    c = Controller(f)
    state = c.state()
    out = blockers.compute(state, capacity=c.capacity, policy=c.policy,
                           laws_list=laws.load(f.laws_dir),
                           objectives_declared=obj_mod.load(f.objectives_path))
    print(json.dumps(out, sort_keys=True))
    return 1 if out else 0


def cmd_plan(f: Codic, a) -> int:
    from . import objectives as obj_mod, planning
    c = Controller(f)
    actor = {"role": a.role, "id": a.actor_id or "planner"}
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


def cmd_law_history(f: Codic, a) -> int:
    for ev in Journal(f.events_dir).read():
        if ev.type == "law.apply":
            print(json.dumps({"seq": ev.seq, "at": ev.at, "law_rev": ev.payload["law_rev"],
                              "digest": ev.payload["digest"],
                              "laws": ev.payload.get("laws", [])}, sort_keys=True))
    return 0


def cmd_migrate(f: Codic, a) -> int:
    from . import migration
    from .fs import sha256_bytes
    c = Controller(f)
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
    report["blockers"] = blockers.compute(
        st, capacity=c.capacity, policy=c.policy, laws_list=laws.load(f.laws_dir),
        objectives_declared=obj_mod.load(f.objectives_path))
    report["objectives"] = obj_mod.report(st, obj_mod.load(f.objectives_path))
    report["needs_planning"], _ = c.needs_planning(st)
    report["resources_quarantined"] = sorted(
        n for n, e in st.resource_ledger.items() if e.get("phase") == "quarantined")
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
    ta.add_argument("--blocked-by", action="append"); ta.add_argument("--priority", type=int, default=0)
    ta.add_argument("--objective", default=""); ta.set_defaults(fn=cmd_ticket_add)
    tam = t.add_parser("amend"); mut(tam)
    tam.add_argument("id"); tam.add_argument("--question"); tam.add_argument("--accept")
    tam.add_argument("--file", action="append"); tam.add_argument("--blocked-by", action="append")
    tam.add_argument("--priority", type=int); tam.set_defaults(fn=cmd_ticket_amend)
    tp = t.add_parser("priority"); mut(tp)
    tp.add_argument("id"); tp.add_argument("priority", type=int)
    tp.set_defaults(fn=cmd_ticket_priority)
    ts = t.add_parser("show"); ts.add_argument("id"); ts.set_defaults(fn=cmd_ticket_show)
    tm = t.add_parser("move"); tm.add_argument("id"); tm.add_argument("state")
    tm.set_defaults(fn=cmd_ticket_move)

    for name, fn in (("requeue", cmd_requeue), ("hold", cmd_hold),
                     ("resume", cmd_resume), ("cancel", cmd_cancel)):
        sp = sub.add_parser(name); mut(sp); sp.add_argument("id")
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
    sb.add_argument("--evidence", required=True); sb.add_argument("--role", default="implementer")
    sb.set_defaults(fn=cmd_submit)

    af = sub.add_parser("attempt-fail"); mut(af)
    af.add_argument("id"); af.add_argument("--worker", required=True)
    af.add_argument("--epoch", type=int, required=True); af.add_argument("--reason", required=True)
    af.add_argument("--role", default="implementer"); af.set_defaults(fn=cmd_attempt_fail)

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
    rn.add_argument("--backend", default="mock", choices=["mock", "herdr", "none"])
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
    vd.set_defaults(fn=cmd_verdict)

    apv = sub.add_parser("approve"); mut(apv)
    apv.add_argument("id"); apv.add_argument("decision", choices=["accept", "reject"])
    apv.add_argument("--approver", required=True); apv.add_argument("--commit", required=True)
    apv.add_argument("--finding", action="append"); apv.add_argument("--model", default="")
    apv.set_defaults(fn=cmd_approve)

    mg = sub.add_parser("merge"); mut(mg)
    mg.add_argument("id"); mg.add_argument("--merge-commit", default="")
    mg.set_defaults(fn=cmd_merge)

    fl = sub.add_parser("fleet"); mut(fl)
    fl.add_argument("action", choices=["start", "pause", "resume", "drain", "stop"])
    fl.set_defaults(fn=lambda f, a: cmd_fleet(f, _map_admission(a)))

    b = sub.add_parser("board"); b.set_defaults(fn=cmd_board)
    st = sub.add_parser("status"); st.set_defaults(fn=cmd_status)
    rs = sub.add_parser("resources"); rs.set_defaults(fn=cmd_resources)
    rc = sub.add_parser("resource"); rc.add_argument("action", choices=["drain", "resume"])
    rc.add_argument("name"); mut(rc); rc.set_defaults(fn=cmd_resource)
    po = sub.add_parser("policy"); po.set_defaults(fn=cmd_policy)
    ob = sub.add_parser("objectives"); ob.set_defaults(fn=cmd_objectives)
    bl = sub.add_parser("blockers"); bl.set_defaults(fn=cmd_blockers)
    pl = sub.add_parser("plan"); pl.add_argument("action", choices=["apply", "status", "trigger"])
    pl.add_argument("--file", default=""); pl.add_argument("--role", default="planner")
    pl.add_argument("--actor-id", default=""); mut(pl); pl.set_defaults(fn=cmd_plan)
    mg2 = sub.add_parser("migrate"); mg2.add_argument("--from", dest="from_path", required=True)
    mg2.add_argument("--apply", action="store_true"); mut(mg2); mg2.set_defaults(fn=cmd_migrate)
    ev = sub.add_parser("events"); ev.add_argument("--limit", type=int, default=0)
    ev.set_defaults(fn=cmd_events)

    lw = sub.add_parser("law"); lw.add_argument("action", choices=["list", "apply", "history"])
    mut(lw); lw.set_defaults(fn=cmd_law)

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
