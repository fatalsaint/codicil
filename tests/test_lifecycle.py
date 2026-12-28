#!/usr/bin/env python3
"""Lifecycle-driven worker completion: Herdr lifecycle states reconcile
against submissions; missing submissions are protocol failures with one
bounded correction, then fence + requeue. Lease expiry stays the fallback.

Run: python3 tests/test_lifecycle.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from datetime import timedelta

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic_fleet import agent_worker  # noqa: E402
from codic.controller import Controller, Rejection, _fmt, _parse  # noqa: E402
from codic.fs import now_utc  # noqa: E402
from codic.journal import Journal  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner, _submission_landed  # noqa: E402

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
"""

FAILURES: list[str] = []


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-life-"))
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
    """Stands in for HerdrAgents; records every interaction so tests can
    assert unowned sessions are never touched."""

    def __init__(self, **statuses):
        self.statuses = dict(statuses)
        self.calls: list[tuple[str, str]] = []
        self.prompts: list[tuple[str, str]] = []
        self.stopped: list[str] = []
        self.started: list[tuple[str, str, str, str]] = []

    def start(self, name, kind, cwd, args=None, label=""):
        self.calls.append(("start", name))
        self.started.append((name, kind, str(cwd), label))
        self.statuses[name] = "working"
        return f"%{len(self.started)}"

    def status(self, name):
        self.calls.append(("status", name))
        return self.statuses.get(name, "gone")

    def live(self, name):
        return self.statuses.get(name) not in (None, "gone")

    def prompt(self, name, text):
        self.calls.append(("prompt", name))
        self.prompts.append((name, text))

    def press_enter(self, name):
        self.calls.append(("enter", name))

    def stop(self, name):
        self.calls.append(("stop", name))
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


def rig(tmp, cap=CAP, **statuses):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(cap)
    c = Controller(f)
    agents = FakeAgents(**statuses)
    r = Runner(c, FakeBackend(agents), cwd=str(tmp / "repo"),
               bin_path=str(REPO / "bin" / "codic"))
    return f, c, r, agents


def add(c, tid):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance="true", files=[f"src/{tid}.py"],
                 deps=[], actor=MAINT)


def past(seconds=300):
    return _fmt(_parse(now_utc()) - timedelta(seconds=seconds))


def events(f):
    return [e.type for e in Journal(f.events_dir).read()]


def review_ready(c, r, agents, tmp, tid="A", agent="rev-a-123456"):
    """Ticket A at review_ready with a live reviewer intent and reservation."""
    add(c, tid)
    out = c.claim(f"cl-{tid}", tid, worker=f"w-{tid}", actor=IMPL)
    c.submit(f"su-{tid}", tid, worker=f"w-{tid}",
             lease_epoch=out.result["lease_epoch"], commit="c1",
             evidence="e1", actor=IMPL)
    c.worker_start(f"wstart-{agent}", agent, role="reviewer", ticket=tid,
                   kind="review", model="revm", resources=[], actor=REV)
    r.intents.record(f"review-{tid}", kind="review", ticket=tid, session=agent,
                     cmd=[], cwd=str(tmp / "reviews" / agent),
                     env={"model": "revm", "commit": "c1"},
                     lease_epoch=out.result["lease_epoch"])
    return out.result["lease_epoch"]


# -- idle without a submission ---------------------------------------------

def t_idle_without_submission_nudges_once(tmp):
    f, c, r, ag = rig(tmp, **{"rev-a-123456": "idle"})
    review_ready(c, r, ag, tmp)
    r._lc_write("rev-a-123456", {"idle_since": past()})
    acts = r._finalize_agents()
    t = c.state().get("A")
    assert t.status == "review_ready", t.status
    assert len(ag.prompts) == 1 and ag.prompts[0][0] == "rev-a-123456"
    text = ag.prompts[0][1]
    assert "verdict A accept|reject" in text, text
    assert "--reviewer rev-a-123456" in text and "--op verdict-A-c1" in text
    lc = r._lc_read("rev-a-123456")
    assert lc.get("nudged_at"), lc
    # immediately again: no second correction inside the correction window
    r._finalize_agents()
    assert len(ag.prompts) == 1, ag.prompts
    assert "rev-a-123456" not in ag.stopped
    assert not any(e.startswith("attempt.fail") for e in events(f))


