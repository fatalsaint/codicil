#!/usr/bin/env python3
"""Cancelled tickets and pending window waits must not strand work (#280, #281).

#280: objectives.discover() auto-links every objective-tagged ticket and
_progress() counted every non-done status, cancelled included, as
outstanding. A cancelled/superseded ticket therefore kept all_done=false
and blocked_reason="linked tickets are not done" forever, with no
supported untag path (cancel is terminal). Cancelled linked tickets are
retired: excluded from outstanding/remaining/all_done accounting and from
acceptance-gate deps (a cancelled dep can never satisfy deps_done), but
retained in linked history and the scope digest, so cancelling does not
invalidate an accepted gate at the same scope.

#281: an implementer idle after CPU work while holding a durable
window.enqueue place for its required device workload was auto-submitted
by idle finalization; submit released the lease and silently dropped the
queue place, sending the ticket to review without the device evidence it
was waiting to produce. Idle finalization now pauses while a current
lease/session/epoch window-wait place is pending (lease kept, heartbeat
kept, idle clock restarted like a planned outage), and ticket.submit
refuses while such a place exists, exactly as it already refuses while a
window is open. The explicit exits remain window acquire, window cancel,
attempt-fail, and lease expiry.

Run: python3 tests/test_cancelled_objective_and_window_wait_280_281.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import objectives as obj_mod  # noqa: E402
from codic.controller import Controller, Rejection, _fmt, _parse  # noqa: E402
from codic.fs import now_utc  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet import agent_worker  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
FAILURES: list[str] = []

CAP = """
[pool]
global = 6
[providers.p]
available = true
quota = "available"
[models.i]
family = "i"
provider = "p"
cost = "free"
[models.r]
family = "r"
provider = "p"
cost = "free"
[models.a]
family = "a"
provider = "p"
cost = "free"
[models.g]
family = "g"
provider = "p"
cost = "free"
[roles.implementer]
models = ["i"]
[roles.reviewer]
models = ["r"]
independent_of = ["implementer"]
[roles.approver]
models = ["a"]
independent_of = ["implementer", "reviewer"]
[roles.integrator]
models = ["g"]
"""

MILESTONE = """
[[objective]]
id = "m1"
title = "Milestone one"
tickets = ["T1"]
kind = "milestone"
acceptance = ["true"]
role = "integrator"
"""

UNGATED = """
[[objective]]
id = "m1"
title = "Milestone one"
tickets = ["T1"]
kind = "milestone"
role = "integrator"
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-280281-"))
    try:
        fn(tmp)
        print(f"  ok  {name}")
    except AssertionError as e:
        FAILURES.append(f"{name}: {e}")
        print(f"  FAIL {name}: {e}")
    except Exception as e:  # noqa: BLE001
        FAILURES.append(f"{name}: unexpected {type(e).__name__}: {e}")
        print(f"  FAIL {name}: unexpected {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def project(tmp: Path, objectives: str) -> Codic:
    f = Codic(tmp / ".codic")
    f.ensure()
    f.repo.mkdir(parents=True, exist_ok=True)
    (f.repo / "product.py").write_text("print('ok')\n")
    (f.repo / "SPEC.md").write_text("# Spec\n")
    git(f.repo, "init", "-q")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "seed")
    f.capacity_path.write_text(CAP)
    f.policy_path.write_text('[amendment]\nauto = "all"\nscope_files = ["*"]\n')
    f.objectives_path.write_text(objectives)
    return f


def prog(f: Codic, c: Controller, oid: str = "m1") -> dict:
    return next(p for p in obj_mod.report(
        c.state(), obj_mod.load(f.objectives_path)) if p["id"] == oid)


def add(c: Controller, tid, objective="m1"):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance="true", files=["product.py"],
                 deps=[], priority=0, actor=MAINT, objective=objective)


def full_cycle(c: Controller, tid):
    commit = f"c-{tid}"
    cl = c.claim(f"c-{tid}", tid, worker="w1", actor=IMPL, session=f"w-{tid}")
    ep = cl.result["lease_epoch"]
    c.submit(f"s-{tid}", tid, worker="w1", lease_epoch=ep, commit=commit,
             evidence=f"ev-{tid}", actor=IMPL)
    c.verdict(f"v-{tid}", tid, reviewer="r1", decision="accept", findings=[],
              review_of=commit, model_id="r", actor=MAINT)
    c.approve(f"a-{tid}", tid, approver="a1", decision="accept", findings=[],
              review_of=commit, model_id="a", actor=MAINT)
    c.merge_start(f"ms-{tid}", tid, actor=MAINT)
    c.merge_complete(f"mc-{tid}", tid, merge_commit=commit, actor=MAINT)


