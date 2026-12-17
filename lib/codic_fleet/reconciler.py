"""codic.reconciler — restart-safe reconciliation of external resources.

This is the piece the design review called "the product, not a bullet". A
file write and an external action (launching a worker session) cannot be one
atomic step, so after a crash the controller cannot assume what happened. It
classifies every external session against two authorities — the intent
journal (what it decided to do) and the event journal (the current lease) —
and applies a fixed taxonomy:

  busy              live session whose ticket+epoch match the current lease.
                    Leave it running; it owns its ticket.
  pending           intent recorded, session not live, lease still fresh. The
                    worker died (or never started) but its lease is valid. Do
                    NOT relaunch blindly; wait for the lease deadline.
  expired           implementing ticket, no live worker, lease deadline
                    passed. Expire the lease and requeue (idempotent op-id).
  stale_quarantined live session whose lease was superseded (requeue, reject,
                    or expiry bumped the epoch). A stale worker is still
                    running: terminate it and quarantine the ticket. A live
                    session is NOT proof of a valid lease.
  orphan_quarantined live session with no recorded intent at all. Unknown
                    ownership: terminate and quarantine. Never adopted.
  settled           intent whose ticket has moved on (submitted, done,
                    cancelled). Nothing to do.

The rule that makes this safe: a live session never grants authority. Only a
matching current lease does. Anything uncertain is terminated and quarantined
for a maintainer, never silently reused or relaunched.
"""
from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path

from datetime import timedelta

from codic.controller import Controller, Rejection, _fmt, _parse
from codic.fs import atomic_write, now_utc
from .intents import Intents
from .backend import run_abort_hook


def _terminate(c, backend, name: str) -> None:
    """#263: closing a pane is not stopping a session. A server-hosted agent
    (opencode serve --service and friends) keeps its session running after
    the pane disappears - observed burning device windows for 70 minutes past
    lease revocation. Terminate the pane AND run the project's server-side
    abort hook so a fenced worker cannot keep mutating shared state. The
    hook runs even when the pane is already gone: what must be told to stop
    is the host-side workload, which outlives its pane (#274)."""
    try:
        backend.terminate(name)
    except Exception:  # noqa: BLE001 - a vanished pane must not skip the hook
        pass
    run_abort_hook(c.capacity, name, c.f.root)

ACTOR = {"role": "controller", "id": "reconcile"}

# reservation kinds the dead-session sweep may release (#173, #195, #206)
SWEEP_KINDS = ("review", "approve", "acceptance", "implement", "scope",
               "recover")


def sweepable(state, session: str, r: dict, live) -> bool:
    """Would the dead-session sweep release this reservation? Shared with
    `codic doctor` (#195) so an operator sees exactly the slots the runner
    would release - no more, no less.

    Ownership, not guessing: the ticket's current assignment is the proof.
    A live lease on THIS session keeps the slot (step 2 bounds it, and a
    worker merely starting or holding pre-exec is never cut off); a slot
    whose ticket moved on - reassigned session, or no longer implementing -
    is a ghost and must go."""
    kind = r.get("kind")
    if kind not in SWEEP_KINDS:
        return False
    if session in live:
        return False
    if kind == "implement":
        t = state.get(str(r.get("ticket") or ""))
        if (t is not None and t.status == "implementing"
                and t.session == session):
            return False
    # recover needs no ownership exception: a dead int-<tid> pane means
    # the recover stage replaces the resolver next tick, and the stale
    # reservation would only block the re-dispatch's worker_start (#206)
    return True


def _miss_path(f, who: str, session: str) -> Path:
    return f.state / "lifecycle" / f"miss-{who}-{session}.json"


def miss_bump(f, session: str, who: str = "sweep") -> int:
    """Count consecutive observations (per observer) that did NOT see the
    session. #198: one transient harness failure - an agent-get error or a
    partial session list - must neither fence live work nor release a live
    session's slot; release and fencing require two consecutive failed
    observations. Returns the new count."""
    p = _miss_path(f, who, session)
    try:
        n = int(json.loads(p.read_text()))
    except (OSError, ValueError):
        n = 0
    n += 1
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(p, json.dumps(n))
    return n


def miss_clear(f, session: str, who: str = "sweep") -> None:
    try:
        _miss_path(f, who, session).unlink()
    except OSError:
        pass

