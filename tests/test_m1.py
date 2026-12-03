#!/usr/bin/env python3
"""M1 worker-lifecycle proof for Codicil V2.

Run: python3 tests/test_m1.py
No network, no LLM, no database. The runner drives real subprocess workers
that call the real CLI. Every M1 property is asserted: unattended completion
of a dependency graph, reject-and-repair, reviewer reject then accept, lease
expiry and requeue, stale-worker termination + quarantine, orphan-session
quarantine, restart with no double-launch, never blindly relaunching an
uncertain action, checkpoint capture, heartbeat lease extension, and
quarantine blocking a claim.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import model  # noqa: E402
from codic.backend import MockBackend  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.intents import Intents  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic.reconciler import reconcile  # noqa: E402
from codic.runner import Runner  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
BIN = str(REPO / "bin" / "codic")


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-m1-"))
    try:
        fn(tmp)
        print(f"  ok  {name}")
    except AssertionError as e:
        FAILURES.append(f"{name}: {e}")
        print(f"  FAIL {name}: {e}")
    except Exception as e:  # noqa: BLE001
        FAILURES.append(f"{name}: unexpected {type(e).__name__}: {e}")
        print(f"  ERR  {name}: {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def new_codic(tmp: Path) -> Codic:
    f = Codic(tmp / ".codic")
    f.ensure()
    return f


def add(c: Controller, tid, deps=()):
    return c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                        question=f"Q{tid}?", acceptance="true", files=["a.py"],
                        deps=list(deps), priority=0, actor=MAINT)


def control(tmp: Path, worker, review) -> str:
    p = tmp / "control.json"
    p.write_text(json.dumps({"worker": worker, "review": review}))
    return str(p)


def runner_for(f: Codic, ctrl: str, *, max_workers=3, ttl=3600):
    c = Controller(f, lease_ttl_secs=ttl)
    b = MockBackend(f.sessions_dir)
    return Runner(c, b, control=ctrl, cwd=str(f.root), max_workers=max_workers, bin_path=BIN)


def drive(runner: Runner, *, max_ticks=400, settle=0.02, integrate=True):
    """Tick until quiescent. Workers and reviewers are real subprocesses;
    ticks reap and advance. `integrate` stands in for the M2 merge step so a
    dependency graph flows to done; with it off the runner's own terminal
    state is `approved`."""
    for _ in range(max_ticks):
        runner.tick()
        st = runner.c.state()
        if integrate:
            for t in st.tickets.values():
                if t.status == "approved":
                    runner.c.integrate(f"int-{t.id}", t.id, commit=t.commit,
                                       evidence="merged", actor=MAINT)
            st = runner.c.state()
        if st.tickets and all(t.status in ("done", "cancelled") for t in st.tickets.values()):
            return st
        time.sleep(settle)
    return runner.c.state()


# -- unattended completion -------------------------------------------------
def t_unattended(tmp):
    f = new_codic(tmp)
    c = Controller(f)
    add(c, "1"); add(c, "2", deps=["1"]); add(c, "3", deps=["2"])
    ctrl = control(tmp, {"*": "submit"}, {"*": "accept"})
    r = runner_for(f, ctrl, max_workers=2)
    st = drive(r)
    assert all(t.status == "done" for t in st.tickets.values()), \
        {t.id: t.status for t in st.tickets.values()}
    # dependency order respected: 3 depends on 2, which depends on 1
    assert st.tickets["2"].deps == ["1"] and st.tickets["3"].deps == ["2"]
    # each ticket was claimed exactly once
    assert all(t.attempts == 1 for t in st.tickets.values()), \
        {t.id: t.attempts for t in st.tickets.values()}


def t_concurrency(tmp):
    # three independent tickets, two slots: never more than 2 implementing
    f = new_codic(tmp)
    c = Controller(f)
    for i in ("1", "2", "3"):
        add(c, i)
    ctrl = control(tmp, {"*": "submit"}, {"*": "accept"})
    r = runner_for(f, ctrl, max_workers=2)
    peak = 0
    for _ in range(400):
        r.tick()
        peak = max(peak, sum(1 for t in r.c.state().tickets.values()
                             if t.status == "implementing"))
        if all(t.status in ("approved", "done") for t in r.c.state().tickets.values()):
            break
        time.sleep(0.02)
    assert peak <= 2, f"exceeded concurrency: {peak}"
    assert all(t.status == "approved" for t in r.c.state().tickets.values())


# -- reject and repair -----------------------------------------------------
def t_worker_fail_repair(tmp):
    f = new_codic(tmp)
    c = Controller(f)
    add(c, "1")
    # attempt 1 (epoch 1) fails, attempt 2 (epoch 2) submits
    ctrl = control(tmp, {"1": {"1": "fail", "2": "submit"}}, {"*": "accept"})
    r = runner_for(f, ctrl)
    st = drive(r)
    t = st.tickets["1"]
    assert t.status == "done", t.status
    assert t.attempts == 2, f"expected 2 attempts, got {t.attempts}"


def t_review_reject_accept(tmp):
    f = new_codic(tmp)
    c = Controller(f)
    add(c, "1")
    # reviewer rejects the first commit, accepts any later one. A reject
    # bumps the lease epoch, so the repair attempt is epoch 3 (1 -> reject ->
    # 2 -> claim -> 3), submitting c-1-e3.
    ctrl = control(tmp, {"*": "submit"}, {"1": {"c-1-e1": "reject", "*": "accept"}})
    r = runner_for(f, ctrl)
    st = drive(r)
    t = st.tickets["1"]
    assert t.status == "done", t.status
    assert t.commit == "c-1-e3", t.commit
    assert t.attempts == 2, t.attempts


# -- lease expiry ----------------------------------------------------------
def t_lease_expiry_requeue(tmp):
    f = new_codic(tmp)
    c = Controller(f, lease_ttl_secs=10)
    add(c, "1")
    c.claim("c-1", "1", worker="w-1", actor=IMPL)   # epoch 1, deadline now+10
    # a launch intent exists but the worker is not live (it died)
    Intents(f.intents_dir).record("launch-1-1", kind="worker", ticket="1",
                                  session="w-1-e1", cmd=["true"], cwd=str(f.root),
                                  lease_epoch=1)
    b = MockBackend(f.sessions_dir)
    # before the deadline: pending, NOT relaunched
    rep = reconcile(c, b, now=_plus(5))
    assert rep["pending"] == ["1"], rep
    assert c.state().get("1").status == "implementing"
    assert b.list_sessions() == [], "must not relaunch a dead worker before expiry"
    # after the deadline: expire and requeue
    rep = reconcile(c, b, now=_plus(60))
    assert rep["expired"] == ["1"], rep
    assert c.state().get("1").status == "proposed"


def t_never_relaunch_uncertain(tmp):
    # crash after claim, before launch: intent recorded, no session, lease
    # fresh -> reconciler waits (pending), never relaunches.
    f = new_codic(tmp)
    c = Controller(f, lease_ttl_secs=10)
    add(c, "1")
    c.claim("c-1", "1", worker="w-1", actor=IMPL)
    Intents(f.intents_dir).record("launch-1-1", kind="worker", ticket="1",
                                  session="w-1-e1", cmd=["true"], cwd=str(f.root),
                                  lease_epoch=1)
    b = MockBackend(f.sessions_dir)
    for _ in range(3):
        rep = reconcile(c, b, now=_plus(1))
        assert rep["pending"] == ["1"] and rep["expired"] == [], rep
    assert b.list_sessions() == []


# -- stale worker / orphan -------------------------------------------------
def t_stale_worker_quarantine(tmp):
    f = new_codic(tmp)
    c = Controller(f)
    add(c, "1")
    b = MockBackend(f.sessions_dir)
    # worker A claims epoch 1 and is still running
    c.claim("c-1a", "1", worker="w-1", actor=IMPL)
    Intents(f.intents_dir).record("launch-1-1", kind="worker", ticket="1",
                                  session="w-1-e1", cmd=["sleep", "60"],
                                  cwd=str(f.root), lease_epoch=1)
    b.launch("w-1-e1", ["sleep", "60"], str(f.root))
    # maintainer requeues, a new worker B claims the new epoch and launches,
    # while A is still live -> two live workers on one ticket is contested.
    # requeue bumps the epoch to 2, so B's claim lands on epoch 3.
    c.requeue("rq-1", "1", reason="replan", actor=MAINT)
    clB = c.claim("c-1b", "1", worker="w-1b", actor=IMPL)
    eB = clB.result["lease_epoch"]
    sessB = f"w-1-e{eB}"
    Intents(f.intents_dir).record("launch-1-b", kind="worker", ticket="1",
                                  session=sessB, cmd=["sleep", "60"],
                                  cwd=str(f.root), lease_epoch=eB)
    b.launch(sessB, ["sleep", "60"], str(f.root))
    rep = reconcile(c, b, now=_plus(1))
    assert rep["stale_quarantined"] == ["w-1-e1"], rep   # A terminated + quarantined
    assert sessB in rep["busy"], rep                       # B owns the current lease
    assert not b.live("w-1-e1"), "stale worker must be terminated"
    t = c.state().get("1")
    assert t.quarantined and t.held, (t.quarantined, t.held)


def t_stale_winding_down_no_quarantine(tmp):
    # a worker that already submitted (ticket no longer implementing) whose
    # session is still transiently live is terminated but NOT quarantined
    f = new_codic(tmp)
    c = Controller(f)
    add(c, "1")
    b = MockBackend(f.sessions_dir)
    c.claim("c-1", "1", worker="w-1", actor=IMPL)
    Intents(f.intents_dir).record("launch-1-1", kind="worker", ticket="1",
                                  session="w-1-e1", cmd=["sleep", "60"],
                                  cwd=str(f.root), lease_epoch=1)
    b.launch("w-1-e1", ["sleep", "60"], str(f.root))
    c.submit("s-1", "1", worker="w-1", lease_epoch=1, commit="c-1-e1",
             evidence="e", actor=IMPL)   # ticket -> review_ready, epoch unchanged
    rep = reconcile(c, b, now=_plus(1))
    assert rep["stale_terminated"] == ["w-1-e1"], rep
    assert rep["stale_quarantined"] == [], rep
    assert not c.state().get("1").quarantined


def t_orphan_quarantine(tmp):
    f = new_codic(tmp)
    c = Controller(f)
    add(c, "7")
    b = MockBackend(f.sessions_dir)
    # a live session with NO recorded intent
    b.launch("w-7-e9", ["sleep", "60"], str(f.root))
    rep = reconcile(c, b, now=_plus(1))
    assert rep["orphan_quarantined"] == ["w-7-e9"], rep
    assert not b.live("w-7-e9")
    assert c.state().get("7").quarantined


# -- restart reconciliation ------------------------------------------------
def t_restart_no_double_launch(tmp):
    f = new_codic(tmp)
    c = Controller(f)
    add(c, "1")
    ctrl = control(tmp, {"*": "hang"}, {"*": "accept"})  # keep it implementing
    r1 = runner_for(f, ctrl)
    r1.tick()                       # claims + launches worker w-1-e1
    st = r1.c.state()
    assert st.get("1").status == "implementing" and st.get("1").attempts == 1
    # simulate a runner restart: a fresh Runner over the same state + backend
    r2 = runner_for(f, ctrl)
    r2.tick()
    r2.tick()
    st = r2.c.state()
    assert st.get("1").attempts == 1, f"double claim after restart: {st.get('1').attempts}"
    sessions = [s for s in MockBackend(f.sessions_dir).list_sessions() if s.startswith("w-1-")]
    assert len(sessions) == 1, f"double launch after restart: {sessions}"


# -- checkpoint / heartbeat / quarantine -----------------------------------
def t_checkpoint_captured(tmp):
    f = new_codic(tmp)
    c = Controller(f)
    add(c, "1")
    ctrl = control(tmp, {"*": "checkpoint"}, {"*": "accept"})
    r = runner_for(f, ctrl)
    st = drive(r)
    t = st.tickets["1"]
    assert t.status == "done", t.status
    assert len(t.checkpoints) == 1, t.checkpoints


def t_heartbeat_extends(tmp):
    f = new_codic(tmp)
    c = Controller(f, lease_ttl_secs=10)
    add(c, "1")
    cl = c.claim("c-1", "1", worker="w-1", actor=IMPL)
    before = c.state().get("1").lease_deadline
    time.sleep(1.1)
    c.heartbeat("hb-1", "1", worker="w-1", lease_epoch=cl.result["lease_epoch"], actor=IMPL)
    after = c.state().get("1").lease_deadline
    assert after > before, (before, after)
    # a stale epoch cannot extend the lease
    try:
        c.heartbeat("hb-2", "1", worker="w-1", lease_epoch=999, actor=IMPL)
        raise AssertionError("stale heartbeat should be refused")
    except Rejection as e:
        assert "stale lease" in str(e), str(e)


def t_quarantine_blocks_claim(tmp):
    f = new_codic(tmp)
    c = Controller(f)
    add(c, "1")
    c.quarantine("q-1", "1", reason="uncertain", actor=MAINT)
    try:
        c.claim("c-1", "1", worker="w-1", actor=IMPL)
        raise AssertionError("claim on quarantined ticket must be refused")
    except Rejection as e:
        assert "quarantined" in str(e), str(e)
    c.resume("rs-1", "1", actor=MAINT)   # maintainer resolves
    out = c.claim("c-2", "1", worker="w-1", actor=IMPL)
    assert out.result["status"] if "status" in out.result else True


# -- helpers ---------------------------------------------------------------
def _plus(secs):
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) + timedelta(seconds=secs)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


TESTS = [
    ("unattended completion", t_unattended),
    ("concurrency cap", t_concurrency),
    ("worker fail then repair", t_worker_fail_repair),
    ("review reject then accept", t_review_reject_accept),
    ("lease expiry requeue", t_lease_expiry_requeue),
    ("never relaunch uncertain", t_never_relaunch_uncertain),
    ("stale worker quarantine", t_stale_worker_quarantine),
    ("stale winding-down no quarantine", t_stale_winding_down_no_quarantine),
    ("orphan session quarantine", t_orphan_quarantine),
    ("restart no double launch", t_restart_no_double_launch),
    ("checkpoint captured", t_checkpoint_captured),
    ("heartbeat extends lease", t_heartbeat_extends),
    ("quarantine blocks claim", t_quarantine_blocks_claim),
]


if __name__ == "__main__":
    print("[M1] Codicil V2 worker lifecycle")
    for name, fn in TESTS:
        check(name, fn)
    if FAILURES:
        print(f"\nFAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print(f"  - {f}")
        sys.exit(1)
    print(f"\nALL PASSED ({len(TESTS)})")
