#!/usr/bin/env python3
"""Re-dispatch after worker.end must record a NEW worker.start (issue #198).

Live failure: dispatch used op ids derived from the agent name
(`wstart-<agent>`). After the session's slot was released, re-dispatching
the SAME session name hit journal dedup: _transact replayed the cached
success without recording an event or reserving anything, the runner took
the replay for a granted slot, and launched the pane. Result: live
sessions with no ledger slot, uncounted against role, model, provider and
global limits (5 live panes while usage reported 4).

Fixes:
1. Every dispatch op id carries a per-launch nonce (start AND end):
   dedup protects retries of one dispatch, not the agent name's future.
2. Gone classification requires two consecutive failed observations -
   the reconcile sweep and the finalize fence each keep their own
   counter, so one transient agent-get error neither releases a live
   session's slot nor fences live work.
3. `codic doctor` reports `uncounted_sessions`: a live controller-owned
   session (launch intent present, session alive) with no reservation.

Run: python3 tests/test_op_replay_198.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.capacity import usage_from  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.reconciler import reconcile  # noqa: E402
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
    tmp = Path(tempfile.mkdtemp(prefix="codic-198-"))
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
        # the sweep's live set: what the harness reports THIS pass, so a
        # recovered session clears its miss counter
        return [n for n, s in self.agents.statuses.items() if s != "gone"]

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


def start_events(f):
    from codic.journal import Journal
    return [e for e in Journal(f.events_dir).read() if e.type == "worker.start"]


# -- 1: the replay itself -------------------------------------------------------

def t_redispatch_records_a_new_worker_start(tmp):
    # the live failure: after the sweep released the slot, re-dispatching
    # the same session name replayed the cached worker_start - the pane
    # launched with NO ledger slot, uncounted against every limit
    f, c, r, ag = rig(tmp)
    add(c, "A")
    assert r._scope_tickets() == ["A"]
    name = ag.started[0][0]
    ag.statuses[name] = "gone"
    reconcile(c, r.backend)
    reconcile(c, r.backend)          # two observations confirm the loss
    assert scope_sessions(c) == []
    op = str(r.intents.by_session()[name].get("op_id") or "")
    r.intents.remove(op)             # the dead intent retires
    assert r._scope_tickets() == ["A"], "re-dispatch proceeds"
    assert len(ag.started) == 2, ag.started
    assert scope_sessions(c) == [name], \
        f"the re-dispatch launched uncounted: {c.state().reservations}"
    assert usage_from(c.state()).role.get("architect") == 1
    assert len(start_events(f)) == 2, \
        "the re-dispatch must record a new worker.start event"


# -- 2: one transient miss must not act ------------------------------------------

def t_sweep_requires_two_observations(tmp):
    f, c, r, ag = rig(tmp)
    add(c, "A")
    assert r._scope_tickets() == ["A"]
    name = ag.started[0][0]
    ag.statuses[name] = "gone"
    reconcile(c, r.backend)
    assert scope_sessions(c) == [name], \
        "one transient harness miss must not release a slot"
    reconcile(c, r.backend)
    assert scope_sessions(c) == [], "the second observation releases"


def t_sweep_counter_resets_when_the_session_recovers(tmp):
    # a harness that blinks once and recovers must not release the slot
    # on some later single blink
    f, c, r, ag = rig(tmp)
    add(c, "A")
    assert r._scope_tickets() == ["A"]
    name = ag.started[0][0]
    ag.statuses[name] = "gone"
    reconcile(c, r.backend)
    ag.statuses[name] = "working"    # the harness was lying
    reconcile(c, r.backend)
    ag.statuses[name] = "gone"       # a real loss, but observation #1 again
    reconcile(c, r.backend)
    assert scope_sessions(c) == [name], "the counter must reset on recovery"
    reconcile(c, r.backend)
    assert scope_sessions(c) == []


def t_finalize_requires_two_gone_observations(tmp):
    # fencing live work on one agent-get error is how the incident
    # respawned an uncounted pane: finalize confirms before it fences
    f, c, r, ag = rig(tmp)
    add(c, "A")
    assert r._scope_tickets() == ["A"]
    name = ag.started[0][0]
    ag.statuses[name] = "gone"
    acts = r._finalize_agents()
    assert acts == [], f"one observation must not fence: {acts}"
    assert name in r.intents.by_session(), "the intent survives the doubt"
    assert scope_sessions(c) == [name]
    acts = r._finalize_agents()
    assert name in acts, acts
    assert scope_sessions(c) == [], "the confirmed loss releases the slot"


# -- 3: the doctor invariant -------------------------------------------------------

def t_doctor_reports_uncounted_sessions(tmp):
    # every live controller-owned session must hold a ledger slot: an
    # intent + a live backend session + no reservation is the replay shape
    import contextlib
    import io
    import json
    from types import SimpleNamespace
    from codic_fleet.cli import cmd_doctor
    f, c, r, ag = rig(tmp)
    add(c, "A")
    assert r._scope_tickets() == ["A"]
    # the replay shape, simulated: a live session with an intent and no
    # reservation (pidfile for the mock backend, our own pid = alive)
    f.sessions_dir.mkdir(parents=True, exist_ok=True)
    (f.sessions_dir / "ghost-a.pid").write_text(str(os.getpid()))
    r.intents.record("replay-ghost", kind="scope", ticket="A",
                     session="ghost-a", cmd=["true"], cwd=str(f.repo),
                     env={})
    f.capacity_path.write_text(
        f.capacity_path.read_text().replace(
            "[pool]", '[harness]\nbackend = "mock"\n[pool]'))
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = cmd_doctor(f, SimpleNamespace(lease_ttl=3600, now=None))
    assert rc == 0, buf.getvalue()
    rep = json.loads(buf.getvalue())
    assert "ghost-a" in rep.get("uncounted_sessions", []), rep.get("uncounted_sessions")


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_"):
            check(name, fn)
    print("ALL PASSED" if not FAILURES else f"\nFAILED ({len(FAILURES)}):")
    for x in FAILURES:
        print(f"  - {x}")
    sys.exit(1 if FAILURES else 0)
