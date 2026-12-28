#!/usr/bin/env python3
"""Fair scheduling for execution-scoped windows (#277).

Durable FIFO waiter queue: places are journalled in enqueue order, bound
to one lease generation, and die with it (cancel, attempt-fail,
quarantine, reconciler sweep). Polling never decides priority.

Fairness gate: when a window on a lane that declares `drains` closes while
assessment work depending on the drained provider is pending, the next
window open is refused for a bounded provider-recovery gap
(`window_fairness_secs`, default 900). Work with an alternative route and
work that needs the lane itself never count as displaced; at the cap the
lane proceeds, so device work cannot starve either.

Provider race: launch authorization re-checks drained state immediately
before starting an agent; a selection made against a tick-start snapshot
cannot launch against a provider drained since.

Runner order: pending reviews/approvals/integration dispatch before new
implementation claims under contention, aging-bounded after two deferrals.

Cooperative yield: a holder past the fairness horizon with displaced
backlog waiting gets one advisory (decision + lifecycle note), never a
forced preemption.

Run: python3 tests/test_fair_windows_277.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

import codic_fleet  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet import runner as runner_mod  # noqa: E402
from codic_fleet.reconciler import reconcile  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "t"}
IMPL = {"role": "implementer", "id": "t"}
BIN = str(REPO / "bin" / "codic")
FAILURES: list[str] = []


class FakeBackend:
    name = "herdr"

    def __init__(self):
        self.launched: list[str] = []
        self.terminated: list[str] = []

    def available(self):
        return True

    def list_sessions(self):
        return []

    def live(self, name):
        return name in self.launched

    def terminate(self, name):
        self.terminated.append(name)
        if name in self.launched:
            self.launched.remove(name)

    def launch(self, session, cmd, cwd, env):
        self.launched.append(session)


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-fair277-"))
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


def rig(tmp: Path, *, fairness=900, reviewer_models='"qwen"',
        implementer_models='"free"', restore_hook=False, pool=8):
    restore = tmp / "restore.py"
    restore.write_text(
        "import os,sys\n"
        f"if os.path.exists(r'{tmp}/fail.flag'): sys.exit(1)\n")
    cap = f"""
[pool]
global = {pool}
[providers.p]
available = true
quota = "available"
[providers.qrv]
available = true
quota = "available"
depends_on = ["svc"]
[models.free]
family = "f"
provider = "p"
cost = "free"
agent_model = "local/pinned"
[models.qwen]
family = "q"
provider = "qrv"
cost = "free"
agent_model = "qwen/medium"
[roles.implementer]
models = [{implementer_models}]
[roles.reviewer]
models = [{reviewer_models}]
[roles.approver]
models = [{reviewer_models}]
[roles.integrator]
models = [{reviewer_models}]
[integration]
branch = "main"
gates = []
timeout_secs = 30
[qualification]
required = false

[harness]
device_resource = "gpu0"
lease_ttl_secs = 3600

