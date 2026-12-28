#!/usr/bin/env python3
"""Lease revocation must reach the session, not just the pane (issue #263).

Pane close stops the pane process; a server-hosted agent (opencode serve
--service and friends) keeps running headless past revocation - observed
burning GPU windows 70 minutes after its lease was released. Every
platform-side session stop now also runs the project's [harness]
abort_command (CODIC_ABORT_SESSION names the session), and
`codic-fleet abort <session>` is the operator repair for a headless
session whose pane is already gone.

Run: python3 tests/test_session_abort_263.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.reconciler import reconcile  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

FAILURES: list[str] = []


class FakeBackend:
    name = "herdr"

    def __init__(self, live_sessions=()):
        self.live_sessions = set(live_sessions)
        self.terminated: list[str] = []

    def available(self):
        return True

    def list_sessions(self):
        return sorted(self.live_sessions)

    def live(self, name):
        return name in self.live_sessions

    def terminate(self, name):
        self.terminated.append(name)
        self.live_sessions.discard(name)

    def launch(self, session, cmd, cwd, env):
        pass


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-ab263-"))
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


def rig(tmp: Path, hook: bool = True, live_sessions=()):
    log = tmp / "aborts.log"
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

[harness]
idle_grace_secs = 0
correction_grace_secs = 0
backend = "mock"
"""
    if hook:
        cap += f'abort_command = "echo $CODIC_ABORT_SESSION >> {log}"\n'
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
    be = FakeBackend(live_sessions)
    r = Runner(c, be, cwd=str(f.repo), bin_path=str(REPO / "bin" / "codic"))
    return f, c, r, be, log


def aborted(log: Path):
    try:
        return log.read_text().split()
    except OSError:
        return []


def t_terminate_session_runs_hook(tmp):
    f, c, r, be, log = rig(tmp)
    r._terminate_session("impl-t1-a3")
    assert be.terminated == ["impl-t1-a3"], "pane close is still the first stop"
    assert "impl-t1-a3" in aborted(log), \
        "the server-side abort hook must run for the same session"


def t_retire_agent_runs_hook(tmp):
    f, c, r, be, log = rig(tmp)
    r._retire_agent("rev-t1-abc123", {})
    assert "rev-t1-abc123" in aborted(log), \
        "retiring an agent must reach the server too"


def t_sweep_runs_hook(tmp):
    # the amend scenario: a live session whose lease is gone is swept;
    # the sweep must not stop at the pane
    f, c, r, be, log = rig(tmp, live_sessions=["rev-zz9-abc123"])
    reconcile(c, be, supervisor=r.sup)
    assert "rev-zz9-abc123" in be.terminated, "stale session terminated"
    assert "rev-zz9-abc123" in aborted(log), \
        "the stale sweep must abort the server-side session"


def t_abort_cli(tmp):
    f, c, r, be, log = rig(tmp)
    p = subprocess.run([sys.executable, str(REPO / "bin" / "codic-fleet"),
                        "--codic", str(f.root), "abort", "impl-orphan-9"],
                       capture_output=True, text=True, timeout=120)
    assert p.returncode == 0, f"{p.returncode}: {p.stdout} {p.stderr}"
    assert "impl-orphan-9" in aborted(log), \
        f"the repair verb must run the hook: {p.stdout}"


def t_no_hook_configured(tmp):
    f, c, r, be, log = rig(tmp, hook=False)
    r._terminate_session("impl-t2-a1")   # must not raise
    assert be.terminated == ["impl-t2-a1"]
    assert not log.exists(), "no hook configured, nothing ran"


if __name__ == "__main__":
    for fn in [t_terminate_session_runs_hook, t_retire_agent_runs_hook,
               t_sweep_runs_hook, t_abort_cli, t_no_hook_configured]:
        check(fn.__name__, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        sys.exit(1)
    print("\nALL PASSED")