def t_correction_success(tmp):
    f, c, r, ag = rig(tmp, **{"rev-a-123456": "idle"})
    epoch = review_ready(c, r, ag, tmp)
    r._lc_write("rev-a-123456", {"idle_since": past(), "nudged_at": past(5)})
    # the corrected agent runs the submission command: the real verdict
    c.verdict("vd-A", "A", decision="accept", reviewer="rev-a-123456", review_of="c1",
              model_id="revm", findings=["ok"], actor=REV)
    acts = r._finalize_agents()
    assert "rev-a-123456" in acts
    assert "rev-a-123456" in ag.stopped
    t = c.state().get("A")
    assert t.status == "approval_ready", t.status
    assert t.review.get("reviewer") == "rev-a-123456"
    assert not any(e == "attempt.fail" for e in events(f))
    assert r._lc_read("rev-a-123456") == {}


def t_correction_failure_fences_without_verdict(tmp):
    f, c, r, ag = rig(tmp, **{"rev-a-123456": "idle"})
    review_ready(c, r, ag, tmp)
    r._lc_write("rev-a-123456", {"idle_since": past(), "nudged_at": past()})
    acts = r._finalize_agents()
    assert "rev-a-123456" in acts and "rev-a-123456" in ag.stopped
    t = c.state().get("A")
    # protocol failure: NO verdict was recorded, ticket stays for re-review,
    # the slot is released, and the guard counts the failure
    assert t.review == {}, t.review
    assert t.status == "review_ready", t.status
    assert "rev-a-123456" not in c.state().reservations
    assert "ticket.verdict" not in events(f)
    assert r._guards_read()[r._guard_key("review", t)] == 1
    assert not r._stage_guarded("review", t)
    assert t.escalations == 0 and not t.findings


def t_guard_blocks_stage_until_evidence_changes(tmp):
    f, c, r, ag = rig(tmp, **{"rev-a-123456": "idle"})
    review_ready(c, r, ag, tmp)
    t = c.state().get("A")
    for _ in range(r.GUARD_CAP):
        r._guard_bump("review", t)
    assert r._stage_guarded("review", t)
    # a protocol failure never consumes the reviewer verdict path itself
    c.verdict("vd-A", "A", decision="reject", reviewer="rev-a-123456", review_of="c1",
              model_id="revm", findings=["nope"], actor=REV)
    t = c.state().get("A")
    assert t.status == "proposed"
    # rework lands NEW evidence: a fresh key, the stage is dispatchable again
    out = c.claim("cl2-A", "A", worker="w-a", actor=IMPL)
    c.submit("su-A2", "A", worker="w-a", lease_epoch=out.result["lease_epoch"],
             commit="c2", evidence="e2", actor=IMPL)
    t = c.state().get("A")
    assert t.status == "review_ready" and t.evidence != "e1"
    assert not r._stage_guarded("review", t)


def t_held_ticket_does_not_advance(tmp):
    class NativeAgents(FakeAgents):
        """FakeAgents speaks the backend protocol; dispatch drives agents.* directly."""
        def __init__(self):
            super().__init__()
            self.started = []
            self.prompts = {}

        def live(self, name):
            return name in self.started

        def start(self, name, kind, cwd, args=None, label=""):
            self.started.append(name)

        def prompt(self, name, text):
            self.prompts[name] = text

        def press_enter(self, name):
            pass

    f, c, r, ag = rig(tmp)
    nag = NativeAgents()
    add(c, "A")
    out = c.claim("cl-A", "A", worker="w-A", actor=IMPL)
    c.submit("su-A", "A", worker="w-A", lease_epoch=out.result["lease_epoch"],
             commit="c1", evidence="e1", actor=IMPL)
    r.execution = "real"  # exercise the native dispatch filters
    r.agents = nag
    import os
    os.environ["CODIC_ROOT"] = str(f.root)  # normally set by Runner.run
    # control: unheld review_ready dispatches a reviewer
    assert r._dispatch_reviews() == ["A"]
    assert nag.started, "control dispatch must have launched a reviewer"
    c.hold("hd-A", "A", reason="late submission under review", actor=MAINT)
    assert c.state().get("A").held
    # a held review-ready ticket gets no reviewer
    assert r._dispatch_reviews() == []
    # ...and holding does not disturb the settled implementation state
    assert c.state().get("A").status == "review_ready"
    # approval stage: held blocks the approver
    c.verdict("vd-A", "A", decision="accept", reviewer="rev-x", review_of="c1",
              model_id="revm", findings=[], actor=REV)
    c.resume("rs-A", "A", actor=MAINT)
    assert r._dispatch_approvals() == ["A"]
    c.hold("hd-A2", "A", reason="paused before approval", actor=MAINT)
    assert r._dispatch_approvals() == []
    # integration stage: held blocks merge start and continuation
    c.approve("ap-A", "A", approver="a1", decision="accept", findings=[],
              review_of="c1", model_id="apvm", actor=MAINT)
    t = c.state().get("A")
    assert t.status == "merge_ready", t.status
    r._merge()
    assert c.state().get("A").status == "merge_ready", \
        "a held ticket must not enter merging"
    c.resume("rs-A2", "A", actor=MAINT)
    r._merge()
    assert c.state().get("A").status != "merge_ready", \
        "resumed ticket must advance again"


