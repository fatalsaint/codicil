#!/usr/bin/env python3
"""Execution-scoped resource windows (#267/#268).

An assignment-scoped claim holds the exclusive lane for the whole
assignment, so one device serializes every device-flagged ticket even
while agents do CPU-side work; and an agent that submits while its
detached window workload still runs races the release hook and sends a
reviewer to half-written evidence. The window capability lets a ticket
claim without the lane, acquire it per workload (`window open/close`),
and be refused at submit while a window is open. The lane reservation
reuses the ordinary holder machinery: hooks, capacity, fencing, and
reconciliation all apply unchanged. Assignment-scoped acquisition stays
the default and is unchanged.

Run: python3 tests/test_resource_windows_267.py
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
from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet import runner as runner_mod  # noqa: E402
from codic_fleet.reconciler import reconcile  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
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
    tmp = Path(tempfile.mkdtemp(prefix="codic-win267-"))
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


def rig(tmp: Path, window_scoped=True, max_hold=0):
    """Fixture: exclusive lane gpu0 with pre-exec + restore hooks that
    append markers to a shared log; restore fails while fail.flag exists."""
    log = tmp / "hooks.log"
    pre = tmp / "pre.py"
    pre.write_text(f"open(r'{log}','a').write('pre\\n')\n")
    restore = tmp / "restore.py"
    restore.write_text(
        "import os,sys\n"
        f"if os.path.exists(r'{tmp}/fail.flag'): sys.exit(1)\n"
        f"open(r'{log}','a').write('restore\\n')\n")
    cap = f"""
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
[roles.implementer]
models = ["free"]
[integration]
branch = "main"
gates = []
timeout_secs = 30

[harness]
device_resource = "gpu0"
lease_ttl_secs = 3600

[resources.gpu0]
exclusive = true
recovery_deadline_secs = 30
"""
    if window_scoped:
        cap += "window_scoped = true\n"
    if max_hold:
        cap += f"window_max_hold_secs = {max_hold}\n"
    cap += "[resources.gpu0.hooks]\n"
    cap += f'pre_exec = ["{sys.executable} {pre}"]\n'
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
    return f, c, r, log


def claim(c, tid):
    c.add_ticket(f"add-{tid}", tid, title=tid, role="implementer",
                 question="Q?", acceptance="true", files=[f"{tid}.py"],
                 deps=[], requires_device=True, actor=MAINT)
    out = c.claim(f"cl-{tid}", tid, worker=f"w-{tid}",
                  session=f"w-{tid}", actor={"role": "implementer", "id": "t"})
    return out.result["lease_epoch"]


def phase(c, res="gpu0"):
    return c.state().resource_ledger.get(res, {}).get("phase")


def settle(c, r, want, res="gpu0", seconds=30.0):
    """Drive runner+reconcile until the lane reaches `want`."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        r._resources()
        reconcile(c, FakeBackend(), supervisor=r.sup)
        if phase(c, res) == want:
            return want
        time.sleep(0.05)
    return phase(c, res)


def open_window(c, tid, epoch, n=0):
    return c.window_open(f"wo-{tid}-{epoch}-{n}", tid, resource="gpu0",
                         worker=f"w-{tid}", lease_epoch=epoch,
                         actor={"role": "implementer", "id": "t"})


def close_window(c, tid, epoch, n=0):
    return c.window_close(f"wc-{tid}-{epoch}-{n}", tid, resource="gpu0",
                          worker=f"w-{tid}", lease_epoch=epoch,
                          actor={"role": "implementer", "id": "t"})


def t_claim_does_not_reserve_lane(tmp):
    f, c, r, log = rig(tmp)
    claim(c, "T1")
    claim(c, "T2")   # second device-flagged ticket claims while lane free
    assert phase(c) in (None, "free"), phase(c)
    e = c.state().resource_ledger.get("gpu0", {})
    assert not e.get("holders"), "window-scoped claim must not reserve the lane"


def t_full_cycle(tmp):
    f, c, r, log = rig(tmp)
    ep = claim(c, "T1")
    open_window(c, "T1", ep)
    assert c.state().resource_ledger["gpu0"]["holders"], \
        "open must register the holder"
    assert settle(c, r, "ready") == "ready", "pre-exec hook must bring up"
    assert close_window(c, "T1", ep)
    assert settle(c, r, "free") == "free", "restore hook must free the lane"
    lines = log.read_text().split()
    assert lines == ["pre", "restore"], f"hook order: {lines}"
    assert not c.state().resource_ledger["gpu0"]["windows"], \
        "closed window must be gone"


