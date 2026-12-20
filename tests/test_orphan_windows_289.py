#!/usr/bin/env python3
"""resource.free must reconcile orphan window records (#289).

An execution-scoped window whose pre-exec fails goes quarantine ->
verify -> draining -> resource.free. The free reducer cleared holders
but never the lane's windows map, so the failed ticket's window record
orphaned: a queued ticket could open and acquire underneath it (admit
counts holders, not window records), and the orphaned ticket could not
reopen because window_open rejects any existing record for its ticket
while the CLI treats already-holds as success. Its marked drains also
stranded: only a normal close moves window_drains to the deferred
lift that free performs.

Now: resource.free retires windows still listed at the verified
restoration endpoint and folds their marked drains into the same
deferred lift; window_open refuses a different ticket while an
unreconciled orphan record exists on the lane; and the same
ticket/session/lease may resume an orphaned record whose holder was
removed (the reducer re-reserves and overwrites the record) instead
of being locked out by its own stale entry. FIFO order is preserved:
a resumed ticket still needs the queue head when a queue exists.

Run: python3 tests/test_orphan_windows_289.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

import codic_fleet  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
FAILURES: list[str] = []

CAP = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[models.free]
family = "f"
provider = "p"
cost = "free"
agent_model = "local/pinned"
depends_on = ["llm"]
[roles.implementer]
models = ["free"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
[harness]
device_resource = "gpu0"
lease_ttl_secs = 3600
[resources.llm]
capacity = 4
[resources.gpu0]
exclusive = true
window_scoped = true
drains = ["llm"]
recovery_deadline_secs = 30
[resources.gpu0.hooks]
pre_exec = ["true"]
restore = ["true"]
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-289-"))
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


def rig(tmp: Path):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    f.repo.mkdir(parents=True, exist_ok=True)
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    codic_fleet.install(c)
    return f, c


def claim(c, tid):
    c.add_ticket(f"add-{tid}", tid, title=tid, role="implementer",
                 question="Q?", acceptance="true", files=[f"{tid}.py"],
                 deps=[], requires_device=True, actor=MAINT)
    out = c.claim(f"cl-{tid}", tid, worker=f"w-{tid}", session=f"w-{tid}",
                  actor=IMPL)
    return out.result["lease_epoch"]


def enqueue(c, tid, ep):
    return c.window_enqueue(f"enq-{tid}", tid, resource="gpu0",
                            worker=f"w-{tid}", lease_epoch=ep, actor=IMPL)


def openw(c, tid, ep, op=None):
    return c.window_open(op or f"wo-{tid}", tid, resource="gpu0",
                         worker=f"w-{tid}", lease_epoch=ep, actor=IMPL)


def lane(c):
    return c.state().resource_ledger["gpu0"]


def quarantine_verify_free(c):
    c.resource_quarantine("rq-1", "gpu0", reason="pre-exec failed",
                          actor=MAINT)
    c.resource_verify("rqv-1", "gpu0", session="sup-gpu0-verify",
                      deadline="2999-01-01T00:00:00Z", actor=MAINT)
    c.resource_free("rfree-1", "gpu0", actor=MAINT, resume=True)


def t_free_retires_orphan_and_lifts_drains(tmp):
    f, c = rig(tmp)
    ep_a = claim(c, "A")
    enqueue(c, "A", ep_a)
    openw(c, "A", ep_a)
    e = lane(c)
    assert set(e["windows"]) == {"w-A"} and e["holders"].get("w-A") == "A"
    assert c.state().resource_ledger["llm"].get("drained"), \
        "open marks the drain target"
    quarantine_verify_free(c)
    e = lane(c)
    assert e["phase"] == "free" and e["holders"] == {}, e
    assert e["windows"] == {}, \
        f"resource.free must retire the orphan window record: {e['windows']}"
    # #290: orphan drains are NOT lifted at free (fail-closed; lifted by
    # the owner's reopen+close through the normal deferred path).
    assert e.get("window_drains") == ["llm"], e.get("window_drains")
    assert c.state().resource_ledger["llm"].get("drained"), \
        "orphan drains stay drained after free until owner reopen+close"
    # the orphaned ticket itself is still implementing and can reopen
    # through the normal queue path on the same lease
    enqueue(c, "A", ep_a)
    openw(c, "A", ep_a, op="wo-A2")
    assert set(lane(c)["windows"]) == {"w-A"}
    c.window_close("wc-A", "A", resource="gpu0", worker="w-A",
                   lease_epoch=ep_a, actor=IMPL)
    c.resource_free("rfree-2", "gpu0", actor=MAINT)
    assert not c.state().resource_ledger["llm"].get("drained"), \
        "reopen+close+free lifts the retained drains"


def t_queued_ticket_acquires_clean_after_free(tmp):
    f, c = rig(tmp)
    ep_a = claim(c, "A")
    ep_b = claim(c, "B")
    enqueue(c, "A", ep_a)
    openw(c, "A", ep_a)
    enqueue(c, "B", ep_b)          # queue head after A
    quarantine_verify_free(c)
    openw(c, "B", ep_b)
    e = lane(c)
    assert set(e["windows"]) == {"w-B"}, \
        f"only the queued ticket's window may be listed: {e['windows']}"
    assert e["holders"].get("w-B") == "B"


def t_orphan_guard_and_same_lease_resume(tmp):
    # holder removed by release while phase returns to free, window
    # record orphaned, ticket still implementing on the same lease.
    f, c = rig(tmp)
    ep_a = claim(c, "A")
    ep_b = claim(c, "B")
    enqueue(c, "A", ep_a)
    openw(c, "A", ep_a)
    c.resource_release("rel-A", "gpu0", session="w-A", actor=MAINT)
    e = lane(c)
    assert e["phase"] == "free" and "w-A" not in e["holders"], e
    assert "w-A" in e["windows"], "record orphaned by the release"
    enqueue(c, "B", ep_b)
    try:
        openw(c, "B", ep_b)
        raise AssertionError(
            "a different ticket must not acquire under an orphan record")
    except Rejection as ex:
        assert "orphan" in str(ex), ex
    # the orphaned ticket resumes its own record on the same lease:
    # its place was consumed at first open, so re-enqueue takes the
    # FIFO head (orphan guard applies to others, resume to itself);
    # here the queue head is B, so A must queue behind B first.
    try:
        openw(c, "A", ep_a, op="wo-A-resume-early")
        raise AssertionError("resume must still respect FIFO queue order")
    except Rejection:
        pass
    # B cancels its wait; A re-enqueues and resumes its orphan record
    c.window_dequeue("deq-B", "B", resource="gpu0", worker="w-B",
                     lease_epoch=ep_b, actor=IMPL, reason="yield")
    enqueue(c, "A", ep_a)
    openw(c, "A", ep_a, op="wo-A-resume")
    e = lane(c)
    assert set(e["windows"]) == {"w-A"} and e["holders"].get("w-A") == "A", e


if __name__ == "__main__":
    for fn in [
        t_free_retires_orphan_and_lifts_drains,
        t_queued_ticket_acquires_clean_after_free,
        t_orphan_guard_and_same_lease_resume,
    ]:
        check(fn.__name__, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
