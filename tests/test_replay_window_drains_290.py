#!/usr/bin/env python3
"""Replay must not drop an active window's automatic drains (#290).

RC17's #289 fix made `resource.free` retire orphan windows and lift
their stranded drains in the same reducer step. Replaying a
pre-upgrade journal (RC15-era) under RC17 therefore diverged from the
live state operators saw: the old free left the orphan's drains
drained, a later queued `window.open` emitted with `drains` omitted
because the providers were already drained, and RC17 replay lifted
the stranding at the free and then applied the drain-less open,
leaving the active window with no drain protection. Admission then
resumed on a stopped provider.

Now: free retires orphan records but leaves their marked drains
drained and listed (fail-closed, lifted by the owner's reopen+close
or a maintainer resume), and every replay reconstructs automatic
drains for still-open windows from declared lane drains (idempotent,
manual drains untouched). New RC17+ journals keep the #289 behavior
for records and queue order.

Run: python3 tests/test_replay_window_drains_290.py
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
from codic.controller import Controller  # noqa: E402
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
    tmp = Path(tempfile.mkdtemp(prefix="codic-290-"))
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


def quarantine_verify_free(c):
    c.resource_quarantine("rq-1", "gpu0", reason="pre-exec failed",
                          actor=MAINT)
    c.resource_verify("rqv-1", "gpu0", session="sup-gpu0-verify",
                      deadline="2999-01-01T00:00:00Z", actor=MAINT)
    c.resource_free("rfree-1", "gpu0", actor=MAINT, resume=True)


def t_free_keeps_orphan_drains_drained(tmp):
    f, c = rig(tmp)
    ep_a = claim(c, "A")
    enqueue(c, "A", ep_a)
    openw(c, "A", ep_a)
    assert c.state().resource_ledger["llm"].get("drained")
    quarantine_verify_free(c)
    e = c.state().resource_ledger["gpu0"]
    assert e["windows"] == {}, e["windows"]
    assert e.get("window_drains") == ["llm"], e.get("window_drains")
    assert c.state().resource_ledger["llm"].get("drained"), \
        "orphan drains stay drained at free (fail-closed, #290)"
    # owner reopen + close + verified free lifts them via the normal path
    enqueue(c, "A", ep_a)
    openw(c, "A", ep_a, op="wo-A2")
    c.window_close("wc-A", "A", resource="gpu0", worker="w-A",
                   lease_epoch=ep_a, actor=IMPL)
    c.resource_free("rfree-2", "gpu0", actor=MAINT)
    assert not c.state().resource_ledger["llm"].get("drained")


def t_old_journal_replay_preserves_active_window_drains(tmp):
    # field shape: A orphaned by free, B opens while llm still drained
    # (payload omits drains), replay under a fresh controller must keep
    # B's active window protected.
    f, c = rig(tmp)
    ep_a = claim(c, "A")
    ep_b = claim(c, "B")
    enqueue(c, "A", ep_a)
    openw(c, "A", ep_a)
    enqueue(c, "B", ep_b)
    quarantine_verify_free(c)
    openw(c, "B", ep_b)
    c2 = Controller(f)      # full journal replay, as on upgrade
    st = c2.state()
    assert set(st.resource_ledger["gpu0"]["windows"]) == {"w-B"}, \
        st.resource_ledger["gpu0"]["windows"]
    assert st.resource_ledger["llm"].get("drained"), \
        "replay must not drop the active window's provider drains"
    assert "llm" in (st.resource_ledger["gpu0"].get("window_drains") or [])


def t_replay_reconstructs_after_manual_resume(tmp):
    # drains lifted after B's open (any cause): replay reconstruction
    # re-marks them for the still-active window.
    f, c = rig(tmp)
    ep_a = claim(c, "A")
    ep_b = claim(c, "B")
    enqueue(c, "A", ep_a)
    openw(c, "A", ep_a)
    enqueue(c, "B", ep_b)
    quarantine_verify_free(c)
    openw(c, "B", ep_b)
    c.resource_resume("resume-llm", "llm", actor=MAINT)
    # note: public state() already reconstructs, so the live projection
    # reports B's drain re-marked; the fresh-controller replay below is
    # the upgrade-path assertion.
    c2 = Controller(f)
    st = c2.state()
    e = st.resource_ledger["llm"]
    assert e.get("drained"), \
        "replay reconstruction must re-mark an active window's drains"
    assert e.get("drain_by") == "B", e
    assert "llm" in (st.resource_ledger["gpu0"].get("window_drains") or [])


def t_replay_leaves_manual_drains_untouched(tmp):
    f, c = rig(tmp)
    ep_b = claim(c, "B")
    c.resource_drain("drain-llm", "llm", actor=MAINT)   # manual drain
    enqueue(c, "B", ep_b)
    openw(c, "B", ep_b)
    c2 = Controller(f)
    e = c2.state().resource_ledger["llm"]
    assert e.get("drained") and not e.get("drain_auto"), \
        f"manual drain must stay manual across replay: {e}"
    assert "llm" not in (c2.state().resource_ledger["gpu0"]
                         .get("window_drains") or []), \
        "reconstruction must not claim a manual drain for the window"


if __name__ == "__main__":
    for fn in [
        t_free_keeps_orphan_drains_drained,
        t_old_journal_replay_preserves_active_window_drains,
        t_replay_reconstructs_after_manual_resume,
        t_replay_leaves_manual_drains_untouched,
    ]:
        check(fn.__name__, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