# #178: consecutive window failures back off exponentially and stop at the
# cap with a hold + decision. The churn this replaces was unbounded: nine
# full exclusive-device acquire/fail/restore cycles in ~30 seconds, live.
WF_CAP = 5
WF_BASE_SECS = 30
WF_MAX_SECS = 900


def _wf_path(c: Controller) -> Path:
    d = Path(c.f.state) / "lifecycle"
    d.mkdir(parents=True, exist_ok=True)
    return d / "window_fails.json"


def read_window_fails(c: Controller) -> dict:
    try:
        return json.loads(_wf_path(c).read_text())
    except (OSError, ValueError):
        return {}


def _fail_phase(res: dict) -> str:
    """Which window phase failed, from the supervisor result: a pre-exec
    hook, the workload, or restore/health (#178)."""
    for r in res.get("pre") or []:
        if r.get("rc"):
            return "pre_exec"
    wl = res.get("wl") or {}
    if wl.get("rc"):
        return "workload"
    for r in res.get("restore") or []:
        if r.get("rc"):
            return "restore"
    return "unknown"


def _note_window_fail(c: Controller, tid: str, phase: str) -> int:
    """Record a consecutive window failure: exponential backoff for the
    dispatcher, and at the cap the ticket is held and a maintainer decision
    opens - a durable cause (missing pointer, stale payload, absent image)
    must stop burning the exclusive device."""
    from codic import fs
    notes = read_window_fails(c)
    rec = notes.get(tid) or {}
    count = int(rec.get("count", 0)) + 1
    delay = min(WF_BASE_SECS * (2 ** (count - 1)), WF_MAX_SECS)
    notes[tid] = {"count": count, "phase": phase,
                  "not_before": _fmt(_parse(now_utc())
                                     + timedelta(seconds=delay)),
                  "at": now_utc()}
    fs.atomic_write(_wf_path(c), json.dumps(notes, sort_keys=True))
    if count >= WF_CAP:
        try:
            c.hold(f"wfhold-{tid}-{count}", tid,
                   reason=(f"{count} consecutive window failures (last "
                           f"phase {phase}); held to stop exclusive-device "
                           "churn - fix the cause, then resume (#178)"),
                   actor=ACTOR)
        except Rejection:
            pass
        try:
            c.decision_open(
                f"wfdec-{tid}-{count}",
                {"id": f"window-fail:{tid}", "kind": "window",
                 "severity": "warning",
                 "subject": (f"ticket {tid}: {count} consecutive window "
                             "failures"),
                 "reason": (f"last failing phase: {phase}; ticket held to "
                            "stop exclusive-device churn"),
                 "tickets": [tid],
                 "actions": ["fix the window cause",
                             "codic resume <ticket>"]},
                actor=ACTOR)
        except Rejection:
            pass
    return count


def _clear_window_failures(c: Controller, tid: str) -> None:
    from codic import fs
    notes = read_window_fails(c)
    if notes.pop(tid, None) is not None:
        fs.atomic_write(_wf_path(c), json.dumps(notes, sort_keys=True))
    try:
        c.decision_resolve(f"wfdec-res-{tid}", f"window-fail:{tid}",
                           resolution="a validation window succeeded",
                           actor=ACTOR)
    except Rejection:
        pass   # no cap decision was open


def _read_tail(path: str, limit: int = 4000) -> str:
    try:
        return Path(path).read_text(errors="replace")[-limit:]
    except Exception:  # noqa: BLE001
        return ""


def _window_evidence(res: dict) -> str:
    parts = ["WINDOW RESULT",
             json.dumps({k: res.get(k) for k in
                         ("ok", "pre_ok", "workload_ok", "restored")},
                        sort_keys=True)]
    wl = res.get("workload") or {}
    if wl:
        parts.append(f"workload rc={wl.get('rc')} command={wl.get('command')}")
        parts.append("stdout:\n" + _read_tail(wl.get("stdout", "")) )
        parts.append("stderr:\n" + _read_tail(wl.get("stderr", "")))
    for group in ("pre", "restore"):
        for r in res.get(group) or []:
            parts.append(f"{group} rc={r.get('rc')} hook={r.get('hook')}")
            err = _read_tail(r.get("stderr", ""))
            if err:
                parts.append(err)
    return "\n".join(parts)