def t_multi_cycle(tmp):
    f, c, r, log = rig(tmp)
    ep = claim(c, "T1")
    for n in (1, 2):
        open_window(c, "T1", ep, n)
        assert settle(c, r, "ready") == "ready", f"cycle {n}"
        close_window(c, "T1", ep, n)
        assert settle(c, r, "free") == "free", f"cycle {n}"
    assert log.read_text().split() == ["pre", "restore"] * 2


def t_second_holder_waits(tmp):
    f, c, r, log = rig(tmp)
    ep1, ep2 = claim(c, "T1"), claim(c, "T2")
    open_window(c, "T1", ep1)
    assert settle(c, r, "ready") == "ready"
    try:
        open_window(c, "T2", ep2)
        raise AssertionError("exclusive lane held by T1 must refuse T2")
    except Rejection as e:
        assert "refused" in str(e)
    close_window(c, "T1", ep1)
    assert settle(c, r, "free") == "free"
    open_window(c, "T2", ep2)   # available now
    assert settle(c, r, "ready") == "ready"


def t_submit_refused_while_open(tmp):
    f, c, r, log = rig(tmp)
    ep = claim(c, "T1")
    (f.repo / "T1.py").write_text("x\n")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "w")
    commit = git(f.repo, "rev-parse", "HEAD").stdout.strip()
    open_window(c, "T1", ep)
    assert settle(c, r, "ready") == "ready"
    try:
        c.submit("su-1", "T1", worker="w-T1", lease_epoch=ep, commit=commit,
                 evidence="ev", actor={"role": "implementer", "id": "t"})
        raise AssertionError("submit with an open window must be refused")
    except Rejection as e:
        assert "open resource window" in str(e) and "gpu0" in str(e), e
    close_window(c, "T1", ep)
    assert settle(c, r, "free") == "free"
    c.submit("su-2", "T1", worker="w-T1", lease_epoch=ep, commit=commit,
             evidence="ev", actor={"role": "implementer", "id": "t"})
    assert c.state().tickets["T1"].status == "review_ready"


def t_stale_epoch_fenced(tmp):
    f, c, r, log = rig(tmp)
    ep = claim(c, "T1")
    open_window(c, "T1", ep)
    assert settle(c, r, "ready") == "ready"
    c.amend_ticket("am-1", "T1", question="new scope", actor=MAINT)
    try:
        close_window(c, "T1", ep)
        raise AssertionError("a superseded epoch must not close windows")
    except Rejection as e:
        assert "stale lease" in str(e)
    reconcile(c, FakeBackend(), supervisor=r.sup)   # force-close sweep
    assert not c.state().resource_ledger["gpu0"]["windows"], \
        "the superseded window must be force-closed"
    assert settle(c, r, "free") == "free", \
        "force-close must follow the verified restore path"


def t_quarantine_force_close(tmp):
    f, c, r, log = rig(tmp)
    ep = claim(c, "T1")
    open_window(c, "T1", ep)
    assert settle(c, r, "ready") == "ready"
    c.quarantine("q-1", "T1", reason="agent died mid-window", actor=MAINT)
    reconcile(c, FakeBackend(), supervisor=r.sup)
    assert not c.state().resource_ledger["gpu0"]["windows"]
    assert settle(c, r, "free") == "free"


def t_max_hold_force_close(tmp):
    # journal timestamps carry whole seconds, so the ceiling needs a
    # margin over the sleep or truncation can hide the overrun
    f, c, r, log = rig(tmp, max_hold=2)
    ep = claim(c, "T1")
    open_window(c, "T1", ep)
    time.sleep(3.0)
    reconcile(c, FakeBackend(), supervisor=r.sup)
    assert not c.state().resource_ledger["gpu0"]["windows"], \
        "a hold past the ceiling must be force-closed (wedge guard)"
    assert settle(c, r, "free") == "free", \
        "the force-close must follow the verified restore path"


def t_failed_restore_quarantine_then_auto_reverify(tmp):
    f, c, r, log = rig(tmp)
    ep = claim(c, "T1")
    open_window(c, "T1", ep)
    assert settle(c, r, "ready") == "ready"
    (tmp / "fail.flag").write_text("dirty")   # restore will fail
    close_window(c, "T1", ep)
    assert settle(c, r, "quarantined") == "quarantined", \
        "a failed restore must fence the lane"
    (tmp / "fail.flag").unlink()              # cause clears
    orig = runner_mod._QUAR_VERIFY_BACKOFF
    runner_mod._QUAR_VERIFY_BACKOFF = [0]
    try:
        assert "quar-verify:gpu0" in r._resources()
        assert settle(c, r, "free") == "free", \
            "auto re-verification (#266) frees it once the hook passes"
    finally:
        runner_mod._QUAR_VERIFY_BACKOFF = orig