# -- #280 -------------------------------------------------------------------

def t_cancelled_ticket_retired_from_progress(tmp):
    f = project(tmp, MILESTONE)
    c = Controller(f)
    add(c, "T1")
    add(c, "T2")                      # auto-linked via objective tag
    full_cycle(c, "T1")
    obj = obj_mod.load(f.objectives_path)[0]
    digest_before = obj_mod.scope_digest(c.state(), obj)
    c.cancel("cancel-T2", "T2", reason="superseded by T1", actor=MAINT)
    p = prog(f, c)
    assert p["all_done"] is True and p["ready"] is True, p
    assert p["outstanding"] == [], p
    assert p["remaining"] == 0 and p["total"] == 1, p
    assert p["done"] == ["T1"], p
    assert p["cancelled"] == ["T2"], p
    assert p["blocked_reason"] == "", p
    # history/digest retention: cancelling does not change the scope, so
    # an accepted gate at this scope stays accepted (no invalidation churn)
    assert obj_mod.scope_digest(c.state(), obj) == digest_before
    # derived state survives a restart identically
    p2 = prog(f, Controller(f))
    assert p2["all_done"] is True and p2["cancelled"] == ["T2"], p2


def t_live_ticket_still_blocks(tmp):
    f = project(tmp, MILESTONE)
    c = Controller(f)
    add(c, "T1")
    add(c, "T2")
    full_cycle(c, "T1")
    p = prog(f, c)
    assert p["all_done"] is False and p["ready"] is False, p
    assert p["outstanding"] == ["T2"] and p["remaining"] == 1, p
    assert p["cancelled"] == [], p


def t_gate_candidate_deps_exclude_cancelled(tmp):
    f = project(tmp, MILESTONE)
    c = Controller(f)
    add(c, "T1")
    add(c, "T2")
    full_cycle(c, "T1")
    c.cancel("cancel-T2", "T2", reason="retired", actor=MAINT)
    obj = obj_mod.load(f.objectives_path)[0]
    cand = obj_mod.gate_candidate(c.state(), obj, prog(f, c))
    assert cand is not None, "ready gated objective must offer a gate"
    assert cand["deps"] == ["T1"], cand
    # and the gate is claimable: its deps are integrated
    from codic import model
    assert model.deps_satisfied(c.state(), cand["deps"])


def t_cancelled_only_objective(tmp):
    f = project(tmp, UNGATED)
    c = Controller(f)
    add(c, "T1")
    c.cancel("cancel-T1", "T1", reason="retired before start", actor=MAINT)
    p = prog(f, c)
    assert p["cancelled"] == ["T1"], p
    assert p["outstanding"] == [], p
    # an ungated objective whose live work is entirely retired does not
    # strand on a ticket that can never run; it is vacuously complete
    # exactly like a zero-ticket project objective
    assert p["all_done"] is True, p


# -- #281 rig ---------------------------------------------------------------

