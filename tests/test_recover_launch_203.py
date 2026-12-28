#!/usr/bin/env python3
"""Recover launch failures must be bounded and visible (issue #203).

Live failure: the integrator pane could not start in a fresh recovery
worktree (herdr agent start readiness timeout at the hardcoded 60s).
Per tick the runner recorded ticket.recover_claim (new resolve_epoch),
worker_start, then swallowed the agents.start exception with no log
line, no blocked note, no counter. T07 burned 295 recover_claims in 25
minutes (resolve_epoch 475) while RECOVER_CAP - bound to integration
attempts, which no launch failure increments - never fired.

Fixes:
1. A failed recover launch bumps the recover guard: at GUARD_CAP the
   stage stops re-dispatching until an evidence change or
   `codic attempts clear` re-arms it. Claims are bounded by the cap,
   not unbounded.
2. The exception is printed like the scope stage ("recover launch
   failed ...") and surfaced in the blocked report.
3. The herdr start readiness timeout is configurable via
   [harness] start_timeout_secs (default 60).

Run: python3 tests/test_recover_launch_203.py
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
from codic_fleet.harness import HerdrAgents  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}

FAILURES: list[str] = []

CAP = """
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
[harness]
idle_grace_secs = 0
correction_grace_secs = 0
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-203-"))
    try:
        fn(tmp)
        print(f"  ok  {name}")
    except AssertionError as e:
        FAILURES.append(f"{name}: {e}")
        print(f"  FAIL {name}: {e}")
    except Exception as e:  # noqa: BLE001
        FAILURES.append(f"{name}: unexpected {type(e).__name__}: {e}")
        print(f"  ERR  {name}: unexpected {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


class BrokenAgents:
    """Every start raises - the herdr readiness timeout shape."""

    def __init__(self):
        self.started: dict[str, str] = {}
        self.prompts: dict[str, str] = {}
        self.labels: dict[str, str] = {}
        self.attempts = 0

    def start(self, name, kind, cwd, args=None, label=""):
        self.attempts += 1
        raise RuntimeError("timeout: timed out waiting for agent startup")

    def status(self, name):
        return "gone"

    def live(self, name):
        return False

    def prompt(self, name, text):
        self.prompts[name] = text

    def press_enter(self, name):
        pass

    def stop(self, name):
        pass

    def list(self):
        return {}


class NativeBackend:
    name = "herdr"

    def __init__(self, agents):
        self.agents = agents

    def available(self):
        return True

    def list_sessions(self):
        return []

    def live(self, name):
        return False

    def terminate(self, name):
        pass


def conflicting_repo(repo: Path, tid: str) -> str:
    """Two commits touching the same file: the merge will conflict."""
    (repo / "same.txt").write_text("base\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    # target head
    (repo / "same.txt").write_text("target\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "target")
    # the accepted implementation on a side commit
    git(repo, "checkout", "-q", "-b", "impl", "HEAD~1")
    (repo / "same.txt").write_text("implementation\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "impl")
    impl = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "-q", "main")
    return impl


def rig(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    c = Controller(f)
    return f, c


def conflicted(f, c, tid="T7"):
    impl = conflicting_repo(f.repo, tid)
    c.add_ticket(f"add-{tid}", tid, title="t", role="implementer",
                 question="Q?", acceptance="ok", files=["same.txt"], deps=[],
                 actor=MAINT)
    cl = c.claim(f"cl-{tid}", tid, worker="w1", actor=MAINT)
    c.submit(f"su-{tid}", tid, worker="w1",
             lease_epoch=cl.result["lease_epoch"], commit=impl,
             evidence="ev", actor=MAINT)
    c.verdict(f"vd-{tid}", tid, decision="accept", reviewer="rv",
              review_of=impl, findings=["ok"], actor=MAINT)
    c.approve(f"ap-{tid}", tid, decision="accept", approver="ap",
              review_of=impl, findings=["ok"], actor=MAINT)
    c.merge_start(f"ms-{tid}", tid, actor=MAINT)
    head = git(f.repo, "rev-parse", "HEAD").stdout.strip()
    c.integration_conflict(f"ic-{tid}", tid, classification="conflict",
                           reason="merge conflict: same.txt", base=head,
                           conflict_paths=["same.txt"], actor=MAINT)
    return impl


# -- 1: the storm is bounded ------------------------------------------------------

def t_launch_failures_are_bounded(tmp):
    f, c = rig(tmp)
    conflicted(f, c)
    ag = BrokenAgents()
    r = Runner(c, NativeBackend(ag), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    for _ in range(10):
        r._recover()
    assert ag.attempts == r.GUARD_CAP, \
        f"launch attempts must stop at the guard cap: {ag.attempts}"
    epochs = int(c.state().get("T7").integration.get("resolve_epoch") or 0)
    # integration_conflict opens at epoch 1; the cap bounds the CLAIMS,
    # not the starting value
    assert epochs <= r.GUARD_CAP + 1, f"resolve_epoch must not storm: {epochs}"


def t_stage_guarded_after_cap(tmp):
    # after the cap the stage stops dispatching; clearing the guard re-arms
    f, c = rig(tmp)
    conflicted(f, c)
    ag = BrokenAgents()
    r = Runner(c, NativeBackend(ag), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    for _ in range(4):
        r._recover()
    t = c.state().get("T7")
    assert r._stage_guarded("recover", t), "the stage must be guarded"
    assert r._recover() == [], "guarded stage dispatches nothing"
    before = ag.attempts
    r._recover()
    assert ag.attempts == before, "no launch attempt while guarded"


# -- 2: the failure is visible ------------------------------------------------------

def t_launch_failure_is_logged_and_blocked(tmp):
    import contextlib
    import io
    f, c = rig(tmp)
    conflicted(f, c)
    ag = BrokenAgents()
    r = Runner(c, NativeBackend(ag), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        rep = r.tick()
    assert "recover launch failed" in err.getvalue(), err.getvalue()
    assert "timeout" in err.getvalue()
    assert "T7" in rep["blocked"].get("recover", ""), rep["blocked"]


# -- 3: the timeout is configurable ---------------------------------------------------

def t_start_timeout_configurable(tmp):
    h = HerdrAgents(workspace="codic")
    assert h.start_timeout_secs == 60, "default stays 60s"
    h2 = HerdrAgents(workspace="codic", start_timeout_secs=300)
    assert h2.start_timeout_secs == 300
    # the timeout reaches the herdr argv in ms (captured, never executed)
    calls = []

    class CP:
        returncode = 0
        stderr = ""
        stdout = '{"result": {"root_pane": {"pane_id": "%1"}}}'

    def fake_run(argv, timeout=120):
        calls.append((list(argv), timeout))
        return CP()
    h2._run = fake_run
    h2._ws = "codic"
    h2.start("int-t7", "omp", str(tmp))
    start = [c for c in calls if c[0][:2] == ["agent", "start"]]
    assert start and start[-1][0][-2:] == ["--timeout", "300000"], calls
    assert start[-1][1] == 360, "wrapper timeout exceeds the readiness wait"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_"):
            check(name, fn)
    print("ALL PASSED" if not FAILURES else f"\nFAILED ({len(FAILURES)}):")
    for x in FAILURES:
        print(f"  - {x}")
    sys.exit(1 if FAILURES else 0)
