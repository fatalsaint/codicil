#!/usr/bin/env python3
"""Source-moved revalidation must not loop dispatch/release (issue #199).

The #195 landed-predicate for scope binds to the CONTRACT digest. A
ticket qualified at the current digest whose qualification REVISION is
older than HEAD (a relevant merge landed) is a revalidation candidate -
but the contract never changed, so `_submission_landed(scope)` said
"landed" and `_finalize_agents` retired the revalidation pane on the
next tick. The revision could never update because the session never
survived a tick: worker.start/worker.end pairs every few seconds,
hundreds of events, the pane visibly opening and closing.

Fix: a scope session whose ticket is a live revalidation candidate is
NOT landed; it survives to record the new revision.

Run: python3 tests/test_revalidation_landed_199.py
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
    tmp = Path(tempfile.mkdtemp(prefix="codic-199-"))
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
        self.stopped: list[str] = []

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
        self.stopped.append(name)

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
    (f.repo / "a.py").write_text("x = 1\n")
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


def head(f):
    return git(f.repo, "rev-parse", "HEAD").stdout.strip()


def qualify(c, f, tid="A", by="arch-a"):
    c.ticket_qualify(f"q-{tid}-{head(f)[:8]}", tid, by=by,
                     outcome="qualified", actor=ARCH,
                     source_revision=head(f))


def scope_sessions(c):
    return [s for s, res in c.state().reservations.items()
            if res.get("kind") == "scope"]


def advance_head(f, path="a.py"):
    (f.repo / path).write_text("x = 2  # interfaces moved\n")
    git(f.repo, "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "merge")


# -- the loop itself --------------------------------------------------------------

def t_revalidation_pane_survives_the_tick(tmp):
    # the live failure: qualified ticket + HEAD move through its sources
    # -> dispatch, then immediate retire, forever. The pane must survive
    # the tick so it can record the new revision.
    f, c, r, ag = rig(tmp)
    add(c)
    assert r._scope_tickets() == ["A"]
    name = ag.started[0][0]
    qualify(c, f, by=name)
    r._finalize_agents()
    assert scope_sessions(c) == [], "qualification landed and released"

    advance_head(f)                       # a relevant merge landed
    assert r._scope_tickets() == ["A"], "revalidation dispatches"
    assert ag.started[-1][0] == name
    rep = r.tick()                        # the tick that used to kill it
    assert name not in rep["finalized"], rep["finalized"]
    assert name in r.intents.by_session(), "the revalidation pane survives"
    assert scope_sessions(c) == [name], "and keeps its slot"
    assert ag.statuses[name] == "working", "not stopped"
    assert len(ag.started) == 2, f"no re-dispatch storm: {ag.started}"


def t_revalidation_completes_and_retires(tmp):
    # re-qualifying at the new revision ends the revalidation: the pane
    # retires and the slot releases - the loop terminates
    f, c, r, ag = rig(tmp)
    add(c)
    assert r._scope_tickets() == ["A"]
    name = ag.started[0][0]
    qualify(c, f, by=name)
    r._finalize_agents()
    advance_head(f)
    assert r._scope_tickets() == ["A"]
    r.tick()
    assert name in r.intents.by_session()
    qualify(c, f, by=name)                # the architect re-qualifies
    acts = r._finalize_agents()
    assert name in acts, acts
    assert scope_sessions(c) == []
    assert r._scope_tickets() == [], "nothing left to revalidate"


def t_unrelated_head_move_does_not_dispatch(tmp):
    # the other half of #179: an unrelated commit must not even open a
    # revalidation pane - and must not retire anything either
    f, c, r, ag = rig(tmp)
    add(c)
    assert r._scope_tickets() == ["A"]
    name = ag.started[0][0]
    qualify(c, f, by=name)
    r._finalize_agents()
    advance_head(f, path="docs.md")       # outside the ticket's scope
    assert r._scope_tickets() == []
    assert len(ag.started) == 1, ag.started


def t_blocked_dependency_deps_cleared_pane_survives(tmp):
    # #202: the qual_requalify dispatch branch - blocked_dependency whose
    # deps have merged. The contract never changed, so the #199 gate
    # missed it and the pane retired next tick: same storm, new trigger.
    f, c, r, ag = rig(tmp)
    add(c, "B")
    add(c, "A")
    c.amend_ticket("dep-A", "A", deps=["B"], actor=MAINT)
    c.ticket_qualify("qB", "B", by="arch-b", outcome="qualified", actor=ARCH)
    # B reaches done the mechanical way: claim, submit, accept, approve,
    # merge - the fleet's real path
    cl = c.claim("cl-B", "B", worker="w-B", actor=MAINT, session="impl-b")
    c.submit("su-B", "B", worker="w-B",
             lease_epoch=cl.result["lease_epoch"], commit="c1",
             evidence="ev", actor=MAINT)
    c.verdict("vd-B", "B", decision="accept", reviewer="rv", review_of="c1",
              model_id="arc", findings=["ok"], actor=MAINT)
    c.approve("ap-B", "B", decision="accept", approver="ap", review_of="c1",
              findings=["ok"], model_id="arc", actor=MAINT)
    c.merge_start("ms-B", "B", actor=MAINT)
    c.merge_complete("mc-B", "B", merge_commit="m1", actor=MAINT)
    assert c.state().get("B").status == "done", c.state().get("B").status
    # A qualified blocked_dependency at the current digest; the dep is
    # done, so qual_requalify is true and the dispatch branch fires
    c.ticket_qualify("qA-block", "A", by="arch-a", outcome="blocked_dependency",
                     reason="waiting on B", actor=ARCH)
    # deps done -> qual_requalify true -> dispatch; the tick that used to
    # kill the pane must leave it alive
    assert r._scope_tickets() == ["A"], "deps-cleared revalidation dispatches"
    name = ag.started[-1][0]
    rep = r.tick()
    assert name not in rep["finalized"], rep["finalized"]
    assert name in r.intents.by_session(), "the revalidation pane survives"
    # re-qualification ends it
    c.ticket_qualify("qA-done", "A", by=name, outcome="qualified",
                     actor=ARCH)
    acts = r._finalize_agents()
    assert name in acts, acts
    assert [s for s, res in c.state().reservations.items()
            if res.get("kind") == "scope"] == []


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_"):
            check(name, fn)
    print("ALL PASSED" if not FAILURES else f"\nFAILED ({len(FAILURES)}):")
    for x in FAILURES:
        print(f"  - {x}")
    sys.exit(1 if FAILURES else 0)