def t_dead_intent_fences_once(tmp):
    f, c, r, ag = rig(tmp, **{"rev-a-123456": "gone"})
    review_ready(c, r, ag, tmp)
    key = r._guard_key("review", c.state().get("A"))
    r._finalize_agents()   # #198: first observation, no action yet
    acts = r._finalize_agents()
    assert "rev-a-123456" in acts
    assert r._guards_read()[key] == 1
    assert "rev-a-123456" in ag.stopped
    assert r.intents.by_session() == {}, \
        "a reconciled intent must be retired, not left for the next tick"
    # a later tick has nothing to re-fence: no guard growth, no new events
    n = len(events(f))
    assert r._finalize_agents() == []
    assert r._guards_read()[key] == 1, "dead intent must fence exactly once"
    assert len(events(f)) == n


def t_guarded_dead_intent_retires_without_refence(tmp):
    # legacy state: a guard inflated by the old re-fence loop and a stale
    # intent from before the fix. Reconciling must retire it silently.
    f, c, r, ag = rig(tmp, **{"rev-a-123456": "gone"})
    review_ready(c, r, ag, tmp)
    t = c.state().get("A")
    key = r._guard_key("review", t)
    guards = r._guards_read()
    guards[key] = 273
    import json
    from codic import fs
    fs.atomic_write(r._guards_path(), json.dumps(guards))
    r._finalize_agents()   # #198: first observation, no action yet
    acts = r._finalize_agents()
    assert "rev-a-123456" in acts
    assert r._guards_read()[key] == 273, "retire-only must not touch the guard"
    assert r.intents.by_session() == {}


def t_guard_counter_is_capped(tmp):
    f, c, r, ag = rig(tmp)
    add(c, "A")
    out = c.claim("cl-A", "A", worker="w-A", actor=IMPL)
    c.submit("su-A", "A", worker="w-A", lease_epoch=out.result["lease_epoch"],
             commit="c1", evidence="e1", actor=IMPL)
    t = c.state().get("A")
    for _ in range(r.GUARD_CAP + 7):
        r._guard_bump("review", t)
    key = r._guard_key("review", t)
    assert r._guards_read()[key] == r.GUARD_CAP
    assert r._stage_guarded("review", t)


# -- lifecycle states must not be mistaken for completion -------------------

def t_working_tool_run_is_untouched(tmp):
    f, c, r, ag = rig(tmp, **{"rev-a-123456": "working"})
    review_ready(c, r, ag, tmp)
    r._lc_write("rev-a-123456", {"idle_since": past()})  # was idle, resumed
    acts = r._finalize_agents()
    assert acts == []
    assert ag.prompts == [] and ag.stopped == []
    assert r._lc_read("rev-a-123456") == {"worked": 1}, \
        "activity resets the window and records engagement (#169)"


def t_blocked_is_not_completion(tmp):
    f, c, r, ag = rig(tmp, **{"rev-a-123456": "blocked"})
    review_ready(c, r, ag, tmp)
    r._lc_write("rev-a-123456", {"idle_since": past()})
    acts = r._finalize_agents()
    assert acts == [] and ag.prompts == [] and ag.stopped == []
    assert c.state().get("A").status == "review_ready"