[resources.svc]
[resources.gpu0]
exclusive = true
window_scoped = true
drains = ["svc"]
window_fairness_secs = {fairness}
recovery_deadline_secs = 30
"""
    if restore_hook:
        cap += "[resources.gpu0.hooks]\n"
        cap += f'restore = ["{sys.executable} {restore}"]\n'
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(cap)
    f.repo.mkdir(parents=True, exist_ok=True)
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    codic_fleet.install(c)
    be = FakeBackend()
    r = Runner(c, be, cwd=str(f.repo), bin_path=BIN)
    return f, c, r, be


def dev_claim(c, tid):
    c.add_ticket(f"add-{tid}", tid, title=tid, role="implementer",
                 question="Q?", acceptance="true", files=[f"{tid}.py"],
                 deps=[], requires_device=True, actor=MAINT)
    out = c.claim(f"cl-{tid}", tid, worker=f"w-{tid}", session=f"w-{tid}",
                  actor=IMPL)
    return out.result["lease_epoch"]


def open_w(c, tid, ep, n=0):
    return c.window_open(f"wo-{tid}-{ep}-{n}", tid, resource="gpu0",
                         worker=f"w-{tid}", lease_epoch=ep, actor=IMPL)


def close_w(c, tid, ep, n=0):
    return c.window_close(f"wc-{tid}-{ep}-{n}", tid, resource="gpu0",
                          worker=f"w-{tid}", lease_epoch=ep, actor=IMPL)


def enqueue(c, tid, ep):
    return c.window_enqueue(f"enq-{tid}-{ep}", tid, resource="gpu0",
                            worker=f"w-{tid}", lease_epoch=ep, actor=IMPL)


def queue(c, res="gpu0"):
    return c.state().resource_ledger[res].get("window_queue") or []


def phase(c, res="gpu0"):
    return c.state().resource_ledger.get(res, {}).get("phase")


def settle(c, r, want, res="gpu0", seconds=30.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        r._resources()
        reconcile(c, FakeBackend(), supervisor=r.sup)
        if phase(c, res) == want:
            return want
        time.sleep(0.05)
    return phase(c, res)


def refused(fn):
    try:
        fn()
    except Rejection as e:
        return str(e)
    raise AssertionError("expected Rejection, call succeeded")


def submit_ticket(c, tid, commit="c1", requires_device=False):
    c.add_ticket(f"add-{tid}", tid, title=tid, role="implementer",
                 question="Q?", acceptance="true", files=[f"{tid}.py"],
                 deps=[], requires_device=requires_device, actor=MAINT)
    ep = c.claim(f"cl-{tid}", tid, worker=f"w-{tid}", session=f"w-{tid}",
                 actor=IMPL).result["lease_epoch"]
    c.submit(f"s-{tid}", tid, worker=f"w-{tid}", lease_epoch=ep,
             commit=commit, evidence="ev", actor=IMPL)
    return ep


def window_and_backlog(c, holder="TD", backlog="TR"):
    """Holder opens the lane (draining svc); backlog ticket goes
    review_ready during the window. Returns (holder_ep, backlog_ep)."""
    hep = dev_claim(c, holder)
    open_w(c, holder, hep)
    bep = submit_ticket(c, backlog)
    return hep, bep


# -- durable FIFO queue ------------------------------------------------------
def t_queue_fifo_and_head_only(tmp):
    f, c, r, be = rig(tmp)
    ep1 = dev_claim(c, "T1")
    open_w(c, "T1", ep1)
    ep2 = dev_claim(c, "T2")
    ep3 = dev_claim(c, "T3")
    assert enqueue(c, "T2", ep2).result["position"] == 1
    assert enqueue(c, "T3", ep3).result["position"] == 2
    assert [q["ticket"] for q in queue(c)] == ["T2", "T3"]
    msg = refused(lambda: open_w(c, "T3", ep3))
    assert "queued #2" in msg and "T2" in msg, msg
    close_w(c, "T1", ep1)
    msg = refused(lambda: open_w(c, "T3", ep3))
    assert "queued #2" in msg, msg
    open_w(c, "T2", ep2)
    assert [q["ticket"] for q in queue(c)] == ["T3"], \
        "opening consumes the head's place"
    close_w(c, "T2", ep2)
    open_w(c, "T3", ep3)
    assert queue(c) == []


def t_queue_order_survives_restart(tmp):
    f, c, r, be = rig(tmp)
    ep1 = dev_claim(c, "T1")
    open_w(c, "T1", ep1)
    ep2 = dev_claim(c, "T2")
    ep3 = dev_claim(c, "T3")
    enqueue(c, "T2", ep2)
    enqueue(c, "T3", ep3)
    c2 = Controller(f)   # fresh replay, as after a runner restart
    q2 = c2.state().resource_ledger["gpu0"]["window_queue"]
    assert [(q["ticket"], q["session"], q["epoch"]) for q in q2] == \
        [("T2", "w-T2", ep2), ("T3", "w-T3", ep3)], q2


def t_queue_places_die_with_lease(tmp):
    f, c, r, be = rig(tmp)
    ep1 = dev_claim(c, "T1")
    open_w(c, "T1", ep1)
    ep2 = dev_claim(c, "T2")
    enqueue(c, "T2", ep2)
    # explicit cancel by the lease holder
    c.window_dequeue("deq-T2", "T2", resource="gpu0", worker="w-T2",
                     lease_epoch=ep2, actor=IMPL)
    assert queue(c) == []
    # attempt-fail purges via the reducer (lease generation ends)
    ep3 = dev_claim(c, "T3")
    enqueue(c, "T3", ep3)
    c.attempt_fail("af-T3", "T3", worker="w-T3", lease_epoch=ep3,
                   reason="lost", actor=IMPL)
    assert queue(c) == [], "attempt-fail must drop the waiter's place"
    # quarantine purges too
    ep4 = dev_claim(c, "T4")
    enqueue(c, "T4", ep4)
    c.quarantine("q-T4", "T4", reason="agent died", actor=MAINT)
    assert queue(c) == [], "quarantine must drop the waiter's place"
    # and the reconciler sweep settles anything left (none here: idempotent)
    reconcile(c, be, supervisor=r.sup)
    assert queue(c) == []


def t_polling_cannot_jump_queue(tmp):
    f, c, r, be = rig(tmp)
    ep1 = dev_claim(c, "T1")
    open_w(c, "T1", ep1)
    ep2 = dev_claim(c, "T2")
    ep3 = dev_claim(c, "T3")
    enqueue(c, "T2", ep2)
    enqueue(c, "T3", ep3)
    for _ in range(3):
        refused(lambda: open_w(c, "T3", ep3))
    close_w(c, "T1", ep1)
    for _ in range(3):
        refused(lambda: open_w(c, "T3", ep3))
    open_w(c, "T2", ep2)   # head wins regardless of poll attempts


# -- fairness gate ------------------------------------------------------------
def t_fairness_gap_blocks_back_to_back(tmp):
    f, c, r, be = rig(tmp)
    hep, _bep = window_and_backlog(c)
    assert c.state().tickets["TR"].status == "review_ready"
    close_w(c, "TD", hep)
    ep2 = dev_claim(c, "T2")
    msg = refused(lambda: open_w(c, "T2", ep2))
    assert "fairness recovery" in msg and "TR" in msg, msg
    # backlog advances review -> approval -> merge: still displaced
    c.verdict("v-TR", "TR", reviewer="r1", decision="accept", findings=[],
              review_of="c1", model_id="qwen", actor=IMPL)
    assert "fairness recovery" in refused(lambda: open_w(c, "T2", ep2))
    c.approve("a-TR", "TR", approver="a1", decision="accept", findings=[],
              review_of="c1", model_id="qwen", actor=IMPL)
    assert "fairness recovery" in refused(lambda: open_w(c, "T2", ep2))
    c.merge_start("ms-TR", "TR", actor=MAINT)
    c.merge_complete("mc-TR", "TR", merge_commit="c1", actor=MAINT)
    open_w(c, "T2", ep2)   # backlog cleared: lane proceeds


def t_fairness_cap_prevents_reverse_starvation(tmp):
    f, c, r, be = rig(tmp, fairness=1)
    hep, _bep = window_and_backlog(c)
    close_w(c, "TD", hep)
    ep2 = dev_claim(c, "T2")
    assert "fairness recovery" in refused(lambda: open_w(c, "T2", ep2))
    time.sleep(1.2)   # cap elapsed: device work proceeds despite backlog
    open_w(c, "T2", ep2)


def t_alternative_route_not_displaced(tmp):
    f, c, r, be = rig(tmp, reviewer_models='"qwen", "free"')
    hep, _bep = window_and_backlog(c)
    close_w(c, "TD", hep)
    ep2 = dev_claim(c, "T2")
    open_w(c, "T2", ep2)   # reviewer can run on free: no fairness block


def t_lane_requiring_backlog_not_displaced(tmp):
    f, c, r, be = rig(tmp)
    hep = dev_claim(c, "TD")
    open_w(c, "TD", hep)
    # validation-style backlog: the ticket itself needs the lane, so it is
    # a competing window consumer, not provider-displaced work
    submit_ticket(c, "TV", requires_device=True)
    assert c.state().tickets["TV"].status == "review_ready"
    close_w(c, "TD", hep)
    ep2 = dev_claim(c, "T2")
    open_w(c, "T2", ep2)


# -- provider admission race ---------------------------------------------------
def t_launch_recheck_after_drain(tmp):
    f, c, r, be = rig(tmp, implementer_models='"qwen"')
    ep = dev_claim(c, "T1")   # claims qwen, reserves svc
    st = c.state()
    assert st.resource_ledger["svc"]["holders"], st.resource_ledger["svc"]
    c.resource_drain("d-svc", "svc", actor=MAINT)
    assert r._model_drained("qwen") == "svc"
    assert r._lane_ready(["svc"]) is False
    env = {"model": "qwen"}
    assert r._launch("w-T1", ["true"], env) is False, \
        "a stale admission observation must not launch into a drained provider"
    assert be.launched == []
    c.resource_resume("r-svc", "svc", actor=MAINT)
    assert r._model_drained("qwen") == ""
    assert r._launch("w-T1", ["true"], env) is True
    assert be.launched == ["w-T1"]


# -- runner scheduling ----------------------------------------------------------
def t_assessment_first_with_aging(tmp):
    f, c, r, be = rig(tmp, pool=1, reviewer_models='"free"')
    submit_ticket(c, "TR")                      # review_ready backlog
    c.add_ticket("add-TI", "TI", title="TI", role="implementer",
                 question="Q?", acceptance="true", files=["TI.py"], deps=[],
                 actor=MAINT)
    r.tick()
    st = c.state()
    assert any(s.startswith("r-tr") for s in be.launched), be.launched
    assert st.tickets["TI"].status == "proposed", \
        "the single slot goes to the pending review first"
    # age the implementer past the deferral bound, free the slot, and the
    # next tick must prefer the aged implementation claim
    r._lc_write("assess_defer", {"TI": 2})
    sess = next(s for s in be.launched if s.startswith("r-tr"))
    c.worker_end(f"wend-{sess}", sess, actor={"role": "reviewer", "id": "t"})
    be.launched.remove(sess)
    r.tick()
    st = c.state()
    assert st.tickets["TI"].status == "implementing", st.tickets["TI"].status


# -- yield advisory ---------------------------------------------------------------
def t_yield_advisory_once_per_window(tmp):
    f, c, r, be = rig(tmp, fairness=1)
    hep, _bep = window_and_backlog(c, holder="TD", backlog="TR")
    assert r._window_yields() == [], "hold shorter than the horizon: no advisory"
    time.sleep(1.2)
    assert r._window_yields() == ["yield:gpu0:TD"]
    dec = c.state().decisions.get("window-yield:gpu0")
    assert dec and dec.get("status") == "open", dec
    assert r._window_yields() == [], "one advisory per window, not per tick"
    close_w(c, "TD", hep)
    assert r._window_yields() == []
    notes = r._lc_read("window_yielded")
    assert notes == {}, "closed windows prune their yield notes"


# -- restoration failure interaction ---------------------------------------------
def t_queue_survives_failed_restore(tmp):
    f, c, r, be = rig(tmp, restore_hook=True)
    ep1 = dev_claim(c, "T1")
    open_w(c, "T1", ep1)
    ep2 = dev_claim(c, "T2")
    enqueue(c, "T2", ep2)
    (tmp / "fail.flag").write_text("dirty")
    close_w(c, "T1", ep1)
    assert settle(c, r, "quarantined") == "quarantined"
    assert [q["ticket"] for q in queue(c)] == ["T2"], \
        "a failed restore must not drop or reorder the queue"
    assert "refused" in refused(lambda: open_w(c, "T2", ep2))
    (tmp / "fail.flag").unlink()
    orig = runner_mod._QUAR_VERIFY_BACKOFF
    runner_mod._QUAR_VERIFY_BACKOFF = [0]
    try:
        assert "quar-verify:gpu0" in r._resources()
        assert settle(c, r, "free") == "free"
    finally:
        runner_mod._QUAR_VERIFY_BACKOFF = orig
    open_w(c, "T2", ep2)   # head acquires after verified restoration


if __name__ == "__main__":
    for fn in [t_queue_fifo_and_head_only,
               t_queue_order_survives_restart,
               t_queue_places_die_with_lease,
               t_polling_cannot_jump_queue,
               t_fairness_gap_blocks_back_to_back,
               t_fairness_cap_prevents_reverse_starvation,
               t_alternative_route_not_displaced,
               t_lane_requiring_backlog_not_displaced,
               t_launch_recheck_after_drain,
               t_assessment_first_with_aging,
               t_yield_advisory_once_per_window,
               t_queue_survives_failed_restore]:
        check(fn.__name__, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        sys.exit(1)
    print("\nALL PASSED")
