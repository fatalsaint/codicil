#!/usr/bin/env python3
"""#227: quarantine fences the lease; resume lifted only the FENCE. A resumed
ticket stayed `implementing` with lease=None forever (T16 ~5h, T49 ~2.5h):
_fence refused every heartbeat/submit/fail of the still-live pane, the
liveness sweep could not expire a lease that was already None under a live
session, committed work orphaned silently, and the device lane stayed
`ready in_use=1` behind the zombie (T49 gpu0: 6.5h).

Fix: `ticket.lease_reclaim` re-attaches the CURRENT attempt's lease (pinned
to same epoch + the ticket's own pane session, unfenced, lease-less); the
runner heartbeat renewal and the protocol-fail path self-heal through it
instead of refusing forever; a revived lease submits, and the verified
window close releases the lane atomically (existing _release drain).

Run: python3 tests/test_zombie_lease_227.py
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

from codic_fleet.backend import MockBackend  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic_fleet.intents import Intents  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.reconciler import reconcile  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402
from codic_fleet import install as fleet_install  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
BIN = str(REPO / "bin" / "codic")

SERVICE = r"""#!/bin/bash
dir="$(dirname "$0")"
state="$dir/state"
marker="$dir/window.open"
case "$1" in
  pre) printf 'down\n' > "$state"; : > "$marker";;
  restore) printf 'up\n' > "$state"; rm -f "$marker";;
  health) [ "$(cat "$state" 2>/dev/null)" = "up" ] && [ ! -e "$marker" ];;
  *) exit 2;;
esac
"""

BASE_CAP = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[providers.local]
available = true
quota = "available"
[models.m]
family = "f"
provider = "p"
cost = "free"
agent_model = "m"
agent = "omp"
[models.u]
family = "u"
provider = "local"
cost = "free"
agent_model = "u"
agent = "omp"
[roles.implementer]
models = ["m"]
[roles.reviewer]
models = ["u"]
[roles.approver]
models = ["u"]
[policy]
strict_family_separation = false
{resources}
[integration]
branch = "main"
[harness]
backend = "mock"
[coding_agent]
default = "omp"
[coding_agents.omp]
launch = "omp"
model_flag = "--model"
herdr_kind = "omp"
"""