def t_unrelated_panes_are_never_touched(tmp):
    f, c, r, ag = rig(tmp, bystander="idle", stranger="working")
    add(c, "A")  # no intents at all
    acts = r._finalize_agents()
    assert acts == []
    for name in ("bystander", "stranger"):
        assert ("status", name) not in ag.calls
        assert ("prompt", name) not in ag.calls
        assert ("stop", name) not in ag.calls


# -- unexpected termination --------------------------------------------------

def t_unexpected_exit_fences_promptly(tmp):
    f, c, r, ag = rig(tmp)  # no statuses: the agent is gone
    add(c, "A")
    out = c.claim("cl-A", "A", worker="w-A", actor=IMPL)
    epoch = out.result["lease_epoch"]
    r.intents.record("launch-A-1", kind="worker", ticket="A",
                     session="impl-a1-a1", cmd=[], cwd=str(tmp / "clone"),
                     env={"model": "cheap", "commit": ""}, lease_epoch=epoch)
    r._finalize_agents()   # #198: first observation, no action yet
    acts = r._finalize_agents()
    t = c.state().get("A")
    assert acts == ["impl-a1-a1"]
    assert t.status == "proposed" and t.lease_epoch == epoch + 1, t.status
    fails = [e for e in Journal(f.events_dir).read() if e.type == "attempt.fail"]
    assert len(fails) == 1 and fails[0].payload["substantive"] is False
    assert "protocol failure" in fails[0].payload["reason"]
    assert t.escalations == 0  # protocol loss never escalates the profile


def t_worker_idle_grace_builds_submission(tmp):
    f, c, r, ag = rig(tmp, **{"impl-a1-a1": "idle"})
    add(c, "A")
    out = c.claim("cl-A", "A", worker="w-a", actor=IMPL)
    epoch = out.result["lease_epoch"]
    r.intents.record("launch-A-1", kind="worker", ticket="A",
                     session="impl-a1-a1", cmd=[], cwd=str(tmp / "clone"),
                     env={"model": "cheap", "commit": ""}, lease_epoch=epoch)
    seen = []
    real = agent_worker.finalize_implement

    def fake(root, repo, binp, tid, ep, worker, model, clone, base="main",
             sub_gates=None, gate_timeout=300, **kw):
        seen.append((tid, ep, worker, model))
        c.submit(f"su-{tid}", tid, worker=worker, lease_epoch=ep,
                 commit="ca", evidence="e1", actor=IMPL)
        return 0, ""
    agent_worker.finalize_implement = fake
    try:
        r._lc_write("impl-a1-a1", {"idle_since": past(5)})
        assert r._finalize_agents() == [] , "below grace: wait"
        r._lc_write("impl-a1-a1", {"idle_since": past()})
        acts = r._finalize_agents()
    finally:
        agent_worker.finalize_implement = real
    assert seen == [("A", epoch, "w-a", "cheap")]
    assert "impl-a1-a1" in ag.stopped
    assert c.state().get("A").status == "review_ready"


# -- submissions and staleness -----------------------------------------------

def t_landed_states_are_authoritative(tmp):
    class T:
        def __init__(self, status): self.status = status
    assert _submission_landed(T("review_ready"), "worker")
    assert not _submission_landed(T("implementing"), "worker")
    assert _submission_landed(T("approval_ready"), "review")
    assert not _submission_landed(T("review_ready"), "review")
    assert _submission_landed(T("merge_ready"), "approve")
    assert _submission_landed(T("done"), "acceptance")
    assert not _submission_landed(T("implementing"), "acceptance")


def t_stale_submission_is_refused(tmp):
    f, c, r, ag = rig(tmp)  # worker dies -> fenced, epoch advances
    add(c, "A")
    out = c.claim("cl-A", "A", worker="w-a", actor=IMPL)
    epoch = out.result["lease_epoch"]
    r.intents.record("launch-A-1", kind="worker", ticket="A",
                     session="impl-a1-a1", cmd=[], cwd=str(tmp / "clone"),
                     env={"model": "cheap", "commit": ""}, lease_epoch=epoch)
    r._finalize_agents()
    r._finalize_agents()   # #198: two observations confirm the loss
    # the dead agent's late submission for the fenced epoch cannot land
    try:
        c.submit("su-late", "A", worker="w-a", lease_epoch=epoch,
                 commit="ghost", evidence="e", actor=IMPL)
        raise AssertionError("stale submission must be refused")
    except Rejection as e:
        assert "lease" in str(e).lower() or "not accepting" in str(e), e
    # rework, then a submission still naming the OLD epoch is fenced away
    c.claim("cl2-A", "A", worker="w-A2", actor=IMPL)
    try:
        c.submit("su-old", "A", worker="w-A2", lease_epoch=epoch,
                 commit="ghost", evidence="e", actor=IMPL)
        raise AssertionError("old-epoch submission must be refused")
    except Rejection as e:
        assert "lease" in str(e).lower(), e


