#!/usr/bin/env python3
"""Capacity stage charging and reservation sweep gaps (issue #173).

A live fleet froze silently with no panes, no logs, no decisions:
(a) an implement claim on a review-typed ticket charged the ticket's
    role (reviewer) instead of the executed stage, so one such claim
    under [roles.reviewer] limit = 1 blocked every genuine review
    dispatch AND every later claim on the same ticket;
(b) reconciler step 3 never swept kind=implement reservations, so a
    slot left by a dead implement worker survived restarts;
(c) reconciler step 2 could not expire an `implementing` ticket whose
    lease deadline had been cleared, leaving it pending forever;
(d) dispatch loops swallowed every Rejection, so none of this was
    visible anywhere.

Run: python3 tests/test_capacity_sweep_173.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.capacity import stage_charge  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.events import make  # noqa: E402
from codic.fs import now_utc  # noqa: E402
from codic_fleet.intents import Intents  # noqa: E402
from codic.journal import Journal  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.reconciler import reconcile  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
REV = {"role": "reviewer", "id": "test"}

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
[roles.implementer]
models = ["cheap"]
limit = 2
[roles.reviewer]
models = ["cheap"]
limit = 1
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-173-"))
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


class FakeBackend:
    # NOTE: deliberately no `.agents` attribute - the Runner only takes the
    # native pane path when the backend exposes agents; without it, _schedule
    # uses claim + backend.launch, exactly what these tests exercise.
    name = "herdr"

    def __init__(self, statuses):
        self._statuses = dict(statuses)
        self.launched: list[str] = []
        self.stopped: list[str] = []

    def available(self):
        return True

    def list_sessions(self):
        return [n for n, s in self._statuses.items() if s != "gone"]

    def live(self, name):
        return self._statuses.get(name) not in (None, "gone")

    def terminate(self, name):
        self.stopped.append(name)
        self._statuses[name] = "gone"

    def launch(self, session, cmd, cwd, env):
        self.launched.append(session)
        self._statuses[session] = "running"


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def rig(tmp, cap: str = CAP, **statuses):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(cap)
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    backend = FakeBackend(statuses)
    r = Runner(c, backend, cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    return f, c, r, backend


# -- (a) stage charging -------------------------------------------------------

def t_stage_charge_mapping(tmp):
    assert stage_charge("reviewer") == "implementer"
    assert stage_charge("approver") == "implementer"
    assert stage_charge("implementer") == "implementer"
    assert stage_charge("deep") == "deep"      # custom implement classes kept


def t_claim_charges_stage_not_ticket_role(tmp):
    f, c, r, ag = rig(tmp)
    c.add_ticket("add-A", "A", title="review memo", role="reviewer",
                 question="Q?", acceptance="true", files=["src/A.py"],
                 deps=[], actor=MAINT, kind="review")
    c.claim("cl-A", "A", worker="w-A", actor=IMPL, session="impl-a-a1")
    res = c.state().reservations.get("impl-a-a1")
    assert res and res["role"] == "implementer", \
        f"implement claim must charge the implement stage, got {res}"
    assert res["kind"] == "implement"
    # the reviewer pool is untouched: a genuine review dispatch still fits
    # under [roles.reviewer] limit = 1
    c.worker_start("ws-r1", "rev-1", role="reviewer", ticket="A",
                   kind="review", model="cheap", actor=REV)
    assert c.state().reservations["rev-1"]["role"] == "reviewer"


def t_reviewer_tickets_do_not_starve_each_other(tmp):
    f, c, r, ag = rig(tmp)
    for n in "AB":
        c.add_ticket(f"add-{n}", n, title=f"memo {n}", role="reviewer",
                     question="Q?", acceptance="true", files=[f"src/{n}.py"],
                     deps=[], actor=MAINT, kind="review")
        c.claim(f"cl-{n}", n, worker=f"w-{n}", actor=IMPL,
                session=f"impl-{n.lower()}-a1")
    # two claims consumed the implementer pool (limit 2), not the single
    # reviewer slot: a third is refused naming the STAGE pool
    c.add_ticket("add-C", "C", title="memo C", role="reviewer",
                 question="Q?", acceptance="true", files=["src/C.py"],
                 deps=[], actor=MAINT, kind="review")
    try:
        c.claim("cl-C", "C", worker="w-C", actor=IMPL, session="impl-c-a1")
        raise AssertionError("third claim should hit the implementer limit")
    except Rejection as e:
        assert "implementer" in str(e), e


# -- (b) implement reservations are swept when dead --------------------------

def t_dead_implement_reservation_swept(tmp):
    # The production shape: a reservation whose ticket has MOVED ON (the
    # assignment was replaced) but whose worker_end never landed - the miss
    # that survived runner restarts and `codic attempts clear`. Reproduce
    # the _release-miss with journal surgery (precedent: test_journal_163):
    # replay a second claim onto the same ticket so the first session's
    # slot dangles while a newer session legitimately owns the ticket.
    f, c, r, ag = rig(tmp)
    c.add_ticket("add-A", "A", title="t", role="implementer",
                 question="Q?", acceptance="true", files=["src/A.py"],
                 deps=[], actor=MAINT)
    out = c.claim("cl-A", "A", worker="w-A", actor=IMPL, session="impl-a-a1")
    j = Journal(f.events_dir)
    t = c.state().get("A")
    ghost = make("ticket.claim", op_id="cl-A-ghost", actor=IMPL, ticket="A",
                 payload={"worker": "w-A", "lease_epoch": t.lease_epoch,
                          "contract_digest": t.contract_digest,
                          "law_rev": c.state().law_rev,
                          "lease_deadline": t.lease_deadline,
                          "session": "impl-a-a2"},
                 at=now_utc(), seq=j.next_seq())
    j.append(ghost)
    st = c.state()
    assert "impl-a-a1" in st.reservations and "impl-a-a2" in st.reservations
    assert st.get("A").session == "impl-a-a2"
    rep = reconcile(c, r.backend)
    rep = reconcile(c, r.backend)   # #198: two observations confirm the loss
    st = c.state()
    assert "impl-a-a1" not in st.reservations, \
        "a ghost implement slot must be swept (#173)"
    assert "impl-a-a2" in st.reservations, \
        "the ticket's current assignment keeps its slot"
    assert rep and c.state().get("A").status == "implementing"


def t_worker_dead_inside_live_lease_keeps_slot(tmp):
    f, c, r, ag = rig(tmp)
    c.add_ticket("add-A", "A", title="t", role="implementer",
                 question="Q?", acceptance="true", files=["src/A.py"],
                 deps=[], actor=MAINT)
    out = c.claim("cl-A", "A", worker="w-A", actor=IMPL, session="impl-a-a1")
    ep = out.result["lease_epoch"]
    # intent proves the session belongs to THIS epoch; the worker is dead
    # but the lease is still live: the lease law, not the sweep, bounds it
    Intents(f.intents_dir).record("launch-A-1", kind="worker", ticket="A",
                                  session="impl-a-a1", cmd=["true"],
                                  cwd=str(f.repo), lease_epoch=ep)
    rep = reconcile(c, r.backend)
    assert "impl-a-a1" in c.state().reservations, \
        "a worker that died inside its own live lease must not be swept early"
    assert "A" in rep["pending"], rep


# -- (c) empty-deadline implementing leases expire ---------------------------

def t_empty_deadline_implementing_expires(tmp):
    f, c, r, ag = rig(tmp)
    c.add_ticket("add-A", "A", title="t", role="implementer",
                 question="Q?", acceptance="true", files=["src/A.py"],
                 deps=[], actor=MAINT)
    out = c.claim("cl-A", "A", worker="w-A", actor=IMPL, session="impl-a-a1")
    ep = out.result["lease_epoch"]
    # reproduce the stuck shape: an earlier path cleared the deadline while
    # the ticket stayed implementing (no live session owns it)
    j = Journal(f.events_dir)
    ev = make("ticket.heartbeat", op_id="hb-173", actor=IMPL, ticket="A",
              payload={"worker": "w-A", "lease_epoch": ep, "deadline": ""},
              at=now_utc(), seq=j.next_seq())
    j.append(ev)
    t = c.state().get("A")
    assert t.status == "implementing" and not t.lease_deadline
    rep = reconcile(c, r.backend)
    assert "A" in rep["expired"], rep
    t = c.state().get("A")
    assert t.status == "proposed", t.status
    # and it is claimable again
    c.claim("cl-A2", "A", worker="w-A", actor=IMPL, session="impl-a-a2")


# -- (d) swallowed rejections become visible ---------------------------------

def t_blocked_rejection_surfaces_and_clears(tmp):
    cap_full = CAP.replace("limit = 2", "limit = 0")
    f, c, r, ag = rig(tmp, cap=cap_full)
    c.add_ticket("add-A", "A", title="t", role="implementer",
                 question="Q?", acceptance="true", files=["src/A.py"],
                 deps=[], actor=MAINT)
    rep = r.tick()
    assert rep["blocked"].get("implement"), \
        f"a refused claim must name the blocker, got {rep['blocked']}"
    assert "A" in rep["blocked"]["implement"]
    # the fleet operator opens capacity: the note describes THIS tick only,
    # so once the claim succeeds it is gone (a stale note would mislead)
    f.capacity_path.write_text(CAP)
    rep = r.tick()
    assert "A" in rep["scheduled"], rep
    assert "implement" not in rep["blocked"], rep["blocked"]


if __name__ == "__main__":
    print("[capacity-sweep-173]")
    check("stage charge mapping", t_stage_charge_mapping)
    check("claim charges stage not ticket role", t_claim_charges_stage_not_ticket_role)
    check("reviewer tickets do not starve each other", t_reviewer_tickets_do_not_starve_each_other)
    check("dead implement reservation swept", t_dead_implement_reservation_swept)
    check("worker dead inside live lease keeps slot", t_worker_dead_inside_live_lease_keeps_slot)
    check("empty-deadline implementing lease expires", t_empty_deadline_implementing_expires)
    check("blocked rejection surfaces and clears", t_blocked_rejection_surfaces_and_clears)
    if FAILURES:
        print(f"\nFAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print("  -", x)
        sys.exit(1)
    print("ALL PASSED")