WCAP = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[models.cheap]
family = "c"
provider = "p"
cost = "free"
agent_model = "local/pinned"
[roles.implementer]
models = ["cheap"]
[resources.gpu0]
exclusive = true
[harness]
backend = "mock"
device_resource = "gpu0"
"""


class FakeAgents:
    def __init__(self):
        self.statuses = {"impl-a1-a1": "idle"}
        self.stopped = []

    def start(self, *a, **k):
        pass

    def status(self, name):
        return self.statuses.get(name, "gone")

    def live(self, name):
        return self.statuses.get(name) not in (None, "gone")

    def prompt(self, name, text):
        pass

    def press_enter(self, name):
        pass

    def stop(self, name):
        self.stopped.append(name)
        self.statuses[name] = "gone"


class FakeBackend:
    name = "herdr"

    def __init__(self, agents):
        self.agents = agents

    def available(self):
        return True

    def list_sessions(self):
        return [n for n, s in self.agents.statuses.items() if s != "gone"]

    def live(self, name):
        return self.agents.live(name)

    def terminate(self, name):
        self.agents.stop(name)


def past(seconds=300):
    return _fmt(_parse(now_utc()) - timedelta(seconds=seconds))


def window_rig(tmp: Path):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(WCAP)
    c = Controller(f)
    agents = FakeAgents()
    r = Runner(c, FakeBackend(agents), cwd=str(tmp / "repo"),
               bin_path=str(REPO / "bin" / "codic"))
    c.add_ticket("add-A", "A", title="device ticket", role="implementer",
                 question="Q?", acceptance="device evidence present",
                 files=[], deps=[], actor=MAINT, requires_device=True)
    out = c.claim("cl-A", "A", worker="w-a", actor=IMPL, session="impl-a1-a1")
    epoch = out.result["lease_epoch"]
    c.window_enqueue("enq-A", "A", resource="gpu0", worker="w-a",
                     lease_epoch=epoch, actor=IMPL)
    r.intents.record("launch-A-1", kind="worker", ticket="A",
                     session="impl-a1-a1", cmd=[], cwd=str(tmp / "clone"),
                     env={"model": "cheap", "commit": "", "worker": "w-a"},
                     lease_epoch=epoch)
    return f, c, r, agents, epoch


def queue_of(c: Controller):
    q = c.state().resource_ledger["gpu0"].get("window_queue") or []
    return [(x["ticket"], x["session"], x["epoch"]) for x in q]


def t_submit_refused_while_window_wait_pending(tmp):
    f, c, r, agents, epoch = window_rig(tmp)
    assert queue_of(c) == [("A", "impl-a1-a1", epoch)]
    try:
        c.submit("s-A", "A", worker="w-a", lease_epoch=epoch, commit="ca",
                 evidence="cpu-only", actor=IMPL)
        raise AssertionError("submit must refuse while a window wait is pending")
    except Rejection as e:
        assert "window" in str(e) and "gpu0" in str(e), e
    t = c.state().get("A")
    assert t.status == "implementing" and t.leased_to == "w-a", t.status
    assert queue_of(c) == [("A", "impl-a1-a1", epoch)], \
        "the queue place and lease survive the refused submit"
    # explicit cancel of the wait is the supported exit; then submit lands
    c.window_dequeue("deq-A", "A", resource="gpu0", worker="w-a",
                     lease_epoch=epoch, actor=IMPL, reason="lane not needed")
    assert queue_of(c) == []
    c.submit("s-A2", "A", worker="w-a", lease_epoch=epoch, commit="ca",
             evidence="cpu-only", actor=IMPL)
    assert c.state().get("A").status == "review_ready"


def t_idle_finalize_defers_while_window_wait_pending(tmp):
    f, c, r, agents, epoch = window_rig(tmp)
    seen = []
    real = agent_worker.finalize_implement

    def fake(root, repo, binp, tid, ep, worker, model, clone, base="main",
             sub_gates=None, gate_timeout=300, **kw):
        seen.append((tid, ep, worker, model))
        c.submit(f"su-{tid}", tid, worker=worker, lease_epoch=ep,
                 commit="ca", evidence="e1", actor=IMPL)
        return 0, ""

    agent_worker.finalize_implement = fake
    try:
        r._lc_write("impl-a1-a1", {"idle_since": past(300), "worked": 1})
        r._finalize_agents()
        r._finalize_agents()
    finally:
        agent_worker.finalize_implement = real
    assert seen == [], f"idle finalization must defer behind the wait: {seen}"
    t = c.state().get("A")
    assert t.status == "implementing" and t.leased_to == "w-a", t.status
    assert queue_of(c) == [("A", "impl-a1-a1", epoch)]
    assert agents.stopped == [], "the waiting worker must not be stopped"
    # cancel the wait: the next idle finalize proceeds normally
    c.window_dequeue("deq-A", "A", resource="gpu0", worker="w-a",
                     lease_epoch=epoch, actor=IMPL, reason="giving up lane")
    agent_worker.finalize_implement = fake
    try:
        r._lc_write("impl-a1-a1", {"idle_since": past(300), "worked": 1})
        r._finalize_agents()
    finally:
        agent_worker.finalize_implement = real
    # the intent loop finalizes once; the pointerless-claim sweep may
    # repeat the (deduped) submission in the same pass, as it already did
    # before #281 - what matters is that finalization proceeds at all
    assert seen and seen[0] == ("A", epoch, "w-a", "cheap"), seen
    assert c.state().get("A").status == "review_ready"


if __name__ == "__main__":
    for fn in [
        t_cancelled_ticket_retired_from_progress,
        t_live_ticket_still_blocks,
        t_gate_candidate_deps_exclude_cancelled,
        t_cancelled_only_objective,
        t_submit_refused_while_window_wait_pending,
        t_idle_finalize_defers_while_window_wait_pending,
    ]:
        check(fn.__name__, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
