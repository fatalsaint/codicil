#!/usr/bin/env python3
"""Planned-outage idle accounting (#270) and deterministic launch halts (#271).

#270: a device window (or operator drain) that stops the resource serving an
agent's model makes the agent go quiet for a PLANNED, journalled reason. The
idle sweep must not send a doomed correction prompt or fence the attempt for
it: the grace clocks pause while the outage is up and restart when the
resource is usable again. Lease fencing, gone-session fencing, and reconciler
expiry are untouched.

#271: a launch failure that repeats identically for identical inputs (E2BIG:
argument list too long) must not retry forever. It bumps the stage guard
(bounded retries, then the stage stops re-dispatching), opens one visible
decision, and is re-armed by `codic attempts clear` (clear_stage_guards) or
an evidence change.

Run: python3 tests/test_idle_and_halt_270.py
"""
from __future__ import annotations

import errno
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

import codic_fleet  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner, clear_stage_guards  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "t"}
FAILURES: list[str] = []

CAP = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
depends_on = ["svc"]
[models.free]
family = "f"
provider = "p"
cost = "free"
agent_model = "local/pinned"
[roles.implementer]
models = ["free"]
[roles.architect]
models = ["free"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
[qualification]
required = false
[harness]
idle_grace_secs = 1
correction_grace_secs = 1
device_resource = "dev0"
[resources.svc]
[resources.dev0]
exclusive = true
window_scoped = true
drains = ["svc"]
recovery_deadline_secs = 30
"""


class FakeAgents:
    def __init__(self):
        self.state = "idle"
        self.prompts: list[tuple[str, str]] = []
        self.stopped: list[str] = []

    def status(self, name):
        return self.state

    def prompt(self, name, text, **kw):
        self.prompts.append((name, text))

    def live(self, name):
        return self.state != "gone"

    def stop(self, name):
        self.stopped.append(name)


class FakeBackend:
    name = "herdr"

    def __init__(self):
        self.agents = FakeAgents()

    def available(self):
        return True

    def list_sessions(self):
        return []

    def live(self, name):
        return self.agents.live(name)

    def terminate(self, name):
        pass

    def launch(self, session, cmd, cwd, env):
        pass


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-ih270-"))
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
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    codic_fleet.install(c)
    be = FakeBackend()
    r = Runner(c, be, cwd=str(f.repo), bin_path=str(REPO / "bin" / "codic"))
    return f, c, r, be


def scope_session(r, tid="T1"):
    """A proposed ticket with a live idle architect (scope) session whose
    model depends on the drained service."""
    r_c = r.c
    r_c.add_ticket(f"add-{tid}", tid, title=tid, role="architect",
                   question="Q?", acceptance="true", files=[f"{tid}.py"],
                   deps=[], actor=MAINT)
    r.intents.record(f"i-{tid}", kind="scope", ticket=tid,
                     session=f"arch-{tid.lower()}", cmd=[], cwd="",
                     env={"model": "free"}, lease_epoch=0)


def t_outage_pauses_idle_clock(tmp):
    f, c, r, be = rig(tmp)
    scope_session(r)
    r._finalize_agents()                       # idle_since starts
    c.resource_drain("dr-1", "svc", actor=MAINT)
    time.sleep(1.2)
    r._finalize_agents()                       # paused tick
    time.sleep(1.2)
    r._finalize_agents()                       # still paused
    assert not be.agents.prompts, \
        "a planned outage must not trigger the correction prompt"
    lc = r._lc_read("arch-t1")
    assert lc.get("idle_since") and not lc.get("nudged_at")
    c.resource_resume("rs-1", "svc", actor=MAINT)
    time.sleep(1.2)
    r._finalize_agents()                       # clock restarted past grace
    assert be.agents.prompts, \
        "after the outage clears, the grace clock must restart and the " \
        "normal correction path must run"
    assert r._lc_read("arch-t1").get("nudged_at")


def t_window_lane_drain_pauses_clock(tmp):
    f, c, r, be = rig(tmp)
    scope_session(r, "T2")
    assert r._planned_outage({"model": "free"}) == "", \
        "no outage while nothing is drained and no window is open"
    # a device ticket opens an execution-scoped window on the lane whose
    # drains include svc - the serving resource goes down for the duration
    c.add_ticket("add-T9", "T9", title="dev", role="implementer",
                 question="Q?", acceptance="true", files=["T9.py"], deps=[],
                 requires_device=True, actor=MAINT)
    ep = c.claim("cl-T9", "T9", worker="w-T9", session="w-T9",
                 actor=IMPL).result["lease_epoch"]
    c.window_open("wo-1", "T9", resource="dev0", worker="w-T9",
                  lease_epoch=ep, actor=IMPL)
    assert r._planned_outage({"model": "free"}) == "svc", \
        "an open window on a lane whose drains cover the dependency marks " \
        "that dependency drained in the same event (#276), so the outage " \
        "is named by the drained dependency"
    c.window_close("wc-1", "T9", resource="dev0", worker="w-T9",
                   lease_epoch=ep, actor=IMPL)
    assert r._planned_outage({"model": "free"}) == ""


def t_gone_session_still_fences_during_outage(tmp):
    f, c, r, be = rig(tmp)
    scope_session(r, "T3")
    c.resource_drain("dr-1", "svc", actor=MAINT)
    be.agents.state = "gone"
    r._finalize_agents()    # first miss: not fenced yet (#198)
    assert "arch-t3" in r.intents.by_session()
    r._finalize_agents()    # confirmed: fenced despite the outage
    assert "arch-t3" not in r.intents.by_session(), \
        "a planned outage pauses inactivity accounting, never gone-session " \
        "fencing"


def t_halt_classification_and_clear(tmp):
    f, c, r, be = rig(tmp)
    c.add_ticket("add-T4", "T4", title="t", role="implementer",
                 question="Q?", acceptance="true", files=["T4.py"], deps=[],
                 actor=MAINT)
    t = c.state().tickets["T4"]
    e2big = OSError(errno.E2BIG, "Argument list too long")
    assert r._launch_deterministic(e2big)
    assert not r._launch_deterministic(RuntimeError("transient"))
    assert not r._launch_deterministic(OSError(errno.EIO, "disk"))
    assert not r._stage_guarded("review", t)
    for _ in range(3):
        assert r._launch_halt("review", t, e2big)
    assert r._stage_guarded("review", t), \
        "identical deterministic failures must bound (then stop) retries"
    dec = c.state().decisions.get("launch-halt:review:T4")
    assert dec and dec.get("status") == "open", \
        "the halt must be a visible decision, not a silent loop"
    assert not r._launch_halt("review", t, RuntimeError("x")), \
        "transient failures stay on the existing retry path"
    assert clear_stage_guards(f, "T4") == 1
    assert not r._stage_guarded("review", t), \
        "codic attempts clear re-arms a halted stage"


if __name__ == "__main__":
    for fn in [t_outage_pauses_idle_clock,
               t_window_lane_drain_pauses_clock,
               t_gone_session_still_fences_during_outage,
               t_halt_classification_and_clear]:
        check(fn.__name__, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        sys.exit(1)
    print("\nALL PASSED")
