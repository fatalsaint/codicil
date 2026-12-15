#!/usr/bin/env python3
"""Orphaned implementing tickets (issue #135).

A worker that committed and exited while its intent was gone previously
stranded the ticket: no submit, no fence, no blocker, silent idle. Guards:
(a) a refused protocol transition keeps the intent and notes the orphan;
(b) a confirmed-gone pointerless session is finalized from its worktree -
committed work submits, absent work fences; (c) an unprovable (alive or
unknown) session is never seized, only surfaced; (d) notes clear when the
pointer returns or the attempt is superseded.

Run: python3 tests/test_worker_orphan.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import blockers, laws

from codic_fleet import worktree  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner, read_orphans  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}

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
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-orphan-"))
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
    def __init__(self, **statuses):
        self.statuses = dict(statuses)
        self.stopped: list[str] = []

    def status(self, name):
        return self.statuses.get(name, "gone")

    def live(self, name):
        return self.statuses.get(name) not in (None, "gone")

    def stop(self, name):
        self.stopped.append(name)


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


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def rig(tmp, **statuses):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    agents = FakeAgents(**statuses)
    r = Runner(c, FakeBackend(agents), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    return f, c, r, agents


def claim(c, tid="A", session="impl-a-a1"):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance="true", files=[f"src/{tid}.py"],
                 deps=[], actor=MAINT)
    c.claim(f"cl-{tid}", tid, worker=f"w-{tid}", actor=IMPL, session=session)
    return c.state().get(tid).lease_epoch


def make_clone(f, tid, epoch, *, work: bool):
    clone = worktree.path_for(f.repo, tid, epoch)
    clone.parent.mkdir(parents=True, exist_ok=True)
    git(f.repo, "clone", "-q", str(f.repo), str(clone))
    git(clone, "checkout", "-q", "-B", worktree.branch_for(tid, epoch))
    if work:
        (clone / "src").mkdir(exist_ok=True)
        (clone / "src" / f"{tid}.py").write_text("def go(): return 1\n")
        git(clone, "add", "src")
        git(clone, "-c", "user.email=t@e", "-c", "user.name=t",
            "commit", "-qm", "ticket work")
        # the run log is collected into the evidence by finalize_implement
        # and removed from the tree - it is untracked while the agent runs
        (clone / ".codic-evidence.md").write_text("tested tip; all gates pass\n")
    return clone


def blocker_kinds(f, c):
    out = blockers.compute(c.state(), capacity=c.capacity, policy=c.policy,
                           laws_list=laws.load(f.laws_dir),
                           objectives_declared=[],
                           worker_orphans=read_orphans(f))
    return {d["kind"]: d for d in out}


# -- (a) refused transition keeps the pointer -------------------------------

def t_refused_transition_keeps_intent_and_surfaces(tmp):
    f, c, r, ag = rig(tmp, **{"impl-a-a1": "gone"})
    epoch = claim(c)
    r.intents.record("launch-A-1", kind="worker", ticket="A",
                     session="impl-a-a1", cmd=[], cwd=str(tmp / "clone"),
                     env={"worker": "w-ghost"}, lease_epoch=epoch)
    r._finalize_agents()   # #198: first observation, no action yet
    acts = r._finalize_agents()
    assert "impl-a-a1" in acts
    t = c.state().get("A")
    assert t.status == "implementing", t.status      # fence refused
    assert r.intents.read(), "refused transition must NOT delete the pointer"
    note = read_orphans(f).get(f"A|e{epoch}")
    assert note and "refused" in note["reason"], read_orphans(f)
    kinds = blocker_kinds(f, c)
    assert "worker_orphaned" in kinds, list(kinds)
    # bounded retries: at the guard cap the dead intent retires, and the
    # orphan sweep takes over - the condition is never silently dropped,
    # it converges to a fence
    for _ in range(r.GUARD_CAP):
        r._finalize_agents()
    assert not r.intents.read(), "guarded dead intent must retire"
    r._finalize_agents()
    t = c.state().get("A")
    assert t.status == "proposed", t.status          # swept to a fence
    assert read_orphans(f) == {}, read_orphans(f)
    assert "worker_orphaned" not in blocker_kinds(f, c)


def t_accepted_transition_retires_intent(tmp):
    f, c, r, ag = rig(tmp, **{"impl-a-a1": "gone"})
    epoch = claim(c)
    r.intents.record("launch-A-1", kind="worker", ticket="A",
                     session="impl-a-a1", cmd=[], cwd=str(tmp / "clone"),
                     env={}, lease_epoch=epoch)
    r._finalize_agents()
    r._finalize_agents()   # #198: two observations confirm the loss
    t = c.state().get("A")
    assert t.status == "proposed", t.status          # fenced normally
    assert not r.intents.read()
    assert read_orphans(f) == {}                     # nothing to surface


# -- (b) gone pointerless session recovers from the worktree ----------------

def t_gone_orphan_with_work_submits(tmp):
    f, c, r, ag = rig(tmp, **{"impl-a-a1": "gone"})
    epoch = claim(c)
    clone = make_clone(f, "A", epoch, work=True)
    sha = git(clone, "rev-parse", "HEAD").stdout.strip()
    acts = r._finalize_agents()
    assert "orphan-finalize:A" in acts, acts
    t = c.state().get("A")
    assert t.status == "review_ready", t.status
    assert t.commit == sha[:40] and t.commit, t.commit
    assert read_orphans(f) == {}, read_orphans(f)
    # the journal keeps the evidence digest; the run.md text rides inside
    # the digested payload (verified against the digest, not stored inline)
    assert t.evidence and len(t.evidence) == 64, t.evidence


def t_gone_orphan_without_work_fences(tmp):
    f, c, r, ag = rig(tmp, **{"impl-a-a1": "gone"})
    epoch = claim(c)
    make_clone(f, "A", epoch, work=False)
    acts = r._finalize_agents()
    assert "orphan-finalize:A" in acts, acts
    t = c.state().get("A")
    assert t.status == "proposed", t.status          # substantive fence
    assert t.repairs == 1
    assert read_orphans(f) == {}


# -- (c) an unprovable session is surfaced, never seized --------------------

def t_idle_untracked_blocks_only(tmp):
    f, c, r, ag = rig(tmp, **{"impl-a-a1": "idle"})
    epoch = claim(c)
    acts = r._finalize_agents()
    assert "orphan:A" in acts, acts
    assert not ag.stopped, "an unproven session must never be touched"
    t = c.state().get("A")
    assert t.status == "implementing", t.status
    note = read_orphans(f).get(f"A|e{epoch}")
    assert note and "idle" in note["reason"], note
    assert "worker_orphaned" in blocker_kinds(f, c)


def t_pointer_returned_clears_note(tmp):
    f, c, r, ag = rig(tmp, **{"impl-a-a1": "idle"})
    epoch = claim(c)
    r._finalize_agents()
    assert "worker_orphaned" in blocker_kinds(f, c)
    # crash recovery records the launch intent again: pointer restored
    r.intents.record("launch-A-1", kind="worker", ticket="A",
                     session="impl-a-a1", cmd=[], cwd=str(tmp / "clone"),
                     env={}, lease_epoch=epoch)
    acts = r._finalize_agents()
    assert "orphan:A" not in acts, acts
    assert read_orphans(f) == {}, read_orphans(f)


def t_note_dies_with_the_attempt(tmp):
    f, c, r, ag = rig(tmp, **{"impl-a-a1": "idle"})
    epoch = claim(c)
    r._finalize_agents()
    assert read_orphans(f)
    # maintainer requeues: the note belongs to epoch N and must not follow
    c.cancel(f"cx-A", "A", reason="abandoned", actor=MAINT)
    r._finalize_agents()
    assert read_orphans(f) == {}, read_orphans(f)


if __name__ == "__main__":
    for name, fn in [
        ("refused transition keeps intent and surfaces", t_refused_transition_keeps_intent_and_surfaces),
        ("accepted transition retires intent", t_accepted_transition_retires_intent),
        ("gone orphan with work submits", t_gone_orphan_with_work_submits),
        ("gone orphan without work fences", t_gone_orphan_without_work_fences),
        ("idle untracked blocks only", t_idle_untracked_blocks_only),
        ("pointer returned clears note", t_pointer_returned_clears_note),
        ("note dies with the attempt", t_note_dies_with_the_attempt),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
