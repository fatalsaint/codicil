#!/usr/bin/env python3
"""Execution-scoped windows apply the lane's declared drains (#276).

A `window_scoped = true` lane declares `[resources.<lane>] drains = [...]`
(the services its pre-exec hook stops). Claim-time validation windows mark
those drains at claim; execution-scoped `window.open` used to reserve only
the dependency closure, leaving the drained dependency ledger-clean while
the provider server was down. New model-dependent work could then be
selected and dispatched for the whole window.

The fix applies the same lane drains in the window.open event itself,
records which drains the window marked, and lifts exactly those on close:
immediately only when the lane needs no restoration, otherwise at the
verified `resource.free` endpoint - a manual drain (pre-existing or added
later) is never claimed or cleared by a window.

Run: python3 tests/test_window_drains_276.py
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

import codic_fleet  # noqa: E402
from codic.capacity import usage_from  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet import fleet_capacity as fc  # noqa: E402
from codic_fleet import runner as runner_mod  # noqa: E402
from codic_fleet.reconciler import reconcile  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "t"}
FAILURES: list[str] = []


class FakeBackend:
    name = "herdr"

    def available(self):
        return True

    def list_sessions(self):
        return []

    def live(self, name):
        return False

    def terminate(self, name):
        pass

    def launch(self, session, cmd, cwd, env):
        pass


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-wd276-"))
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


def rig(tmp: Path, restore_hook: bool = True):
    """Exclusive window-scoped lane gpu0 that drains svc; provider qrv (model
    qwen) depends on svc. Optional restore hook (with fail.flag support)."""
    restore = tmp / "restore.py"
    restore.write_text(
        "import os,sys\n"
        f"if os.path.exists(r'{tmp}/fail.flag'): sys.exit(1)\n")
    cap = f"""
[pool]
global = 8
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
models = ["qwen"]
[integration]
branch = "main"
gates = []
timeout_secs = 30

[harness]
device_resource = "gpu0"
lease_ttl_secs = 3600

