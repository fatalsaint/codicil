#!/usr/bin/env python3
"""Lease continuity across agent sessions (issue #161).

A native agent session blocks the harness for its whole attempt; nothing
renewed the lease, so an over-length attempt lost its lease mid-work and the
agent's final commit became invisible - the journal's next entry was simply a
fresh claim. Now the runner renews while the session is proven alive, the TTL
is configurable, and committed-but-never-submitted work is recorded as
`work.orphaned` with its sha and raised as a decision.

Run: python3 tests/test_lease_161.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import blockers  # noqa: E402
from codic.controller import Controller  # noqa: E402
from codic.journal import Journal  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
CONT = {"role": "controller", "id": "test"}

CAP = """
[pool]
global = 4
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
[roles.reviewer]
models = ["cheap"]
independent_of = ["implementer"]
[roles.approver]
models = ["cheap"]
independent_of = ["implementer", "reviewer"]
[roles.integrator]
models = ["cheap"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-lc-"))
    try:
        fn(tmp)
        print(f"  ok  {name}")
    except AssertionError as e:
        FAILURES.append(f"{name}: {e}")
        print(f"  FAIL {name}: {e}")
    except Exception as e:  # noqa: BLE001
        FAILURES.append(f"{name}: unexpected {type(e).__name__}: {e}")
        print(f"  ERR  {name}: {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


class FakeAgents:
    def __init__(self, **statuses):
        self.statuses = dict(statuses)

    def status(self, name):
        return self.statuses.get(name, "gone")

    def live(self, name):
        return self.statuses.get(name) not in (None, "gone")


class FakeBackend:
    name = "herdr"

    def __init__(self, agents):
        self.agents = agents

    def available(self):
        return True


def rig(tmp, cap_extra=""):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP + cap_extra)
    c = Controller(f)
    agents = FakeAgents()
    r = Runner(c, FakeBackend(agents), cwd=str(tmp / "repo"),
               bin_path=str(REPO / "bin" / "codic"))
    c.add_ticket("add-A", "A", title="t", role="implementer", question="Q?",
                 acceptance="true", files=["a.py"], deps=[], actor=MAINT)
    return f, c, r, agents


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True,
                          text=True).stdout.strip()


def clone_with_work(tmp, *, extra_commit=True):
    """A bare attempt clone: base commit, optionally one commit ahead."""
    repo = tmp / "repo"
    repo.mkdir()
    git("init", "-q", "-b", "main", str(repo))
    git("-C", str(repo), "config", "user.email", "t@t")
    git("-C", str(repo), "config", "user.name", "t")
    (repo / "seed.txt").write_text("s\n")
    git("-C", str(repo), "add", ".")
    git("-C", str(repo), "commit", "-qm", "base")
    base = git("-C", str(repo), "rev-parse", "HEAD")
    if extra_commit:
        (repo / "work.txt").write_text("the hour of work\n")
        git("-C", str(repo), "add", ".")
        git("-C", str(repo), "commit", "-qm", "ticket A: the work")
        sha = git("-C", str(repo), "rev-parse", "HEAD")
    else:
        sha = ""
    return str(repo), base, sha


def claim(r, c):
    out = c.claim("cl-A", "A", worker="w-a", actor=IMPL)
    return int(out.result["lease_epoch"])


def intent(r, cwd, base, epoch):
    r.intents.record("launch-A-1", kind="worker", ticket="A", session="w-a",
                     cmd=[], cwd=cwd,
                     env={"model": "cheap", "worker": "w-a", "base": base},
                     lease_epoch=epoch)


def events(f):
    return Journal(f.events_dir).read()


# -- configurable TTL -----------------------------------------------------------

