#!/usr/bin/env python3
"""Scope-clone orphans and the metered fallback (issue #192).

Live failure: a scope session's agent died, the runner re-dispatched,
and the cleanup path deleted the scope clone while its pane was still
open. The pane lost its project directory, fell back to the operator's
global opencode config (a metered provider the fleet never
provisioned), and the relaunch loop pressed Enter on it every tick -
the loop could not detect the fallback because the agent name still
matched.

Fixes:
1. `_write_agent_model` fails closed: no bound agent_model -> RuntimeError
   (a missing pin IS the global fallback), refused at every call site.
2. `_reconcile_scope_sessions(scope_tag)` runs BEFORE the clone is
   deleted: it stops agents whose cwd is the scope clone and closes
   panes found by cwd prefix (orphan panes carry no reliable agent
   name).
3. Reviewer/approver launches refuse (worker_end + blocked note) when
   the pin cannot be written - no cwd fallback launch.

Run: python3 tests/test_scope_orphan_192.py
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
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}

FAILURES: list[str] = []

_BASE = """
[pool]
global = 8
[providers.p]
available = true
quota = "available"
[models.cheap]
family = "c"
provider = "p"
cost = "free"
agent_model = "local/cheap"
[models.arc]
family = "af"
provider = "p"
cost = "free"
{arc_pin}
[roles.implementer]
models = ["cheap"]
[roles.reviewer]
models = ["arc"]
independent_of = ["implementer"]
[roles.approver]
models = ["arc"]
independent_of = ["implementer", "reviewer"]
[roles.architect]
models = ["arc"]
[qualification]
required = false
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""
CAP = _BASE.format(arc_pin='agent_model = "local/arc"')
CAP_NOPIN = _BASE.format(arc_pin="")   # arc unbound: reviewer must refuse


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-192-"))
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


class FakeAgents:
    def __init__(self):
        self.statuses: dict[str, str] = {}
        self.cwds: dict[str, str] = {}
        self.panes: dict[str, str] = {}
        self.closed_panes: list[str] = []
        self.stopped: list[str] = []
        self.started: list[tuple[str, str, str, str]] = []

    def start(self, name, kind, cwd, args=None, label=""):
        self.started.append((name, kind, str(cwd), label))
        self.statuses[name] = "working"
        self.cwds[name] = str(cwd)
        self.panes[f"pane-{name}"] = str(cwd)
        return f"%{len(self.started)}"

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

    def list(self):
        return {n: {"cwd": self.cwds.get(n, "")}
                for n, s in self.statuses.items() if s != "gone"}

    def panes_with_cwd(self, prefix):
        return [p for p, cwd in self.panes.items() if cwd.startswith(prefix)]

    def close_pane(self, pane):
        self.closed_panes.append(pane)
        self.panes.pop(pane, None)


class FakeBackend:
    name = "herdr"

    def __init__(self, agents):
        self.agents = agents

    def available(self):
        return True

    def list_sessions(self):
        return []

    def live(self, name):
        return self.agents.live(name)

    def terminate(self, name):
        self.agents.stop(name)

    def launch(self, session, cmd, cwd, env):
        pass


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def rig(tmp, cap=CAP):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(cap)
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    ag = FakeAgents()
    r = Runner(c, FakeBackend(ag), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    return f, c, r, ag


def add(c, tid="A"):
    c.add_ticket(f"add-{tid}", tid, title="t", role="implementer",
                 question="Q?", acceptance="ok", files=["a.py"], deps=[],
                 actor=MAINT)


# -- 1: the pin fails closed ------------------------------------------------------

def t_unbound_model_refuses_launch(tmp):
    f, c, r, ag = rig(tmp)
    d = tmp / "clone"
    d.mkdir()
    r._write_agent_model(d, "arc")          # bound: writes the pin
    assert (d / "opencode.json").exists()
    f2 = Codic(tmp / ".codic2")
    f2.ensure()
    f2.capacity_path.write_text(CAP_NOPIN)
    r2 = Runner(Controller(f2), FakeBackend(FakeAgents()), cwd=str(f2.repo),
                bin_path=str(REPO / "bin" / "codic"))
    d2 = tmp / "clone2"
    d2.mkdir()
    try:
        r2._write_agent_model(d2, "arc")    # unbound: refuse, never skip
        raise AssertionError("unbound agent_model must raise, not skip")
    except RuntimeError as e:
        assert "refusing to launch without a project pin" in str(e), e
    assert not (d2 / "opencode.json").exists()


# -- 2: orphan panes are closed before the clone is deleted ----------------------

def t_orphan_pane_closed_before_recreate(tmp):
    f, c, r, ag = rig(tmp)
    add(c)
    assert r._scope_tickets() == ["A"]
    name = ag.started[0][0]
    scope_dir = ag.cwds[name]
    assert scope_dir.endswith("/state/reviews/scope-a")
    # the agent dies and its PANE survives; the intent retires (the live
    # failure): re-dispatch must close the pane BEFORE deleting the clone
    ag.statuses[name] = "gone"
    r._retire_agent(name, r.intents.by_session()[name])
    assert not Path(scope_dir).exists(), "clone retired with the intent"
    assert ag.panes, "pane outlives the clone"
    # the slot is still reserved by the dead session - in production the
    # reconcile sweep releases it before the scope phase runs (#195);
    # worker_start would refuse the reused session name until then.
    # #198: two consecutive observations confirm the loss.
    from codic_fleet.reconciler import reconcile
    reconcile(c, r.backend)
    reconcile(c, r.backend)
    assert r._scope_tickets() == ["A"], "re-dispatch proceeds"
    assert f"pane-{name}" in ag.closed_panes, \
        f"orphan pane not closed: {ag.closed_panes}"
    assert len(ag.started) == 2, ag.started   # session name is deterministic;
    assert Path(ag.started[-1][2]).exists(), "new clone exists"  # a new launch


def t_sweep_stops_sessions_on_the_retired_clone(tmp):
    # the sweep runs only when dispatch proceeds with no live intent; an
    # agent still sitting on the clone the runner is about to delete is
    # exactly what must not survive onto the global config
    f, c, r, ag = rig(tmp)
    add(c)
    r._scope_tickets()
    name = ag.started[0][0]
    r._reconcile_scope_sessions("scope-a")
    assert name in ag.stopped, ag.stopped
    assert f"pane-{name}" in ag.closed_panes, ag.closed_panes


# -- 3: reviewer refuses without a pin -------------------------------------------

def t_reviewer_refuses_without_pin(tmp):
    f, c, r, ag = rig(tmp, CAP_NOPIN)
    add(c, "R")
    cl = c.claim("cl-R", "R", worker="w1", actor=IMPL)
    c.submit("s-R", "R", worker="w1", lease_epoch=cl.result["lease_epoch"],
             commit="c1", evidence="ev", actor=IMPL)
    launched = r._dispatch_reviews_native()
    assert launched == [], f"no pin, no launch: {launched}"
    assert not any(k == "reviewer" for _, k, _, _ in ag.started), ag.started
    rep = r.tick()
    assert "agent_model" in rep["blocked"].get("review", ""), rep["blocked"]


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_"):
            check(name, fn)
    print("ALL PASSED" if not FAILURES else f"\nFAILED ({len(FAILURES)}):")
    for x in FAILURES:
        print(f"  - {x}")
    sys.exit(1 if FAILURES else 0)