def _finish_window(c, supervisor, name: str, e: dict, intent: dict, res: dict) -> None:
    tid = str(intent.get("ticket") or "")
    env = intent.get("env") or {}
    worker = str(env.get("worker") or f"w-{tid}")
    epoch = int(intent.get("lease_epoch") or 0)
    commit = str(env.get("commit") or "")
    if not commit:
        cp = subprocess.run(["git", "-C", str(c.f.repo), "rev-parse", "HEAD"],
                            capture_output=True, text=True)
        commit = cp.stdout.strip() if cp.returncode == 0 else ""
    sup = str(e.get("sup") or "")
    try:
        if res.get("restored") and res.get("ok"):
            c.window_complete(f"wc-{tid}-{epoch}", tid, worker=worker,
                              lease_epoch=epoch, commit=commit,
                              evidence=_window_evidence(res), actor=ACTOR)
            _clear_window_failures(c, tid)
        elif res.get("restored"):
            phase = _fail_phase(res)
            c.window_fail(f"wf-{tid}-{epoch}", tid, worker=worker,
                          lease_epoch=epoch,
                          reason=f"window {phase} failed; service restored",
                          restored=True, actor=ACTOR, phase=phase,
                          evidence=_window_evidence(res), commit=commit)
            _note_window_fail(c, tid, phase)
        else:
            c.resource_quarantine(f"rq-{name}-{epoch}", name,
                                  reason=f"window restore/health failed for {name}",
                                  actor=ACTOR)
            c.window_fail(f"wf-{tid}-{epoch}", tid, worker=worker,
                          lease_epoch=epoch,
                          reason="window restore/health failed; resource quarantined",
                          restored=False, actor=ACTOR, phase="restore",
                          evidence=_window_evidence(res), commit=commit)
            _note_window_fail(c, tid, "restore")
    except Rejection:
        pass
    if sup:
        supervisor.clear(sup)


def _abort_window(c, supervisor, name: str, e: dict, intent: dict, why: str) -> None:
    tid = str(intent.get("ticket") or "")
    env = intent.get("env") or {}
    worker = str(env.get("worker") or f"w-{tid}")
    epoch = int(intent.get("lease_epoch") or 0)
    sup = str(e.get("sup") or "")
    if sup:
        supervisor.terminate(sup)
    # Quarantine alone would leave a stopped service stopped. Attempt the
    # configured restoration in a fresh detached supervisor; the generic
    # resource reconciliation below frees only on a verified result and
    # re-quarantines on failure.
    cap = c.capacity
    hooks = ((cap.resource_hooks(name).get("restore") or [])
             + (cap.resource_hooks(name).get("health") or []))
    recovered = False
    if hooks:
        session = f"{sup or 'win'}-restore"
        deadline = _fmt(_parse(now_utc()) + timedelta(
            seconds=cap.resource_recovery_deadline(name)))
        try:
            c.resource_recover(f"rec-{name}-{session}", name, session=session,
                               deadline=deadline, actor=ACTOR)
            supervisor.launch(session, hooks,
                              timeout=cap.resource_recovery_deadline(name))
            recovered = True
        except Rejection:
            recovered = False
    if not recovered:
        try:
            c.resource_quarantine(f"rq-{name}-{epoch}", name,
                                  reason=f"{why} for {name}", actor=ACTOR)
        except Rejection:
            pass
    try:
        c.window_fail(f"wf-{tid}-{epoch}", tid, worker=worker, lease_epoch=epoch,
                      reason=why, restored=False, actor=ACTOR, phase="supervisor",
                      evidence=(f"WINDOW ABORTED\n{why}\nsupervisor: {sup}\n"
                                f"intent env: {env.get('commit', '')}"),
                      commit=str(env.get("commit") or ""))
        _note_window_fail(c, tid, "supervisor")
    except Rejection:
        pass


def _tid_from_name(name: str) -> str | None:
    parts = name.split("-")
    return parts[1] if len(parts) >= 2 and parts[0] in ("w", "r") else None


def _quarantine(c: Controller, tid, salt: str, reason: str) -> None:
    try:
        c.quarantine(f"quarantine-{tid}-{salt}", tid, reason=reason, actor=ACTOR)
    except Rejection:
        pass  # already quarantined or terminal; nothing to do


