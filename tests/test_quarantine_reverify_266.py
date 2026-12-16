#!/usr/bin/env python3
"""Quarantine must not be a one-way door (issue #266).

A release hook that failed on transient contention kept a demonstrably
healthy device quarantined until an operator ran the resume command - six
hours of device stall on a self-resolved cause. The runner now re-runs the
same verified restoration the manual resume performs, on a bounded backoff:
clean verification frees the device (journalled), failure re-quarantines
and waits for the next round, and an exhausted budget leaves the human
decision that was open the whole time.

Run: python3 tests/test_quarantine_reverify_266.py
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

from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet import runner as runner_mod  # noqa: E402
from codic_fleet.reconciler import reconcile  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
FAILURES: list[str] = []

# exits 1 while the fail-flag file exists: models a hook whose cause
# (contended device) clears on its own.
HOOK = "import os,sys; sys.exit(1 if os.path.exists(sys.argv[1]) else 0)"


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
    tmp = Path(tempfile.mkdtemp(prefix="codic-qv266-"))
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


def rig(tmp: Path, hooks: bool = True):
    hook = tmp / "hook.py"
    hook.write_text(HOOK)
    fail = tmp / "fail"
    fail.write_text("contended")
    hookline = f"{sys.executable} {hook} {fail}"
    cap = """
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

[resources.gpu0]
exclusive = true
recovery_deadline_secs = 30
"""
    if hooks:
        cap += "\n[resources.gpu0.hooks]\n"
        cap += f'restore = [{hookline!r}]\n'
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
    r = Runner(c, FakeBackend(), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    return f, c, r, fail


def notes_path(f):
    return f.state / "lifecycle" / "quarverify.json"


def read_notes(f):
    try:
        return json.loads(notes_path(f).read_text())
    except (OSError, ValueError):
        return {}


def settle(c, r, want, seconds=30.0):
    """Reconcile until the ledger phase reaches `want` or the budget ends."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        reconcile(c, FakeBackend(), supervisor=r.sup)
        phase = c.state().resource_ledger.get("gpu0", {}).get("phase")
        if phase == want:
            return phase
        time.sleep(0.05)
    return c.state().resource_ledger.get("gpu0", {}).get("phase")


def t_auto_reverify_recovers(tmp):
    orig = runner_mod._QUAR_VERIFY_BACKOFF
    runner_mod._QUAR_VERIFY_BACKOFF = [0, 0, 0, 0, 0]
    try:
        f, c, r, fail = rig(tmp)
        c.resource_quarantine("rq-1", "gpu0", reason="release hook failed",
                              actor=MAINT)
        # first automatic round: the cause is still present -> re-quarantine
        acts = r._resources()
        assert "quar-verify:gpu0" in acts, acts
        assert settle(c, r, "quarantined") == "quarantined", \
            "a failing hook must re-quarantine"
        assert read_notes(f).get("gpu0", {}).get("count") == 1, \
            "the failed round must be counted"
        # cause clears; no operator command is issued
        fail.unlink()
        acts = r._resources()
        assert "quar-verify:gpu0" in acts, acts
        assert settle(c, r, "free") == "free", \
            "a clean verification must free the device automatically"
        r._resources()  # the next tick forgets a recovered resource's schedule
        assert "gpu0" not in read_notes(f), \
            "a recovered resource's schedule is history"
    finally:
        runner_mod._QUAR_VERIFY_BACKOFF = orig


def t_backoff_respected(tmp):
    orig = runner_mod._QUAR_VERIFY_BACKOFF
    runner_mod._QUAR_VERIFY_BACKOFF = [3600]
    try:
        f, c, r, fail = rig(tmp)
        c.resource_quarantine("rq-1", "gpu0", reason="release hook failed",
                              actor=MAINT)
        assert "quar-verify:gpu0" in r._resources()
        assert settle(c, r, "quarantined") == "quarantined"
        fail.unlink()   # cause clears, but the backoff has not elapsed
        acts = r._resources()
        assert "quar-verify:gpu0" not in acts, \
            "the next round must wait for the backoff, not hammer the hook"
        assert c.state().resource_ledger["gpu0"]["phase"] == "quarantined"
    finally:
        runner_mod._QUAR_VERIFY_BACKOFF = orig


def t_exhaustion_leaves_decision(tmp):
    orig = runner_mod._QUAR_VERIFY_BACKOFF
    runner_mod._QUAR_VERIFY_BACKOFF = [0]   # one automatic attempt, then stop
    try:
        f, c, r, fail = rig(tmp)
        c.resource_quarantine("rq-1", "gpu0", reason="release hook failed",
                              actor=MAINT)
        assert "quar-verify:gpu0" in r._resources()
        assert settle(c, r, "quarantined") == "quarantined"
        acts = r._resources()
        assert "quar-verify:gpu0" not in acts, \
            "an exhausted automatic budget must stop retrying"
        assert read_notes(f).get("gpu0", {}).get("count") == 1
    finally:
        runner_mod._QUAR_VERIFY_BACKOFF = orig


def t_no_hooks_stays_manual(tmp):
    f, c, r, fail = rig(tmp, hooks=False)
    c.resource_quarantine("rq-1", "gpu0", reason="release hook failed",
                          actor=MAINT)
    acts = r._resources()
    assert "quar-verify:gpu0" not in acts, \
        "nothing to verify with: quarantine stays a manual repair"
    assert c.state().resource_ledger["gpu0"]["phase"] == "quarantined"


if __name__ == "__main__":
    for fn in [t_auto_reverify_recovers, t_backoff_respected,
               t_exhaustion_leaves_decision, t_no_hooks_stays_manual]:
        check(fn.__name__, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        sys.exit(1)
    print("\nALL PASSED")