def t_misplaced_marker_is_inert(tmp):
    """A marker file in the main checkout — or anywhere — has no effect:
    reconciliation consults only the journal and the lifecycle."""
    f, c, r, ag = rig(tmp, **{"rev-a-123456": "idle"})
    epoch = review_ready(c, r, ag, tmp)
    (f.root / "acceptance.json").write_text('{"decision":"accept"}')
    (f.root.parent / ".codic" / "acceptance.json").write_text(
        '{"decision":"accept"}')
    (tmp / "reviews" / "rev-a-123456" / ".codic").mkdir(parents=True)
    (tmp / "reviews" / "rev-a-123456" / ".codic" / "decision").write_text(
        "DECISION: accept\nall good")
    r._lc_write("rev-a-123456", {"idle_since": past()})
    r._finalize_agents()
    t = c.state().get("A")
    assert t.status == "review_ready", "a file must never record a verdict"
    assert t.review == {}


def t_planner_edits_are_reverted(tmp):
    import json as _json
    from codic_fleet import agent_worker
    repo = tmp / "repo"
    repo.mkdir()
    (repo / "SPEC.md").write_text("# Spec\n")
    (repo / "f.txt").write_text("orig\n")
    (repo / "maintainer_dirty.txt").write_text("mine\n")
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "SPEC.md", "f.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@e",
                    "-c", "user.name=t", "commit", "-qm", "seed"], check=True)
    (repo / "maintainer_dirty.txt").write_text("mine edited\n")  # pre-existing

    def fake_agent(cap, model, prompt, cwd):
        (Path(cwd) / "f.txt").write_text("tampered by agent\n")
        return 0, "```json\n" + _json.dumps({"add": [], "amend": []}) + "\n```", ""

    saved = (agent_worker._cap, agent_worker._planner_model, agent_worker._run_agent,
             agent_worker._build_planner_prompt)
    import types
    agent_worker._cap = lambda: types.SimpleNamespace(
        roles={}, priority_classes=None, priority_default="normal",
        profiles=None, profile_default="standard")
    agent_worker._planner_model = lambda cap: "m"
    agent_worker._run_agent = fake_agent
    agent_worker._build_planner_prompt = lambda *a, **k: "plan"
    try:
        agent_worker.plan_from_spec([repo / "SPEC.md"], repo)
    finally:
        (agent_worker._cap, agent_worker._planner_model, agent_worker._run_agent,
         agent_worker._build_planner_prompt) = saved
    assert (repo / "f.txt").read_text() == "orig\n", \
        "a temporary planner must not keep edits of the checkout"
    assert (repo / "maintainer_dirty.txt").read_text() == "mine edited\n", \
        "the revert must not touch files the planner did not change"


# Implementer-family model offered FIRST to the reviewer role: a dispatch
# that excludes only `t.model` (empty at review_ready) picks it and every
# verdict then dies on the independence guard (#152).
CAP_FAMILY = CAP.replace(
    '[models.front]',
    '[models.stale]\nfamily = "c"\nprovider = "p"\ncost = "free"\n[models.front]'
).replace('models = ["revm"]', 'models = ["stale", "revm"]')
# No reviewer model outside the implementer's family exists.
CAP_NOINDEP = CAP.replace('models = ["revm"]', 'models = ["cheap"]')


def _review_ready_impl(tmp, cap, model="cheap", **statuses):
    """Ticket A submitted for review by implementer model `model`, so the
    ticket carries a real impl_family."""
    f, c, r, ag = rig(tmp, cap=cap, **statuses)
    add(c, "A")
    out = c.claim("cl-A", "A", worker="w-A", actor=IMPL, model_id=model)
    c.submit("su-A", "A", worker="w-A",
             lease_epoch=out.result["lease_epoch"], commit="c1",
             evidence="e1", actor=IMPL)
    return f, c, r, ag, out.result["lease_epoch"]