def reconcile(c: Controller, backend, *, now: str | None = None, supervisor=None) -> dict:
    now = now or now_utc()
    now_dt = _parse(now)
    state = c.state()
    intents = Intents(c.f.intents_dir).by_session()
    # list_sessions() lists tracked sessions; live() probes the real external
    # resource (and reaps a finished child), so a dead worker is not mistaken
    # for a running one just because its pidfile still exists.
    live = {n for n in backend.list_sessions() if backend.live(n)}
    report = {"busy": [], "pending": [], "expired": [], "settled": [],
              "stale_terminated": [], "stale_quarantined": [], "orphan_quarantined": []}

    # 1. classify every live external session against the current lease.
    for name in sorted(live):
        intent = intents.get(name)
        tid = (intent or {}).get("ticket") or _tid_from_name(name)
        kind = (intent or {}).get("kind")
        t = state.get(tid) if tid else None
        if intent is None:
            _terminate(c, backend, name)
            if tid:
                _quarantine(c, tid, name, f"orphan session {name} with no recorded intent")
            report["orphan_quarantined"].append(name)
        elif kind in ("review", "approve"):
            expected = "review_ready" if kind == "review" else "approval_ready"
            if t is not None and t.status == expected:
                report["busy"].append(name)
            else:
                _terminate(c, backend, name)
                report["stale_terminated"].append(name)
        elif (kind == "scope" and t is not None and not t.held
              and not t.quarantined
              and t.status not in ("done", "cancelled")
              # explicit None test: a proposed ticket's epoch is 0, which
              # `or -1` would silently turn into a mismatch
              and t.lease_epoch == (int(intent["lease_epoch"])
                                    if intent.get("lease_epoch") is not None
                                    else -1)):
            # #189: the architect reads the ticket WITHOUT leasing it - the
            # ticket stays proposed while scope runs, so the implementing
            # branch below can never match and every live architect fell to
            # the "wasted process" fallback and was killed one tick after
            # launch. A live architect is the only process that can produce
            # ticket.scoped: it is busy. A superseded epoch (claim/requeue
            # after launch) still falls through to the fencing path below.
            report["busy"].append(name)
        elif (kind == "recover" and t is not None
              and t.status == "integration_conflict"
              and not t.held and not t.quarantined
              and str((t.integration or {}).get("resolver") or "") == name
              and (int((t.integration or {}).get("resolve_epoch") or -1)
                   == (int(intent["lease_epoch"])
                       if intent.get("lease_epoch") is not None else -1))):
            # #278: a live integration resolver is busy while it owns the
            # current recover claim. Without this branch it fell into the
            # stale sweep below: pane closed and worker.end every tick,
            # while the server-hosted session survived the pane and
            # _recover dispatched a duplicate resolver against it. A
            # superseded epoch, a held/quarantined ticket, or a ticket that
            # left integration_conflict still falls through and is stopped
            # pane + abort hook.
            report["busy"].append(name)
        elif (t is not None and t.status == "implementing"
              and t.lease_epoch == int(intent.get("lease_epoch") or -1)):
            report["busy"].append(name)
        else:
            # The session's lease is superseded. Always stop the wasted
            # process. Quarantine only when the ticket is actively
            # implementing under a DIFFERENT epoch — two live workers on one
            # ticket is contested ownership. A worker merely winding down
            # after its own submit/fail (ticket no longer implementing) is
            # benign: terminate, do not quarantine.
            _terminate(c, backend, name)
            # #225: `contested` means a SECOND lease-holder is live. A scope
            # session never leases its ticket (#189), so a qualification pane
            # lingering past its own submit and the claim it fed is a benign
            # handoff, not contested ownership. Fencing here quarantined the
            # innocent live implementer (ninox T49: qualified 5124, claimed
            # 5125, quarantined 5127 by arch-t49 while the lease had just
            # transferred cleanly).
            contested = (t is not None and t.status == "implementing"
                         and kind != "scope")
            if tid and contested:
                _quarantine(c, tid, name, f"stale worker session {name}; lease superseded")
                report["stale_quarantined"].append(name)
            else:
                report["stale_terminated"].append(name)

    # 1b. close panes for tracked sessions whose process is gone and whose
    #     ticket has already moved on (settled). A launch window (pane created,
    #     process not yet in the foreground) is not settled, so this never
    #     kills a worker that is merely starting.
    for name in sorted(set(backend.list_sessions()) - live):
        intent = intents.get(name)
        if not intent:
            continue
        tid = intent.get("ticket")
        t = state.get(tid) if tid else None
        kind = intent.get("kind")
        # #278: a recover pane is settled only when the ticket no longer
        # owns this resolver claim (left integration_conflict, reassigned,
        # or epoch superseded); a current claim keeps its pane.
        integ = (getattr(t, "integration", None) or {}) if t else {}
        recover_current = (
            t is not None and t.status == "integration_conflict"
            and not t.held and not t.quarantined
            and str(integ.get("resolver") or "") == name
            and int(integ.get("resolve_epoch") or -1)
                == (int(intent["lease_epoch"])
                    if intent.get("lease_epoch") is not None else -1))
        settled = (
            (kind == "worker" and (t is None or t.status != "implementing"))
            or (kind == "review" and (t is None or t.status != "review_ready"))
            or (kind == "approve" and (t is None or t.status != "approval_ready"))
            or (kind == "acceptance" and (t is None or t.status != "implementing"))
            or (kind == "plan" and t is None)
            or (kind == "scope" and (t is None
                                     or t.status in ("done", "cancelled")
                                     or t.scoped_digest == t.contract_digest))
            or (kind == "recover" and not recover_current)
        )
        if settled:
            # #278: a settled recover pane still gets the full stop - pane
            # close plus the abort hook - because a server-hosted resolver
            # outlives its pane (#263); backend.terminate alone leaves it
            # running against a claim it no longer owns.
            if kind == "recover":
                _terminate(c, backend, name)
            else:
                backend.terminate(name)
            report["settled"].append(name)

    # 2. expire leases that have no live worker and whose deadline has passed.
    for t in sorted(state.tickets.values(), key=lambda x: int(x.id) if x.id.isdigit() else 0):
        if t.status != "implementing":
            continue
        has_live = any(intents.get(n, {}).get("ticket") == t.id
                       and int(intents.get(n, {}).get("lease_epoch") or -1) == t.lease_epoch
                       for n in live)
        if has_live:
            continue
        if not t.lease_deadline or _parse(t.lease_deadline) <= now_dt:
            # #173: a ticket left `implementing` with an EMPTY deadline (an
            # earlier finalize/attempt path cleared the lease) matched
            # neither the expired branch nor has_live - it requeued as
            # "pending" forever, unclaimable and unreclaimable. With no
            # live worker owning this epoch, the lease is over: expire it.
            try:
                out = c.lease_expire(f"lease-expire-{t.id}-{t.lease_epoch}", t.id,
                                     lease_epoch=t.lease_epoch, actor=ACTOR)
                if not out.deduped:
                    report["expired"].append(t.id)
            except Rejection:
                pass  # superseded by a concurrent transition
        else:
            report["pending"].append(t.id)

    # 3. release slots held by assessment workers - and by implementation
    #    workers whose ownership has ended - that are no longer live. These
    #    have no ticket lease protecting them forever, so reconciliation is
    #    what prevents a finished or crashed worker from leaking capacity.
    #    #173: implement reservations used to be missed entirely; one left
    #    by a refused finalize (rc 1, pane gone, lease released) survived
    #    restarts and `codic attempts clear`. An implement slot is only
    #    swept when its claim no longer owns the ticket (ticket gone, not
    #    implementing, or the ticket's assignment moved to a different
    #    session); a live lease on this session keeps the slot until step 2
    #    expires it, so a worker that is starting or waiting on pre-exec is
    #    never cut off.
    for session, r in list(state.reservations.items()):
        if session in live:
            miss_clear(c.f, session)
            continue
        # #195: scope sessions hold a role slot but never lease their
        # ticket, so no lease machinery releases them; qualification,
        # a crash, or a fenced protocol failure must all end at this
        # sweep when the session is not live.
        if not sweepable(state, session, r, live):
            continue
        # #198: a single transient harness error must not release the
        # slot of a session that is actually working - confirm the loss
        # on a second consecutive pass before recording worker.end.
        if miss_bump(c.f, session) < 2:
            continue
        kind = r.get("kind")
        try:
            # op ids are unique per release: session names are reused
            # across re-dispatch, and a stable op id would dedup the
            # second worker_end right back into a leak (#195, #198)
            c.worker_end(f"wend-{session}-{uuid.uuid4().hex[:8]}",
                         session, actor=ACTOR)
        except Rejection:
            pass
        miss_clear(c.f, session)

    # 3b. #177: release ledger holders whose session is gone. worker.start
    #     reserves holders; worker.end releases them only while the matching
    #     reservation still exists, and step 3 only sweeps review/approve/
    #     acceptance/implement reservations. A restart between start and end
    #     (recovery completing via another path) leaves a holder with no
    #     live session and no sweeping path - a permanent, silent block on
    #     every window that drains the resource. A holder the ticket still
    #     assigns is NOT swept: that session is starting or bounded by
    #     step 2; only holders the ticket has moved on from are ghosts.
    for name, e in list(state.resource_ledger.items()):
        for holder, ht in list((e.get("holders") or {}).items()):
            if holder in live:
                continue
            t = state.get(str(ht))
            if t is not None and (t.session == holder or t.leased_to == holder):
                continue
            try:
                out = c.resource_release(f"holder-sweep-{name}-{holder}", name,
                                         session=holder, actor=ACTOR)
                if not out.deduped:
                    report.setdefault("holders_swept", []).append(
                        f"{name}:{holder}")
            except Rejection:
                pass

    # 3c. #185: lift automatic window drains whose window has finalized. A
    #     window drain is marked with the claiming ticket and lifted by that
    #     window's completion/failure; when those events are refused (fence
    #     mismatch after a restart) the flag survives - live case: gufo
    #     stayed `drained` from window '45' long finished, so resource_usable
    #     refused the local provider and approvals silently starved for
    #     25 minutes. The proof of finalization is the lease: an active
    #     window holds its ticket's lease; a drained-by ticket with no lease
    #     has no window. Manual drains (drain_auto false) are untouched.
    for name, e in list(state.resource_ledger.items()):
        if not (e.get("drained") and e.get("drain_auto")):
            continue
        by = str(e.get("drain_by") or "")
        t = state.get(by) if by else None
        if t is None or t.leased_to:
            continue
        try:
            out = c.resource_resume(f"drain-sweep-{name}-{by}", name, actor=ACTOR)
            if not out.deduped:
                report.setdefault("drains_lifted", []).append(f"{name}:{by}")
        except Rejection:
            pass

    # 3d. a window-fail streak belongs to a ticket that can still run
    #     windows. Once the ticket is terminal - closed by a verdict,
    #     cancelled - the streak note and its cap decision are history:
    #     clear both so the board shows only live conditions.
    for tid_w in list(read_window_fails(c)):
        tw = state.get(tid_w)
        if tw is not None and tw.status not in ("done", "cancelled"):
            continue
        _clear_window_failures(c, tid_w)
        report.setdefault("streaks_cleared", []).append(tid_w)

    # 3e. #225: a fence that lands on a ticket whose device window opened
    #     behind the deferred pre-exec launch must abort that window. The
    #     launch pass refuses a pane behind a fence, and nothing else ever
    #     releases the holder: the ledger sat `ready` with the device-side
    #     window marker raised (fail-closed) until ops ran the project's
    #     restore hook by hand. Release the holder with the ticket's own
    #     restore verdict so
    #     the drain runs the restore/health hooks - the path that completes
    #     restoration AND lowers the marker - and frees only on a verified
    #     result. Only a window whose workload never started is aborted
    #     (pending_resource still on the intent); a launched payload owns
    #     the device through its own sequence and traps.
    st = c.state()   # fresh: the sweep above may have just committed a fence
    intents_now = Intents(c.f.intents_dir).by_session()
    for name, e in list(st.resource_ledger.items()):
        if e.get("phase") != "ready":
            continue
        for holder, ht in list((e.get("holders") or {}).items()):
            t = st.get(str(ht))
            if t is None or not t.quarantined or t.session != holder:
                continue
            it = intents_now.get(holder) or {}
            if str((it.get("env") or {}).get("pending_resource") or "") != "1":
                continue
            try:
                out = c.resource_release(
                    f"fence-abort-{name}-{holder}", name, session=holder,
                    drain=bool((t.resource_restore or {}).get(name)),
                    actor=ACTOR)
                if not out.deduped:
                    report.setdefault("windows_aborted", []).append(
                        f"{name}:{holder}")
            except Rejection:
                pass

    # 3b. force-close execution-scoped windows whose owning attempt is gone
    #     (#267/#268). A window is durable journal state: it survives a runner
    #     restart, and an agent that dies mid-window must not leak the lane.
    #     A window is closed when its ticket is no longer implementing, when
    #     the lease was superseded (epoch moved, re-dispatched under a new
    #     session) or quarantined, or when the hold exceeded the configured
    #     ceiling (a wedge guard, not an engineering budget). Close follows the
    #     ordinary release path: restore-requiring resources drain and free
    #     only after verified restoration, so a straggler workload cannot
    #     hand a dirty device to the next holder.
    st = c.state()
    for name, e in list(st.resource_ledger.items()):
        for sess, w in list((e.get("windows") or {}).items()):
            tid = str(w.get("ticket") or "")
            t = st.get(tid)
            why = ""
            if t is None or t.status != "implementing":
                why = "ticket no longer implementing"
            elif t.quarantined:
                why = "attempt quarantined"
            elif t.lease_epoch != int(w.get("epoch", -1)) or t.session != sess:
                why = "lease superseded"
            else:
                ceiling = c.capacity.resource_window_max_hold(name)
                opened = _parse(str(w.get("at") or "")) if w.get("at") else None
                if ceiling and opened and \
                        (now_dt - opened).total_seconds() > ceiling:
                    why = f"hold exceeded {ceiling}s ceiling"
            if not why:
                continue
            # #274: the ledger must not outrun the physical world. Terminate
            # the owning session BEFORE the ledger close - pane close plus
            # the project's abort hook (the generic seam, #263) through
            # which a project stops whatever host-side workload its session
            # started. Only then does the release path ask the restore hooks
            # to verify the device, so verification sees a device whose
            # workload was told to stop instead of one still physically
            # held by a survivor of the dead attempt.
            _terminate(c, backend, sess)
            try:
                out = c.window_close(f"win-force-{name}-{sess}-{now}", tid,
                                     resource=name, actor=ACTOR)
                if not out.deduped:
                    report.setdefault("windows_force_closed", []).append(
                        f"{name}:{sess}:{why}")
            except Rejection:
                pass

    # 3f. #277: drop durable window-queue places whose lease generation is
    #     gone (ticket no longer implementing, epoch superseded, session
    #     changed, or quarantined). Journalled lease-ending transitions
    #     already purge via the reducer; this sweep settles places left by
    #     paths that never journalled a release (runner restart onto a new
    #     session, operator edits). Order of survivors is untouched.
    st = c.state()
    for name, e in list(st.resource_ledger.items()):
        for x in list((e.get("window_queue") or [])):
            tid = str(x.get("ticket") or "")
            t = st.get(tid)
            stale = (t is None or t.status != "implementing"
                     or t.quarantined
                     or t.lease_epoch != int(x.get("epoch", -1))
                     or t.session != x.get("session"))
            if not stale:
                continue
            try:
                out = c.window_dequeue(
                    f"win-deq-{name}-{x.get('session')}-{now}", tid,
                    resource=name, actor=ACTOR, reason="stale waiter")
                if not out.deduped:
                    report.setdefault("window_waiters_dropped", []).append(
                        f"{name}:{tid}")
            except Rejection:
                pass

    # 4. reconcile resource hook phases against the supervisor's actual result
    #    and the independent recovery deadline. A hook that reported success
    #    advances the phase; a failure or an expired deadline quarantines the
    #    resource (uncertain), never assuming the external action completed.
    if supervisor is not None:
        state = c.state()
        intents = Intents(c.f.intents_dir).by_session()
        for name, e in list(state.resource_ledger.items()):
            phase = e.get("phase")
            sup = e.get("sup")
            if phase not in ("acquiring", "draining") or not sup:
                # no supervisor attached yet: the runner will start one; nothing
                # external to reconcile, and the resource stays fenced meanwhile
                continue
            intent = intents.get(sup)
            if intent and intent.get("kind") == "acceptance-run":
                # The runner owns acceptance window execution and completion;
                # it records evidence and starts the integrator itself.
                continue
            expired = bool(e.get("deadline")) and _parse(e["deadline"]) <= now_dt
            if intent and intent.get("kind") == "window":
                res = supervisor.result(sup)
                if res is not None:
                    _finish_window(c, supervisor, name, e, intent, res)
                    continue
                alive = supervisor.live(sup)
                if expired or not alive:
                    _abort_window(c, supervisor, name, e, intent,
                                  "recovery deadline exceeded" if expired
                                  else "supervisor died without a result")
                continue
            res = supervisor.result(sup) if sup else None
            # #210: the supervisor name repeats every round
            # (sup-<name>-acq/-rel), so the result ops must carry the
            # journalled round id or the second round dedups against the
            # first and the resource never transitions.
            rnd = f"{e.get('gen', 0)}"
            if res is not None:
                if res.get("ok"):
                    if phase == "acquiring":
                        c.resource_ready(f"rready-{name}-{sup}-{rnd}", name,
                                         actor=ACTOR)
                    else:
                        c.resource_free(f"rfree-{name}-{sup}-{rnd}", name,
                                        actor=ACTOR,
                                        resume=bool(e.get("verify")))
                        # #279: verified restoration is the only thing that
                        # clears the quarantine note decision.
                        _clear_quarantine_decision(c, name)
                    if sup:
                        supervisor.clear(sup)
                else:
                    # #210 addendum: exit 6 means a payload window holds
                    # the device - the ticket's own drain/workload/restore
                    # sequence is the single owner right now. Back off and
                    # retry; never quarantine a live payload window.
                    results = res.get("results") or []
                    busy = bool(results) and results[-1].get("rc") == 6
                    if busy and expired:
                        # the payload held the window past the recovery
                        # deadline: fence it, never assume success
                        why = "payload window held past the deadline"
                    elif busy:
                        if sup:
                            supervisor.clear(sup)
                        c.resource_busy(
                            f"rbusy-{name}-{sup}-{rnd}", name,
                            reason="payload window holds the device (exit 6)",
                            actor=ACTOR)
                        continue
                    else:
                        why = f"hook failed for {name}"
                    c.resource_quarantine(f"rq-{name}-{sup}-{rnd}", name,
                                          reason=why, actor=ACTOR)
                    _note_quarantine(c, name, why)
                    # #279: drop the failed result so no later pass re-reads
                    # it as this round's evidence (the ok/busy paths clear
                    # too; a stale result over a draining phase wedged the
                    # phase machine when the quarantine op deduped).
                    if sup:
                        supervisor.clear(sup)
                continue
            alive = supervisor.live(sup) if sup else False
            if expired or not alive:
                # uncertain: the hook never reported (crashed) or blew past its
                # independent recovery deadline. Fence it; never assume success.
                if sup:
                    supervisor.terminate(sup)
                why = ("recovery deadline exceeded" if expired
                       else "supervisor died without a result")
                c.resource_quarantine(f"rq-{name}-{sup or 'x'}-{rnd}", name,
                                      reason=f"{why} for {name}", actor=ACTOR)
                _note_quarantine(c, name, why)
    return report


