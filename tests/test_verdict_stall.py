#!/usr/bin/env python3
"""Resubmission integrity: a rejected revision cannot be re-reviewed (#154).

The verdict/approve op id is keyed on (ticket, commit, evidence) - the right
idempotency key - so it is SPENT once a decision lands. Therefore:
  * Controller.submit must refuse a resubmission of an already-rejected
    revision (identical or evidence-only); and
  * dispatch of a state that already carries such a decision (pre-fix
    journals) must REPLAY the journalled decision under a replay op id
    instead of launching a reviewer that can only answer duplicate-operation.

Run: python3 tests/test_verdict_stall.py
"""
from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic.controller import Controller, Rejection  # noqa: E402
from codic.events import make  # noqa: E402
from codic.fs import now_utc  # noqa: E402
from codic.journal import Journal  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
REV = {"role": "reviewer", "id": "test"}
APP = {"role": "approver", "id": "test"}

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
[models.revm]
family = "rf"
provider = "p"
cost = "free"
agent_model = "local/pinned"
[models.front]
family = "f"
provider = "p"
cost = "free"
agent_model = "local/pinned"
[roles.implementer]
models = ["cheap"]
[roles.reviewer]
models = ["revm"]
independent_of = ["implementer"]
[roles.approver]
models = ["front"]
independent_of = ["implementer", "reviewer"]
[roles.integrator]
models = ["front"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-vstall-"))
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
        self.prompts: list[tuple[str, str]] = []
        self.stopped: list[str] = []
        self.started: list[tuple[str, str, str, str]] = []

    def start(self, name, kind, cwd, args=None, label=""):
        self.started.append((name, kind, str(cwd), label))
        self.statuses[name] = "working"
        return f"%{len(self.started)}"

    def status(self, name):
        return self.statuses.get(name, "gone")

    def live(self, name):
        return self.statuses.get(name) not in (None, "gone")

    def prompt(self, name, text):
        self.prompts.append((name, text))

    def press_enter(self, name):
        pass

    def stop(self, name):
        self.stopped.append(name)
        self.statuses[name] = "gone"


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


def rig(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    c = Controller(f)
    agents = FakeAgents()
    r = Runner(c, FakeBackend(agents), cwd=str(tmp / "repo"),
               bin_path=str(REPO / "bin" / "codic"))
    return f, c, r, agents


def add(c, tid="A"):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance="true", files=[f"src/{tid}.py"],
                 deps=[], actor=MAINT)


def reject_once(f, c, *, commit="c1", evidence="e1", findings=("P1: race in x",)):
    """add -> claim -> submit -> review reject. Returns (evidence digest)."""
    add(c)
    out = c.claim("cl-1", "A", worker="w-A", actor=IMPL, model_id="cheap")
    c.submit("su-1", "A", worker="w-A",
             lease_epoch=out.result["lease_epoch"], commit=commit,
             evidence=evidence, actor=IMPL)
    digest = c.state().get("A").evidence
    c.verdict("vd-1", "A", decision="reject", reviewer="rev-r1",
              review_of=commit, model_id="revm",
              findings=list(findings), actor=REV)
    assert c.state().get("A").status == "proposed"
    return digest


def forge_resubmit(f, c, digest, *, op="su-forged", commit="c1"):
    """Commit the pre-fix no-op resubmission directly to the journal: the
    submit-side refusal now blocks it through the controller, so this is the
    only way to build the legacy stalled state."""
    t = c.state().get("A")
    j = Journal(f.events_dir)
    j.append(make("ticket.submit", op_id=op, actor=IMPL, ticket="A",
                  at=now_utc(), seq=j.next_seq(),
                  payload={"worker": "w-A", "lease_epoch": 99,
                           "commit": commit, "evidence": digest,
                           "contract_digest": t.pinned_contract}))


def verdict_ops(f):
    return [e.op_id for e in Journal(f.events_dir).read()
            if e.type == "verdict.record"]


# -- fix 1: the no-op resubmission is refused --------------------------------

def t_noop_resubmission_refused(tmp):
    f, c, r, ag = rig(tmp)
    reject_once(f, c)
    out = c.claim("cl-2", "A", worker="w-A2", actor=IMPL, model_id="cheap")
    ep = out.result["lease_epoch"]
    try:
        c.submit("su-2", "A", worker="w-A2", lease_epoch=ep, commit="c1",
                 evidence="e1", actor=IMPL)
        raise AssertionError("identical resubmission accepted")
    except Rejection as e:
        assert "already-rejected" in str(e), e
    try:
        c.submit("su-3", "A", worker="w-A2", lease_epoch=ep, commit="c1",
                 evidence="e2", actor=IMPL)
        raise AssertionError("evidence-only resubmission accepted")
    except Rejection as e:
        assert "already-rejected" in str(e), e
    # changed work still submits
    c.submit("su-4", "A", worker="w-A2", lease_epoch=ep, commit="c2",
             evidence="e1", actor=IMPL)
    assert c.state().get("A").status == "review_ready"


# -- fix 2: a stalled review replays the recorded decision --------------------

def t_stalled_review_replays_reject(tmp):
    f, c, r, ag = rig(tmp)
    digest = reject_once(f, c)
    forge_resubmit(f, c, digest)
    t = c.state().get("A")
    assert t.status == "review_ready" and t.commit == "c1"
    r._dispatch_reviews()
    assert ag.started == [], "launched a reviewer that can only duplicate-reject"
    t = c.state().get("A")
    assert t.status == "proposed", t.status
    assert t.findings[0] == "P1: race in x", t.findings   # findings intact
    ev12 = digest[:12]
    assert f"verdict-replay-A-c1-{ev12}" in verdict_ops(f), verdict_ops(f)
    # repairs advanced: this is a real re-queue back to engineering
    assert t.repairs == 2, t.repairs


def t_stalled_approval_replays_accept_then_reject(tmp):
    # The accepted review and the rejected approval are both journalled for
    # c1+evidence; a stalled legacy revision must replay through to the last
    # decision without launching any agent.
    f, c, r, ag = rig(tmp)
    add(c)
    out = c.claim("cl-1", "A", worker="w-A", actor=IMPL, model_id="cheap")
    c.submit("su-1", "A", worker="w-A",
             lease_epoch=out.result["lease_epoch"], commit="c1",
             evidence="e1", actor=IMPL)
    digest = c.state().get("A").evidence
    c.verdict("vd-1", "A", decision="accept", reviewer="rev-r1",
              review_of="c1", model_id="revm", findings=["ok"], actor=REV)
    c.approve("ap-1", "A", approver="ap-1", decision="reject",
              review_of="c1", model_id="front", findings=["P1: scope creep"],
              actor=APP)
    assert c.state().get("A").status == "proposed"
    forge_resubmit(f, c, digest)
    assert c.state().get("A").status == "review_ready"
    r._dispatch_reviews()
    assert c.state().get("A").status == "approval_ready"
    r._dispatch_approvals()
    t = c.state().get("A")
    assert t.status == "proposed", t.status
    assert ag.started == [], ag.started
    ops = [e.op_id for e in Journal(f.events_dir).read()]
    assert f"verdict-replay-A-c1-{digest[:12]}" in ops
    assert f"approve-replay-A-c1-{digest[:12]}" in ops


def t_new_revision_still_dispatches(tmp):
    f, c, r, ag = rig(tmp)
    reject_once(f, c)
    out = c.claim("cl-2", "A", worker="w-A2", actor=IMPL, model_id="cheap")
    c.submit("su-2", "A", worker="w-A2",
             lease_epoch=out.result["lease_epoch"], commit="c2",
             evidence="e1", actor=IMPL)
    r._dispatch_reviews()
    assert len(ag.started) == 1, ag.started
    it = r.intents.by_session()[ag.started[0][0]]
    assert it["env"]["model"] == "revm"
    assert c.state().get("A").status == "review_ready"
    # and its verdict is NOT spent: it records normally
    c.verdict("vd-2", "A", decision="accept", reviewer="rev-r2",
              review_of="c2", model_id="revm", findings=["ok"], actor=REV)
    assert c.state().get("A").status == "approval_ready"


if __name__ == "__main__":
    for name, fn in [
        ("noop resubmission refused", t_noop_resubmission_refused),
        ("stalled review replays reject", t_stalled_review_replays_reject),
        ("stalled approval replays accept then reject",
         t_stalled_approval_replays_accept_then_reject),
        ("new revision still dispatches", t_new_revision_still_dispatches),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