def t_ttl_configurable(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    assert Controller(f).lease_ttl == 3600           # unchanged default
    f.capacity_path.write_text(CAP + "\n[harness]\nlease_ttl_secs = 14400\n")
    assert Controller(f).lease_ttl == 14400          # operator raises it
    assert Controller(f, lease_ttl_secs=10).lease_ttl == 10   # explicit wins


# -- renewal while alive ----------------------------------------------------------

def t_live_session_renews_lease(tmp):
    f, c, r, ag = rig(tmp)
    epoch = claim(r, c)
    cwd, base, _ = clone_with_work(tmp)
    intent(r, cwd, base, epoch)
    ag.statuses["w-a"] = "working"
    r._finalize_agents()
    hbs = [e for e in events(f) if e.type == "ticket.heartbeat"]
    assert len(hbs) == 1, [e.type for e in events(f)]
    assert hbs[0].payload["lease_epoch"] == epoch
    # same window: deduped, no event storm
    r._finalize_agents()
    assert len([e for e in events(f) if e.type == "ticket.heartbeat"]) == 1
    # idle sessions are alive too (issue's sessions ended on their own)
    ag.statuses["w-a"] = "idle"
    r._finalize_agents()
    # a gone session gets no renewal; it gets the protocol failure
    ag.statuses["w-a"] = "gone"
    r._finalize_agents()
    r._finalize_agents()   # #198: two observations confirm the loss
    t = c.state().get("A")
    assert t.status == "proposed", t.status


def t_no_renewal_for_other_stages(tmp):
    f, c, r, ag = rig(tmp)
    epoch = claim(r, c)
    cwd, base, _ = clone_with_work(tmp)
    r.intents.record("launch-A-1", kind="scope", ticket="A", session="arch-a",
                     cmd=[], cwd=cwd, env={"model": "cheap"}, lease_epoch=0)
    ag.statuses["arch-a"] = "working"
    r._finalize_agents()
    assert not [e for e in events(f) if e.type == "ticket.heartbeat"]


# -- orphaned work is recorded ------------------------------------------------------

def t_gone_with_commit_records_orphan(tmp):
    f, c, r, ag = rig(tmp)
    epoch = claim(r, c)
    cwd, base, sha = clone_with_work(tmp)
    intent(r, cwd, base, epoch)
    ag.statuses["w-a"] = "gone"
    r._finalize_agents()
    r._finalize_agents()   # #198: two observations confirm the loss
    t = c.state().get("A")
    assert t.orphaned["commit"] == sha, t.orphaned
    assert t.orphaned["lease_epoch"] == epoch
    orph = [e for e in events(f) if e.type == "work.orphaned"]
    assert len(orph) == 1 and orph[0].payload["commit"] == sha
    # the attempt still fences normally
    assert t.status == "proposed", t.status
    # decision names the commit so the hour is not invisible
    ds = blockers.compute(c.state(), capacity=c.capacity, policy=c.policy,
                          laws_list=[], objectives_declared={})
    wo = [d for d in ds if d["kind"] == "work_orphaned"]
    assert wo and wo[0]["tickets"] == ["A"], ds
    assert sha[:12] in wo[0]["reason"]
    # projection surfaces it (status reads this)
    assert t.projection()["orphaned_commit"]["commit"] == sha


def t_orphan_survives_lease_expiry(tmp):
    f, c, r, ag = rig(tmp)
    epoch = claim(r, c)
    cwd, base, sha = clone_with_work(tmp)
    intent(r, cwd, base, epoch)
    c.lease_expire("lx-A", "A", lease_epoch=epoch,
                   actor={"role": "controller", "id": "reconcile"})
    ag.statuses["w-a"] = "gone"
    r._finalize_agents()          # fence refuses attempt.fail; the work lands
    r._finalize_agents()          # #198: confirmed
    t = c.state().get("A")
    assert t.orphaned["commit"] == sha, t.orphaned
    orph = [e for e in events(f) if e.type == "work.orphaned"]
    assert len(orph) == 1
    assert [e for e in events(f) if e.type == "attempt.fail"] == []


def t_no_commit_no_orphan(tmp):
    f, c, r, ag = rig(tmp)
    epoch = claim(r, c)
    cwd, base, _ = clone_with_work(tmp, extra_commit=False)
    intent(r, cwd, base, epoch)
    ag.statuses["w-a"] = "gone"
    r._finalize_agents()
    assert c.state().get("A").orphaned == {}
    assert not [e for e in events(f) if e.type == "work.orphaned"]


def t_missing_clone_never_crashes(tmp):
    f, c, r, ag = rig(tmp)
    epoch = claim(r, c)
    intent(r, str(tmp / "gone-dir"), "0" * 40, epoch)
    ag.statuses["w-a"] = "gone"
    r._finalize_agents()
    r._finalize_agents()   # #198: two observations confirm the loss
    assert c.state().get("A").orphaned == {}
    assert c.state().get("A").status == "proposed"


def t_replay_survives(tmp):
    f, c, r, ag = rig(tmp)
    epoch = claim(r, c)
    cwd, base, sha = clone_with_work(tmp)
    intent(r, cwd, base, epoch)
    ag.statuses["w-a"] = "gone"
    r._finalize_agents()
    r._finalize_agents()   # #198: two observations confirm the loss
    fresh = Controller(f)
    assert fresh.state().get("A").orphaned["commit"] == sha


if __name__ == "__main__":
    for name, fn in [
        ("TTL configurable", t_ttl_configurable),
        ("live session renews lease", t_live_session_renews_lease),
        ("no renewal for other stages", t_no_renewal_for_other_stages),
        ("gone with commit records orphan", t_gone_with_commit_records_orphan),
        ("orphan survives lease expiry", t_orphan_survives_lease_expiry),
        ("no commit no orphan", t_no_commit_no_orphan),
        ("missing clone never crashes", t_missing_clone_never_crashes),
        ("replay survives", t_replay_survives),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