def _note_quarantine(c: Controller, name: str, why: str) -> None:
    """#274: a quarantined resource stays fenced because physical
    restoration could not be verified - most often because a workload of
    the last holder survived its session. Availability must reflect
    verified restoration, not ledger wishes, so name the situation visibly
    for ops; #266 re-verifies automatically once the cause is repaired."""
    # #279: generation-scoped op id. A stable id deduped every reopen
    # after the first verified free had resolved the decision, so a later
    # incident silently lost its visible note.
    rec = c.state().decisions.get(f"resource-quarantine:{name}") or {}
    gen = int(rec.get("generation", 0)) + 1
    try:
        c.decision_open(
            f"quardec-{name}-g{gen}",
            {"id": f"resource-quarantine:{name}", "kind": "resource",
             "severity": "warning",
             "subject": f"resource {name} quarantined: {why}",
             "reason": ("restore/health verification failed or never "
                        "reported; the resource stays fenced until a "
                        "verified restoration - a surviving workload of "
                        "the last holder is the usual cause"),
             "actions": [f"check for surviving host workloads holding {name}",
                         "run the project restore/health hooks, then "
                         f"codic resource verify {name}"]},
            actor=ACTOR)
    except Rejection:
        pass   # decision already open for this resource


def _clear_quarantine_decision(c: Controller, name: str) -> None:
    """#279: only a verified resource.free clears the quarantine note."""
    rec = c.state().decisions.get(f"resource-quarantine:{name}") or {}
    gen = int(rec.get("generation", 1)) or 1
    try:
        c.decision_resolve(
            f"quar-free-{name}-g{gen}", f"resource-quarantine:{name}",
            resolution="verified restoration (resource.free)",
            actor=ACTOR)
    except Rejection:
        pass   # no note was open for this resource
