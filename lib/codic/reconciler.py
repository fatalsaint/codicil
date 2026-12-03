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

from .controller import Controller, Rejection, _parse
from .fs import now_utc
from .intents import Intents

ACTOR = {"role": "controller", "id": "reconcile"}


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
            backend.terminate(name)
            if tid:
                _quarantine(c, tid, name, f"orphan session {name} with no recorded intent")
            report["orphan_quarantined"].append(name)
        elif kind in ("review", "approve"):
            expected = "review_ready" if kind == "review" else "approval_ready"
            if t is not None and t.status == expected:
                report["busy"].append(name)
            else:
                backend.terminate(name)
                report["stale_terminated"].append(name)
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
            backend.terminate(name)
            contested = t is not None and t.status == "implementing"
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
        settled = (
            (kind == "worker" and (t is None or t.status != "implementing"))
            or (kind == "review" and (t is None or t.status != "review_ready"))
            or (kind == "approve" and (t is None or t.status != "approval_ready"))
            or (kind == "plan" and t is None)
        )
        if settled:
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
        if t.lease_deadline and _parse(t.lease_deadline) <= now_dt:
            try:
                out = c.lease_expire(f"lease-expire-{t.id}-{t.lease_epoch}", t.id,
                                     lease_epoch=t.lease_epoch, actor=ACTOR)
                if not out.deduped:
                    report["expired"].append(t.id)
            except Rejection:
                pass  # superseded by a concurrent transition
        else:
            report["pending"].append(t.id)

    # 3. release slots held by review/approval workers that are no longer
    #    live. These have no ticket lease, so reconciliation is what prevents
    #    a finished or crashed reviewer/approver from leaking capacity.
    for session, r in list(state.reservations.items()):
        if r.get("kind") in ("review", "approve") and session not in live:
            try:
                c.worker_end(f"wend-{session}", session, actor=ACTOR)
            except Rejection:
                pass

    # 4. reconcile resource hook phases against the supervisor's actual result
    #    and the independent recovery deadline. A hook that reported success
    #    advances the phase; a failure or an expired deadline quarantines the
    #    resource (uncertain), never assuming the external action completed.
    if supervisor is not None:
        state = c.state()
        for name, e in list(state.resource_ledger.items()):
            phase = e.get("phase")
            sup = e.get("sup")
            if phase not in ("acquiring", "draining") or not sup:
                # no supervisor attached yet: the runner will start one; nothing
                # external to reconcile, and the resource stays fenced meanwhile
                continue
            res = supervisor.result(sup) if sup else None
            expired = bool(e.get("deadline")) and _parse(e["deadline"]) <= now_dt
            if res is not None:
                if res.get("ok"):
                    if phase == "acquiring":
                        c.resource_ready(f"rready-{name}-{sup}", name, actor=ACTOR)
                    else:
                        c.resource_free(f"rfree-{name}-{sup}", name, actor=ACTOR)
                    if sup:
                        supervisor.clear(sup)
                else:
                    c.resource_quarantine(f"rq-{name}-{sup}", name,
                                          reason=f"hook failed for {name}", actor=ACTOR)
                continue
            alive = supervisor.live(sup) if sup else False
            if expired or not alive:
                # uncertain: the hook never reported (crashed) or blew past its
                # independent recovery deadline. Fence it; never assume success.
                if sup:
                    supervisor.terminate(sup)
                why = ("recovery deadline exceeded" if expired
                       else "supervisor died without a result")
                c.resource_quarantine(f"rq-{name}-{sup or 'x'}", name,
                                      reason=f"{why} for {name}", actor=ACTOR)
    return report