def t_runner_restart_keeps_window(tmp):
    f, c, r, log = rig(tmp)
    ep = claim(c, "T1")
    open_window(c, "T1", ep)
    assert settle(c, r, "ready") == "ready"
    c2 = Controller(f)                       # fresh process view
    codic_fleet.install(c2)
    r2 = Runner(c2, FakeBackend(), cwd=str(f.repo),
                bin_path=str(REPO / "bin" / "codic"))
    reconcile(c2, FakeBackend(), supervisor=r2.sup)
    assert c2.state().resource_ledger["gpu0"]["windows"], \
        "a live window is durable state; a runner restart must not drop it"
    assert phase(c2) == "ready"
    close_window(c2, "T1", ep)
    assert settle(c2, r2, "free") == "free"


def t_assignment_scoped_compat(tmp):
    f, c, r, log = rig(tmp, window_scoped=False)
    ep = claim(c, "T1")   # default #210 model: claim reserves the lane
    e = c.state().resource_ledger["gpu0"]
    assert e["holders"].get("w-T1") == "T1", "claim-time reservation intact"
    try:
        claim(c, "T2")
        raise AssertionError("exclusive lane must serialize claim-time claims")
    except Rejection as ex:
        assert "capacity" in str(ex) or "gpu0" in str(ex)
    try:
        open_window(c, "T1", ep)
        raise AssertionError("window on an already-held lane must refuse")
    except Rejection as ex:
        assert "refused" in str(ex)


def t_prompt_guidance(tmp):
    f, c, r, log = rig(tmp)
    ep = claim(c, "T1")
    t = c.state().tickets["T1"]
    g = r._window_guidance(t, "w-T1", ep)
    assert "window open" in g and "window close" in g and "gpu0" in g, \
        "window-scoped device tickets must carry the lane protocol"
    assert f"--worker w-T1 --epoch {ep}" in g
    c.add_ticket("add-T8", "T8", title="no device", role="implementer",
                 question="Q?", acceptance="true", files=["T8.py"], deps=[],
                 actor=MAINT)
    assert r._window_guidance(c.state().tickets["T8"], "w-T8", 1) == "", \
        "tickets without the device obligation get no window block"
    f2, c2, r2, _ = rig(tmp, window_scoped=False)
    ep2 = claim(c2, "T9")
    assert r2._window_guidance(c2.state().tickets["T9"], "w-T9", ep2) == "", \
        "claim-time lanes must not mention windows"


def t_cli_verbs(tmp):
    f, c, r, log = rig(tmp)
    ep = claim(c, "T1")
    codic = [sys.executable, str(REPO / "bin" / "codic"), "--codic", str(f.root)]
    p = subprocess.run(codic + ["window", "open", "T1", "--resource", "gpu0",
                                "--worker", "w-T1", "--epoch", str(ep),
                                "--wait", "0"],
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stdout + p.stderr
    # open streams two events: the committed reservation, then the phase
    assert json.loads(p.stdout.strip().splitlines()[-1])["ok"]
    p = subprocess.run(codic + ["window", "status", "T1"],
                       capture_output=True, text=True, timeout=60)
    wins = json.loads(p.stdout)["windows"]
    assert len(wins) == 1 and wins[0]["ticket"] == "T1"
    p = subprocess.run(codic + ["window", "close", "T1", "--resource", "gpu0",
                                "--worker", "w-T1", "--epoch", str(ep)],
                       capture_output=True, text=True, timeout=60)
    assert p.returncode == 0, p.stdout + p.stderr
    assert not c.state().resource_ledger["gpu0"]["windows"]


if __name__ == "__main__":
    for fn in [t_claim_does_not_reserve_lane, t_full_cycle, t_multi_cycle,
               t_second_holder_waits, t_submit_refused_while_open,
               t_stale_epoch_fenced, t_quarantine_force_close,
               t_max_hold_force_close, t_failed_restore_quarantine_then_auto_reverify,
               t_runner_restart_keeps_window, t_assignment_scoped_compat,
               t_cli_verbs]:
        check(fn.__name__, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        sys.exit(1)
    print("\nALL PASSED")