GPU_BLOCK = """
[resources.gpu]
exclusive = true
recovery_deadline_secs = 30
[resources.gpu.hooks]
pre_exec = ["bash {svc} pre"]
restore = ["bash {svc} restore"]
health = ["bash {svc} health"]
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-227-"))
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


def git(repo: Path, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True,
                   capture_output=True, text=True)


def setup(tmp: Path, gpu: bool = False):
    repo = tmp / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("seed\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "seed")
    svc = tmp / "service.sh"
    svc.write_text(SERVICE)
    svc.chmod(0o755)
    f = Codic(repo / ".codic")
    f.ensure()
    block = GPU_BLOCK.replace("{svc}", str(svc)) if gpu else ""
    f.capacity_path.write_text(
        BASE_CAP.replace("{resources}", block).replace("{svc}", str(svc)))
    return f, fleet_install(Controller(f)), svc


def add(c, tid, *, resources=None, files=None):
    return c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                        question=f"Q{tid}?", acceptance="true",
                        files=[] if files is None else files, deps=[],
                        priority=0, actor=MAINT, resources=resources or [])


def claim(c, tid, session):
    return c.claim(f"c-{tid}", tid, worker=f"w-{tid}", actor=IMPL,
                   session=session)


def zombie(c, tid):
    """Exact victim shape (ninox 5084+5133 / 5127+5134): quarantine fences
    the lease, ops resume lifts only the fence."""
    c.quarantine(f"q-{tid}", tid, reason="mid-window fence", actor=MAINT)
    c.resume(f"r-{tid}", tid, actor=MAINT)


def worker_intent(f, tid="1", session="impl-1-a1", *, pending=False):
    env = {"worker": f"w-{tid}", "model": "m", "commit": "c1"}
    if pending:
        env["pending_resource"] = "1"
    Intents(f.intents_dir).record(
        f"launch-{tid}-1", kind="worker", ticket=tid, session=session,
        cmd=[sys.executable, BIN, "worker"], cwd=str(f.root), env=env,
        lease_epoch=1)


def control(tmp: Path) -> str:
    p = tmp / "control.json"
    p.write_text(json.dumps({"worker": {"*": "submit"},
                             "review": {"*": "accept"},
                             "approver": {"*": "accept"}}))
    return str(p)


class FakeAgents:
    """Minimal native-agents facade: only lifecycle truth matters."""

    def __init__(self, **statuses):
        self.statuses = statuses

    def status(self, name):
        return self.statuses.get(name, "gone")

    def live(self, name):
        return self.statuses.get(name, "gone") != "gone"

    def stop(self, name):
        pass

    def start(self, *a, **kw):
        return True

    def prompt(self, name, text, **kw):
        return True


class HerdrishBackend(MockBackend):
    """Mock process backend that classifies as the native (herdr) harness
    so Runner wires its native finalize path against the fake agents."""
    name = "herdr"

    def __init__(self, sessions_dir, agents):
        super().__init__(sessions_dir)
        self.agents = agents


# -- (a) controller seam: reclaim re-attaches, guards reject everything else --

def t_controller_reclaim_mechanism(tmp):
    f, c, svc = setup(tmp)
    add(c, "1", files=["a.py"])
    claim(c, "1", "impl-1-a1")
    c.quarantine("q-1", "1", reason="fence", actor=MAINT)
    try:  # fenced: must not reclaim through the fence
        c.lease_reclaim("rc-0", "1", worker="w-1", lease_epoch=1,
                        session="impl-1-a1", actor=MAINT)
        raise AssertionError("reclaim accepted while fenced")
    except Rejection:
        pass
    c.resume("r-1", "1", actor=MAINT)
    t = c.state().get("1")
    assert t.status == "implementing" and t.leased_to is None \
        and not t.held and not t.quarantined, \
        "zombie shape expected after resume (pre-existing #136 semantics)"
    try:  # the zombie itself: heartbeat still fence-refused
        c.heartbeat("hb-0", "1", worker="w-1", lease_epoch=1, actor=MAINT)
        raise AssertionError("heartbeat accepted on a zombie lease")
    except Rejection:
        pass
    try:  # a pane that is not the journal's assignment must not attach
        c.lease_reclaim("rc-bad-session", "1", worker="w-1", lease_epoch=1,
                        session="impl-1-a2", actor=MAINT)
        raise AssertionError("reclaim accepted with wrong session")
    except Rejection:
        pass
    try:  # a stale epoch must not resurrect a superseded attempt
        c.lease_reclaim("rc-bad-epoch", "1", worker="w-1", lease_epoch=0,
                        session="impl-1-a1", actor=MAINT)
        raise AssertionError("reclaim accepted with stale epoch")
    except Rejection:
        pass
    c.lease_reclaim("rc-3", "1", worker="w-1", lease_epoch=1,
                    session="impl-1-a1", actor=MAINT)
    t = c.state().get("1")
    assert t.leased_to == "w-1", t.leased_to
    assert t.lease_deadline, "reclaim must re-arm the lease deadline"
    c.heartbeat("hb-1", "1", worker="w-1", lease_epoch=1, actor=MAINT)
    assert c.state().get("1").lease_deadline >= t.lease_deadline
    try:  # already leased again: a second reclaim must not double-attach
        c.lease_reclaim("rc-4", "1", worker="w-1", lease_epoch=1,
                        session="impl-1-a1", actor=MAINT)
        raise AssertionError("second reclaim accepted")
    except Rejection:
        pass


# -- (b) runner seam: a live pane's refused heartbeat re-attaches itself -----

def t_heartbeat_reclaims_zombie(tmp):
    f, c, svc = setup(tmp)
    add(c, "1", files=["a.py"])
    claim(c, "1", "impl-1-a1")
    worker_intent(f)
    zombie(c, "1")
    ag = FakeAgents(**{"impl-1-a1": "idle"})
    r = Runner(c, HerdrishBackend(f.sessions_dir, ag),
               control=control(tmp), cwd=str(f.root), bin_path=BIN)
    r._finalize_agents()
    t = c.state().get("1")
    assert t.leased_to == "w-1", \
        f"refused heartbeat must re-attach the current attempt: {t.leased_to}"


# -- (c) dead-pane zombie: the loss journals, the ticket re-dispatches ------

def t_dead_pane_zombie_self_recovers(tmp):
    f, c, svc = setup(tmp)
    add(c, "1", files=["a.py"])
    claim(c, "1", "impl-1-a1")
    worker_intent(f)
    zombie(c, "1")
    ag = FakeAgents()  # no status -> gone
    r = Runner(c, HerdrishBackend(f.sessions_dir, ag),
               control=control(tmp), cwd=str(f.root), bin_path=BIN)
    # the bounded chain: dead pane (2 passes) -> #159 corrective turn ->
    # dead corrective pane (2 passes) -> protocol fail on correct=1 ->
    # reclaim + attempt_fail lands. (Before the corrective turn exists, the
    # second pass alone must fence a zombie with nothing to ask for.)
    for _ in range(12):
        r._finalize_agents()
        if c.state().get("1").status == "proposed":
            break
    t = c.state().get("1")
    assert t.status == "proposed", \
        f"dead-pane zombie must self-recover, stuck {t.status}"
    assert not r.intents.by_session(), "retired intents must be gone"


# -- (d) end to end: reclaimed lease submits, lane drains, marker lowers ----

def t_lane_drains_after_reclaim(tmp):
    f, c, svc = setup(tmp, gpu=True)
    add(c, "1", resources=["gpu"], files=["a.py"])
    claim(c, "1", "impl-1-a1")
    worker_intent(f, pending=True)
    r = Runner(c, MockBackend(f.sessions_dir), control=control(tmp),
               cwd=str(f.root), bin_path=BIN)
    marker = tmp / "window.open"
    r._resources()
    led = c.state().resource_ledger["gpu"]
    for _ in range(150):
        if led["phase"] == "ready":
            break
        reconcile(c, r.backend, supervisor=r.sup)
        led = c.state().resource_ledger["gpu"]
        time.sleep(0.02)
    assert led["phase"] == "ready" and marker.exists(), led
    # fence + resume + zombie... then the pane's lease is re-attached
    zombie(c, "1")
    c.lease_reclaim("rc-1", "1", worker="w-1", lease_epoch=1,
                    session="impl-1-a1", actor=MAINT)
    c.submit("sub-1", "1", worker="w-1", lease_epoch=1, commit="c1",
             evidence="e1", actor=IMPL)
    assert c.state().get("1").status == "review_ready"
    freed = False
    for _ in range(150):
        r.tick()
        led = c.state().resource_ledger["gpu"]
        if led["phase"] == "free":
            freed = True
            break
        time.sleep(0.02)
    assert freed, f"lane never drained after the revived submit: {led}"
    assert not led["holders"], led
    assert not marker.exists(), \
        "verified close must run restore/health and lower the device marker"


def main():
    tests = [
        ("controller lease_reclaim: re-attach + guards",
         t_controller_reclaim_mechanism),
        ("live pane's refused heartbeat re-attaches the lease",
         t_heartbeat_reclaims_zombie),
        ("dead-pane zombie self-recovers to proposed",
         t_dead_pane_zombie_self_recovers),
        ("revived lease submits; lane drains, marker lowers",
         t_lane_drains_after_reclaim),
    ]
    print("[zombie-lease-227]")
    for name, fn in tests:
        check(name, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        for fmsg in FAILURES:
            print(f"  - {fmsg}")
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
