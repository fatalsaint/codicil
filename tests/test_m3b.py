#!/usr/bin/env python3
"""M3b generic external-resource proof.

Run: python3 tests/test_m3b.py

Resource mechanics live in Codicil, not agent scripts. GPU / service / device
appear only as capacity.toml fixtures; nothing here is GPU- or provider-aware.
Asserts: exclusive and capacity-limited resources, atomic reservation with a
dependency closure, drain/admission suspension, pre-exec hooks gating readiness
via a detached bounded supervisor, release ONLY after verified restoration,
fencing while draining, independent recovery deadlines, hook-failure and
uncertain-state quarantine, and continued scheduling of unrelated work.
"""
from __future__ import annotations

import shutil
import sys
import tempfile
import time
from datetime import timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic_fleet.backend import MockBackend  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.reconciler import reconcile  # noqa: E402
from codic.resources import in_use  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402
from codic_fleet.supervisor import Supervisor  # noqa: E402
from codic.fs import now_utc  # noqa: E402
from codic.controller import _fmt, _parse  # noqa: E402
from codic_fleet import install as fleet_install  # noqa: E402
import json  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
SUP = {"role": "supervisor", "id": "test"}

CAP = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[models.m]
family = "f"
provider = "p"
[models.mr]
family = "r"
provider = "p"
[models.ma]
family = "a"
provider = "p"
[roles.implementer]
models = ["m"]
resources = ["gpu0"]
[roles.other]
models = ["m"]
[roles.reviewer]
models = ["mr"]
independent_of = ["implementer"]
[roles.approver]
models = ["ma"]
independent_of = ["implementer", "reviewer"]

[resources.gpu0]
exclusive = true
[resources.gpu1]
capacity = 2
[resources.svc]
capacity = 1
depends_on = ["gpu0"]
[resources.needy]
exclusive = true
recovery_deadline_secs = 30
[resources.needy.hooks]
pre_exec = ["true"]
restore = ["true"]
health = ["true"]
[resources.bad]
exclusive = true
[resources.bad.hooks]
pre_exec = ["false"]
[resources.slow]
exclusive = true
recovery_deadline_secs = 1
[resources.slow.hooks]
pre_exec = ["sleep 30"]
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-m3b-"))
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


def ctl(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    return f, fleet_install(Controller(f))


def add(c, tid, role="implementer"):
    # #259: distinct scopes - concurrent claims over one shared path are
    # now refused by claim-time arbitration, and nothing here tests that.
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role=role, question="Q?",
                 acceptance="true", files=[f"{tid}.py"], deps=[], priority=0, actor=MAINT)


def claim(c, tid, resources, attempt=1):
    return c.claim(f"c-{tid}-{attempt}", tid, worker=f"w-{tid}", actor=IMPL,
                   session=f"w-{tid}-a{attempt}", resources=resources)


def phase(c, name):
    return c.state().resource_ledger.get(name, {}).get("phase")


def settle(sup, session, timeout=5.0):
    """Wait for a detached supervisor to write its result (or die)."""
    end = time.time() + timeout
    while time.time() < end:
        if sup.result(session) is not None or not sup.live(session):
            return
        time.sleep(0.02)


# -- exclusivity / capacity ------------------------------------------------
def t_exclusive(tmp):
    f, c = ctl(tmp)
    add(c, "1"); add(c, "2")
    claim(c, "1", ["gpu0"])
    try:
        claim(c, "2", ["gpu0"])
        raise AssertionError("exclusive resource must not double-book")
    except Rejection as e:
        assert "gpu0" in str(e), str(e)


def t_capacity_limited(tmp):
    f, c = ctl(tmp)
    for i in ("1", "2", "3"):
        add(c, i)
    claim(c, "1", ["gpu1"])
    claim(c, "2", ["gpu1"])
    try:
        claim(c, "3", ["gpu1"])
        raise AssertionError("capacity-2 resource must refuse a third holder")
    except Rejection as e:
        assert "capacity 2" in str(e), str(e)


def t_atomic_dependency(tmp):
    f, c = ctl(tmp)
    add(c, "1"); add(c, "2")
    claim(c, "1", ["gpu0"])                 # holds the dependency
    # svc depends on gpu0; reserving svc must fail atomically, holding nothing
    try:
        claim(c, "2", ["svc"])
        raise AssertionError("svc depends on the full gpu0")
    except Rejection as e:
        assert "gpu0" in str(e), str(e)
    assert in_use(c.state().resource_ledger, "svc") == 0, "partial reservation leaked"


# -- drain / admission suspension -----------------------------------------
def t_drain_suspends_admission(tmp):
    f, c = ctl(tmp)
    add(c, "1"); add(c, "2")
    c.resource_drain("d", "gpu0", actor=MAINT)
    try:
        claim(c, "1", ["gpu0"])
        raise AssertionError("drained resource must refuse new admission")
    except Rejection as e:
        assert "drained" in str(e), str(e)
    # unrelated work (needs gpu1) still admits
    assert claim(c, "2", ["gpu1"]).result["resources"]


# -- pre-exec hooks gate readiness ----------------------------------------
def t_preexec_gates_ready(tmp):
    f, c = ctl(tmp)
    sup = Supervisor(f.state / "supervisors")
    add(c, "1")
    claim(c, "1", ["needy"])
    assert phase(c, "needy") == "free"
    c.resource_acquire("a", "needy", session="sup-needy-acq",
                       deadline=_fmt(_parse(now_utc()) + timedelta(seconds=30)),
                       actor=SUP)
    assert phase(c, "needy") == "acquiring"
    sup.launch("sup-needy-acq", ["true"], timeout=10)
    settle(sup, "sup-needy-acq")
    reconcile(c, MockBackend(f.sessions_dir), supervisor=sup)
    assert phase(c, "needy") == "ready", phase(c, "needy")