[resources.svc]
[resources.gpu0]
exclusive = true
window_scoped = true
drains = ["svc"]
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
    r = Runner(c, FakeBackend(), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    return f, c, r


def claim(c, tid="T1"):
    c.add_ticket(f"add-{tid}", tid, title=tid, role="implementer",
                 question="Q?", acceptance="true", files=[f"{tid}.py"],
                 deps=[], requires_device=True, actor=MAINT)
    out = c.claim(f"cl-{tid}", tid, worker=f"w-{tid}", session=f"w-{tid}",
                  actor=IMPL)
    return out.result["lease_epoch"]


def open_window(c, tid="T1", ep=None):
    return c.window_open(f"wo-{tid}-{ep}", tid, resource="gpu0",
                         worker=f"w-{tid}", lease_epoch=ep, actor=IMPL)


def close_window(c, tid="T1", ep=None):
    return c.window_close(f"wc-{tid}-{ep}", tid, resource="gpu0",
                          worker=f"w-{tid}", lease_epoch=ep, actor=IMPL)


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


def usable_model(c, role="implementer"):
    st = c.state()
    return fc.select_model(c.capacity, role, usage_from(st),
                           ledger=st.resource_ledger)


# -- window.open marks the lane drains in the same event --------------------
def t_window_open_marks_drains(tmp):
    f, c, r = rig(tmp)
    ep = claim(c)
    out = open_window(c, ep=ep)
    assert out.result.get("drains") == ["svc"], out.result
    st = c.state()
    e = st.resource_ledger["svc"]
    assert e["drained"] is True, e
    assert e["drain_auto"] is True and e["drain_by"] == "T1", e
    assert st.resource_ledger["gpu0"].get("window_drains") == ["svc"]
    ev = c.journal.read()[-1]
    assert ev.type == "window.open" and ev.payload.get("drains") == ["svc"], ev


def t_drained_dependency_blocks_model_selection(tmp):
    f, c, r = rig(tmp)
    ep = claim(c)
    assert usable_model(c) == "qwen"
    open_window(c, ep=ep)
    assert usable_model(c) is None, \
        "an open window's drained dependency must refuse new dependent work"
    close_window(c, ep=ep)
    assert settle(c, r, "free") == "free"
    assert usable_model(c) == "qwen", \
        "the dependency must be usable again once restoration is verified"


# -- lift timing ------------------------------------------------------------
def t_restore_defers_lift_until_verified_free(tmp):
    f, c, r = rig(tmp)
    ep = claim(c)
    open_window(c, ep=ep)
    assert c.state().resource_ledger["svc"]["drained"] is True
    close_window(c, ep=ep)
    assert c.state().resource_ledger["svc"]["drained"] is True, \
        "a restore-requiring lane keeps its drains until restoration is verified"
    assert phase(c) == "draining"
    assert settle(c, r, "free") == "free"
    assert c.state().resource_ledger["svc"]["drained"] is False
    assert not c.state().resource_ledger["gpu0"].get("drain_lift")


def t_no_restore_lifts_immediately(tmp):
    f, c, r = rig(tmp, restore_hook=False)
    ep = claim(c)
    open_window(c, ep=ep)
    assert c.state().resource_ledger["svc"]["drained"] is True
    close_window(c, ep=ep)
    assert c.state().resource_ledger["svc"]["drained"] is False, \
        "a lane with no restore requirement has nothing to verify before lifting"
    assert phase(c) == "free"


def t_failed_restore_keeps_drain_until_reverified(tmp):
    f, c, r = rig(tmp)
    ep = claim(c)
    open_window(c, ep=ep)
    (tmp / "fail.flag").write_text("dirty")
    close_window(c, ep=ep)
    assert settle(c, r, "quarantined") == "quarantined"
    assert c.state().resource_ledger["svc"]["drained"] is True, \
        "an unverified restoration must not release dependent admission"
    (tmp / "fail.flag").unlink()
    orig = runner_mod._QUAR_VERIFY_BACKOFF
    runner_mod._QUAR_VERIFY_BACKOFF = [0]
    try:
        assert "quar-verify:gpu0" in r._resources()
        assert settle(c, r, "free") == "free"
    finally:
        runner_mod._QUAR_VERIFY_BACKOFF = orig
    assert c.state().resource_ledger["svc"]["drained"] is False


# -- manual drains are never claimed or cleared ------------------------------
def t_preexisting_manual_drain_preserved(tmp):
    f, c, r = rig(tmp)
    ep = claim(c)
    c.resource_drain("d-svc", "svc", actor=MAINT)
    assert c.state().resource_ledger["svc"]["drain_auto"] is False
    open_window(c, ep=ep)
    assert "drains" not in c.journal.read()[-1].payload, \
        "a window must not claim a pre-existing drain"
    assert c.state().resource_ledger["svc"]["drain_auto"] is False, \
        "a window must not claim a drain that was already in force"
    close_window(c, ep=ep)
    assert settle(c, r, "free") == "free"
    e = c.state().resource_ledger["svc"]
    assert e["drained"] is True and e["drain_auto"] is False, \
        "a pre-existing manual drain must survive the window lifecycle"


def t_manual_drain_during_window_preserved(tmp):
    f, c, r = rig(tmp)
    ep = claim(c)
    open_window(c, ep=ep)
    c.resource_drain("d-svc", "svc", actor=MAINT)
    assert c.state().resource_ledger["svc"]["drain_auto"] is False
    close_window(c, ep=ep)
    assert settle(c, r, "free") == "free"
    assert c.state().resource_ledger["svc"]["drained"] is True, \
        "a manual drain set during the window must not be lifted on close"


# -- force-close and replay --------------------------------------------------
def t_force_close_lifts_window_drain(tmp):
    f, c, r = rig(tmp)
    ep = claim(c)
    open_window(c, ep=ep)
    c.quarantine("q-1", "T1", reason="agent died mid-window", actor=MAINT)
    reconcile(c, FakeBackend(), supervisor=r.sup)
    assert not c.state().resource_ledger["gpu0"]["windows"], "window must be force-closed"
    assert settle(c, r, "free") == "free"
    assert c.state().resource_ledger["svc"]["drained"] is False, \
        "a force-closed window must lift exactly the drains it marked"


def t_window_drain_replays_identically(tmp):
    f, c, r = rig(tmp)
    ep = claim(c)
    open_window(c, ep=ep)
    c2 = Controller(f)
    st2 = c2.state()
    assert st2.resource_ledger["svc"]["drained"] is True
    assert st2.resource_ledger["gpu0"].get("window_drains") == ["svc"]
    close_window(c, ep=ep)
    assert settle(c, r, "free") == "free"
    c3 = Controller(f)
    st3 = c3.state()
    assert st3.resource_ledger["svc"]["drained"] is False
    assert not st3.resource_ledger["gpu0"].get("window_drains")
    assert not st3.resource_ledger["gpu0"].get("drain_lift")


if __name__ == "__main__":
    for fn in [t_window_open_marks_drains,
               t_drained_dependency_blocks_model_selection,
               t_restore_defers_lift_until_verified_free,
               t_no_restore_lifts_immediately,
               t_failed_restore_keeps_drain_until_reverified,
               t_preexisting_manual_drain_preserved,
               t_manual_drain_during_window_preserved,
               t_force_close_lifts_window_drain,
               t_window_drain_replays_identically]:
        check(fn.__name__, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        sys.exit(1)
    print("\nALL PASSED")
