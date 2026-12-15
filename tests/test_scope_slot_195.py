#!/usr/bin/env python3
"""Scope worker slots must not leak (issue #195).

Live failure: after the FIRST qualification completed, the architect's
worker slot stayed reserved forever - nothing on the qualification path
recorded worker.end, and the reconcile sweep did not know the "scope"
kind. With roles.architect.limit = 1 every later worker_start was
refused ("role architect at concurrency limit 1"), qualification never
ran again, and the fleet deadlocked: implementation admission requires
qualification, qualification required the leaked slot. Restarting did
not help - usage is recomputed from the durable ledger.

Fixes:
1. _finalize_agents releases the scope slot when the qualification
   lands (worker_end, actor architect).
2. The reconcile dead-session sweep covers kind "scope": any scope
   reservation whose session is not live is released - crash, fenced
   protocol failure, or retired intent alike.

Run: python3 tests/test_scope_slot_195.py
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

MAINT = {"role": "maintainer", "id": "test"}
ARCH = {"role": "architect", "id": "test"}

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
agent_model = "local/cheap"
[models.arc]
family = "af"
provider = "p"
cost = "free"
agent_model = "local/arc"
[roles.implementer]
models = ["cheap"]
limit = 2
[roles.architect]
models = ["arc"]
limit = 1
[qualification]
required = true
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-195-"))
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
        self.statuses[name] = "gone"

    def list(self):
        return {n: {"cwd": self.cwds.get(n, "")}
                for n, s in self.statuses.items() if s != "gone"}

    def panes_with_cwd(self, prefix):
        return [p for p, cwd in self.panes.items() if cwd.startswith(prefix)]

    def close_pane(self, pane):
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


def rig(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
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


def add(c, tid):
    c.add_ticket(f"add-{tid}", tid, title="t", role="implementer",
                 question="Q?", acceptance="ok", files=["a.py"], deps=[],
                 actor=MAINT)


def scope_sessions(c):
    return [s for s, r in c.state().reservations.items()
            if r.get("kind") == "scope"]


# -- 1: qualification releases the slot ----------------------------------------

def t_qualification_landing_releases_the_slot(tmp):
    f, c, r, ag = rig(tmp)
    add(c, "A")
    assert r._scope_tickets() == ["A"]
    name = ag.started[0][0]
    assert scope_sessions(c) == [name], "slot held while the architect works"
    c.ticket_qualify("q-A", "A", by=name, outcome="qualified", actor=ARCH)
    acts = r._finalize_agents()
    assert name in acts, acts
    assert scope_sessions(c) == [], \
        f"qualification landed but the slot leaked: {c.state().reservations}"


def t_limit_one_fleet_does_not_deadlock(tmp):
    # the live failure end to end: limit 1, two tickets, both must get
    # qualified - the second one used to be refused forever
    f, c, r, ag = rig(tmp)
    add(c, "A")
    add(c, "B")
    assert r._scope_tickets() == ["A"]
    name_a = ag.started[0][0]
    c.ticket_qualify("q-A", "A", by=name_a, outcome="qualified", actor=ARCH)
    r._finalize_agents()
    assert r._scope_tickets() == ["B"], \
        "second qualification must dispatch with limit 1"
    name_b = ag.started[-1][0]
    c.ticket_qualify("q-B", "B", by=name_b, outcome="qualified", actor=ARCH)
    r._finalize_agents()
    assert scope_sessions(c) == []
    assert r._scope_tickets() == [], "nothing left to qualify"


# -- 2: the sweep catches the paths finalize cannot ------------------------------

def t_dead_scope_session_swept_by_reconcile(tmp):
    f, c, r, ag = rig(tmp)
    add(c, "A")
    assert r._scope_tickets() == ["A"]
    name = ag.started[0][0]
    # backstop case: the intent is gone (retired by an older build, say)
    # but the reservation survived - the pane dies and nothing else knows
    # the session existed. The sweep releases it from the durable ledger,
    # so even a restart cannot resurrect the leak.
    ag.statuses[name] = "gone"
    op = str(r.intents.by_session()[name].get("op_id") or "")
    r.intents.remove(op)
    reconcile(c, r.backend)
    reconcile(c, r.backend)   # #198: two consecutive observations confirm
    assert scope_sessions(c) == [], \
        f"dead scope session leaked its slot: {c.state().reservations}"


def t_crashed_scope_requalifies_same_tick(tmp):
    # the crash path end to end: two ticks confirm the loss (#198), then
    # reconcile sweeps the slot, finalize retires the dead intent (a
    # refused worker_end must not strand it), and the scope phase
    # re-dispatches
    f, c, r, ag = rig(tmp)
    add(c, "A")
    assert r._scope_tickets() == ["A"]
    name = ag.started[0][0]
    ag.statuses[name] = "gone"
    r.tick()
    r.tick()
    assert len(ag.started) == 2, ag.started   # session name is deterministic
    assert scope_sessions(c) == [name], \
        f"the re-dispatch must hold the slot: {c.state().reservations}"
    assert c.state().get("A").status == "proposed"


def t_doctor_reports_the_leaked_slot(tmp):
    # the ticket's "should also": doctor must surface a worker.start with
    # no worker.end whose session is not live - a stopped runner leaks
    # silently otherwise
    import contextlib
    import io
    import json
    from types import SimpleNamespace
    from codic_fleet.cli import cmd_doctor
    f, c, r, ag = rig(tmp)
    add(c, "A")
    assert r._scope_tickets() == ["A"]
    name = ag.started[0][0]
    ag.statuses[name] = "gone"
    # point doctor at the mock backend, whose session list is empty
    f.capacity_path.write_text(
        f.capacity_path.read_text().replace(
            "[pool]", '[harness]\nbackend = "mock"\n[pool]'))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cmd_doctor(f, SimpleNamespace(lease_ttl=3600, now=None))
    assert rc == 0, buf.getvalue()
    leaked = json.loads(buf.getvalue()).get("leaked_workers")
    assert leaked and leaked[0]["session"] == name \
        and leaked[0]["kind"] == "scope", leaked


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_"):
            check(name, fn)
    print("ALL PASSED" if not FAILURES else f"\nFAILED ({len(FAILURES)}):")
    for x in FAILURES:
        print(f"  - {x}")
    sys.exit(1 if FAILURES else 0)