def t_review_dispatch_excludes_implementer_family(tmp):
    f, c, r, ag, _ep = _review_ready_impl(tmp, CAP_FAMILY)
    assert c.state().get("A").impl_family == "c"
    r._dispatch_reviews()
    assert ag.started, "reviewer was not dispatched"
    name = ag.started[0][0]
    it = r.intents.by_session()[name]
    assert it["env"]["model"] == "revm", (
        f"same-family reviewer dispatched: {it['env']['model']}")
    # The dispatched reviewer can actually verdict: accept lands, which is
    # the controller agreeing the model is independent (not just argv).
    c.verdict("vd-A", "A", decision="accept", reviewer=name, review_of="c1",
              model_id="revm", findings=["ok"], actor=REV)
    assert c.state().get("A").status == "approval_ready"


def t_review_holds_without_independent_capacity(tmp):
    f, c, r, ag, _ep = _review_ready_impl(tmp, CAP_NOINDEP)
    r._dispatch_reviews()
    assert ag.started == [], "dispatched a reviewer that could never verdict"
    assert c.state().get("A").status == "review_ready"


def t_pinned_doomed_model_fences_not_nudges(tmp):
    # A review intent left over from before a capacity change pins the
    # implementer's own family. The verdict is mechanically impossible;
    # nudging the same command forever was the #152 incident.
    f, c, r, ag, ep = _review_ready_impl(
        tmp, CAP_FAMILY, **{"rev-a-c1": "idle"})
    c.worker_start("wstart-rev-a-c1", "rev-a-c1", role="reviewer", ticket="A",
                   kind="review", model="stale", resources=[], actor=REV)
    r.intents.record("review-A-old", kind="review", ticket="A",
                     session="rev-a-c1", cmd=[], cwd=str(tmp / "reviews"),
                     env={"model": "stale", "commit": "c1"}, lease_epoch=ep)
    r._lc_write("rev-a-c1", {"idle_since": past()})
    acts = r._finalize_agents()
    assert "rev-a-c1" in acts
    assert ag.prompts == [], "agent was nudged to re-run a doomed command"
    assert "rev-a-c1" in ag.stopped
    r._dispatch_reviews()
    it = r.intents.by_session()["rev-a-c1"]
    assert it["env"]["model"] == "revm", (
        f"re-dispatch trusted the pinned model: {it['env']['model']}")
    assert not any(e.startswith("verdict") for e in events(f))
    # one bounded protocol failure on this evidence
    guards = r._guards_read()
    assert [v for k, v in guards.items() if k.startswith("review:A:")] == [1], guards


if __name__ == "__main__":
    for name, fn in [
        ("idle without submission nudges once", t_idle_without_submission_nudges_once),
        ("successful correction finalizes", t_correction_success),
        ("failed correction fences without verdict", t_correction_failure_fences_without_verdict),
        ("guard blocks stage until evidence changes", t_guard_blocks_stage_until_evidence_changes),
        ("held ticket does not advance", t_held_ticket_does_not_advance),
        ("dead intent fences once", t_dead_intent_fences_once),
        ("guarded dead intent retires without refence", t_guarded_dead_intent_retires_without_refence),
        ("guard counter is capped", t_guard_counter_is_capped),
        ("working tool run is untouched", t_working_tool_run_is_untouched),
        ("blocked is not completion", t_blocked_is_not_completion),
        ("unrelated panes are never touched", t_unrelated_panes_are_never_touched),
        ("unexpected exit fences promptly", t_unexpected_exit_fences_promptly),
        ("worker idle grace builds submission", t_worker_idle_grace_builds_submission),
        ("landed states are authoritative", t_landed_states_are_authoritative),
        ("stale submission is refused", t_stale_submission_is_refused),
        ("misplaced marker is inert", t_misplaced_marker_is_inert),
        ("planner edits are reverted", t_planner_edits_are_reverted),
        ("review dispatch excludes implementer family",
         t_review_dispatch_excludes_implementer_family),
        ("review holds without independent capacity",
         t_review_holds_without_independent_capacity),
        ("pinned doomed model fences not nudges",
         t_pinned_doomed_model_fences_not_nudges),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