# -- release only after verified restoration ------------------------------
def t_release_after_verified_restore(tmp):
    f, c = ctl(tmp)
    sup = Supervisor(f.state / "supervisors")
    add(c, "1")
    cl = claim(c, "1", ["needy"])
    c.resource_acquire("a", "needy", session="sup-acq",
                       deadline=_fmt(_parse(now_utc()) + timedelta(seconds=30)),
                       actor=SUP)
    sup.launch("sup-acq", ["true"], timeout=10)
    settle(sup, "sup-acq")
    reconcile(c, MockBackend(f.sessions_dir), supervisor=sup)
    assert phase(c, "needy") == "ready"
    # worker completes: the resource must DRAIN (still held/fenced), not free
    c.submit("s", "1", worker="w-1", lease_epoch=cl.result["lease_epoch"],
             commit="c1", evidence="e", actor=IMPL)
    assert phase(c, "needy") == "draining", phase(c, "needy")
    assert in_use(c.state().resource_ledger, "needy") == 1, "capacity must stay held"
    # fenced: no new admission while draining
    add(c, "2")
    try:
        claim(c, "2", ["needy"])
        raise AssertionError("draining resource must be fenced")
    except Rejection as e:
        assert "draining" in str(e), str(e)
    # restoration + health verified -> only now does it free
    c.resource_restore("r", "needy", session="sup-rel",
                       deadline=_fmt(_parse(now_utc()) + timedelta(seconds=30)),
                       actor=SUP)
    sup.launch("sup-rel", ["true", "true"], timeout=10)
    settle(sup, "sup-rel")
    reconcile(c, MockBackend(f.sessions_dir), supervisor=sup)
    assert phase(c, "needy") == "free", phase(c, "needy")
    assert in_use(c.state().resource_ledger, "needy") == 0


# -- hook failure and uncertain state quarantine --------------------------
def t_hook_failure_quarantine(tmp):
    f, c = ctl(tmp)
    sup = Supervisor(f.state / "supervisors")
    add(c, "1")
    claim(c, "1", ["bad"])
    c.resource_acquire("a", "bad", session="sup-bad",
                       deadline=_fmt(_parse(now_utc()) + timedelta(seconds=30)),
                       actor=SUP)
    sup.launch("sup-bad", ["false"], timeout=10)
    settle(sup, "sup-bad")
    reconcile(c, MockBackend(f.sessions_dir), supervisor=sup)
    assert phase(c, "bad") == "quarantined", phase(c, "bad")
    add(c, "2")
    try:
        claim(c, "2", ["bad"])
        raise AssertionError("quarantined resource must refuse admission")
    except Rejection as e:
        assert "quarantined" in str(e), str(e)


def t_recovery_deadline_quarantine(tmp):
    f, c = ctl(tmp)
    sup = Supervisor(f.state / "supervisors")
    add(c, "1")
    claim(c, "1", ["slow"])
    # deadline 1s in the past relative to the reconcile 'now'
    past = _fmt(_parse(now_utc()))
    c.resource_acquire("a", "slow", session="sup-slow", deadline=past, actor=SUP)
    sup.launch("sup-slow", ["sleep 30"], timeout=40)   # never finishes in time
    future = _fmt(_parse(now_utc()) + timedelta(seconds=10))
    reconcile(c, MockBackend(f.sessions_dir), supervisor=sup, now=future)
    assert phase(c, "slow") == "quarantined", phase(c, "slow")
    sup.terminate("sup-slow")


# -- continued scheduling of unrelated work (runner) ----------------------
def t_unrelated_work_continues(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    c = fleet_install(Controller(f))
    add(c, "1")                                  # implementer, needs the drained gpu0
    add(c, "2", role="other")                    # needs nothing
    c.resource_drain("d", "gpu0", actor=MAINT)
    ctrl = tmp / "control.json"
    ctrl.write_text(json.dumps({"worker": {"*": "submit"}, "review": {"*": "accept"},
                                "approver": {"*": "accept"}}))
    r = Runner(c, MockBackend(f.sessions_dir), control=str(ctrl), cwd=str(f.root),
               max_workers=4, bin_path=str(REPO / "bin" / "codic"))
    for _ in range(200):
        r.tick()
        st = c.state()
        if st.tickets["2"].status == "done":
            break
        time.sleep(0.02)
    st = c.state()
    assert st.tickets["2"].status == "done", st.tickets["2"].status
    # ticket 1 needs the drained gpu0, so it stays unclaimed while 2 finishes
    assert st.tickets["1"].status == "proposed", st.tickets["1"].status


if __name__ == "__main__":
    for name, fn in [
        ("exclusive resource", t_exclusive),
        ("capacity-limited resource", t_capacity_limited),
        ("atomic dependency reservation", t_atomic_dependency),
        ("drain suspends admission", t_drain_suspends_admission),
        ("pre-exec gates readiness", t_preexec_gates_ready),
        ("release after verified restoration", t_release_after_verified_restore),
        ("hook failure quarantine", t_hook_failure_quarantine),
        ("recovery deadline quarantine", t_recovery_deadline_quarantine),
        ("unrelated work continues", t_unrelated_work_continues),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print(f"  - {f}")
        sys.exit(1)
    print("ALL PASSED")
