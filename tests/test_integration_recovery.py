#!/usr/bin/env python3
"""Integration-conflict recovery (issue #142).

Failures are recovered at the lifecycle stage where they occur: an approved
implementation that conflicts with the target enters integration recovery
with its acceptance preserved instead of being thrown back into a paid
implementation round. A resolver reconciles the conflicted merge in an
isolated worktree - on a reset tree, running the merge itself per
RECOVERY.md (#235) - with its acceptance preserved instead of being thrown
back into a paid implementation round.

Run: python3 tests/test_integration_recovery.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import blockers, model

from codic_fleet import worktree  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
REV = {"role": "reviewer", "id": "test"}
APP = {"role": "approver", "id": "test"}
INTEG = {"role": "integrator", "id": "test"}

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
[models.metered]
family = "m"
provider = "p"
cost = "metered"
[roles.implementer]
models = ["cheap", "metered"]
[harness]
idle_grace_secs = 0
correction_grace_secs = 0
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-recover-"))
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


def rig(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    return f, Controller(f)


def add_approved(c, tid, commit, files):
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance="true", files=files, deps=[],
                 actor=MAINT)
    cl = c.claim(f"cl-{tid}", tid, worker=f"w-{tid}", actor=IMPL)
    ep = cl.result["lease_epoch"]
    c.submit(f"su-{tid}", tid, worker=f"w-{tid}", lease_epoch=ep,
             commit=commit, evidence=f"ev-{tid}", actor=IMPL)
    c.verdict(f"vd-{tid}", tid, reviewer="r1", decision="accept", findings=[],
              review_of=commit, actor=REV)
    c.approve(f"ap-{tid}", tid, approver="a1", decision="accept", findings=[],
              review_of=commit, actor=APP)


def conflicting_pair(repo: Path, tid: str):
    """(impl, target_tip) where impl conflicts with a post-approval change to
    the same path on the target."""
    base = git(repo, "rev-parse", "HEAD").stdout.strip()
    # impl branch: line "IMPL" in same.txt
    git(repo, "checkout", "-q", "-B", f"impl-{tid}", base)
    (repo / "same.txt").write_text("IMPL\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "impl")
    impl = git(repo, "rev-parse", "HEAD").stdout.strip()
    # target advances with a conflicting edit
    git(repo, "checkout", "-q", "-B", "main", base)
    (repo / "same.txt").write_text("TARGET\n")
    git(repo, "add", "-A")
    git(repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "target moved")
    git(repo, "checkout", "-q", "main")
    return impl


class Agents:
    def __init__(self):
        self.started: dict[str, str] = {}
        self.prompts: dict[str, str] = {}
        self.labels: dict[str, str] = {}
        self.statuses: dict[str, str] = {}

    def start(self, name, kind, cwd, args=None, label=""):
        self.started[name] = cwd
        self.labels[name] = label
        self.statuses[name] = "idle"

    def prompt(self, name, text):
        self.prompts[name] = text

    def status(self, name):
        return self.statuses.get(name, "idle" if name in self.started else "gone")

    def live(self, name):
        return name in self.started

    def stop(self, name):
        self.started.pop(name, None)

    def press_enter(self, name):
        pass


class NativeBackend:
    name = "herdr"

    def __init__(self, agents):
        self.agents = agents

    def available(self):
        return True

    def list_sessions(self):
        return list(self.agents.started)

    def live(self, name):
        return self.agents.live(name)

    def terminate(self, name):
        pass


# -- A: entering recovery preserves the acceptance ----------------------------

def t_conflict_preserves_acceptance(tmp):
    f, c = rig(tmp)
    impl = conflicting_pair(f.repo, "T24")
    add_approved(c, "T24", impl, ["same.txt"])
    before = c.state().get("T24")
    attempts0, repairs0 = before.attempts, before.repairs
    c.merge_start("ms-1", "T24", actor=MAINT)
    c.integration_conflict("ic-1", "T24", classification="conflict",
                           reason="merge conflict: same.txt",
                           evidence="conflicting content",
                           base="deadbeef", conflict_paths=["same.txt"],
                           actor=MAINT)
    t = c.state().get("T24")
    assert t.status == "integration_conflict", t.status
    assert t.commit == impl, "accepted implementation preserved"
    assert t.review.get("reviewer") == "r1", "accepted review preserved"
    assert t.integration["impl_commit"] == impl
    assert t.integration["conflict_paths"] == ["same.txt"]
    assert t.integration["attempts"] == 1
    assert (t.attempts, t.repairs) == (attempts0, repairs0), \
        "a mechanical conflict charges no implementation attempt or repair"
    ev = (f.evidence_dir / t.integration["evidence"]).read_text()
    assert "conflicting" in ev


# -- B: native resolver round trip --------------------------------------------

def t_native_resolver_roundtrip(tmp):
    f, c = rig(tmp)
    impl = conflicting_pair(f.repo, "T24")
    add_approved(c, "T24", impl, ["same.txt"])
    c.merge_start("ms-1", "T24", actor=MAINT)
    head = git(f.repo, "rev-parse", "HEAD").stdout.strip()
    c.integration_conflict("ic-1", "T24", classification="conflict",
                           reason="merge conflict: same.txt",
                           base=head, conflict_paths=["same.txt"],
                           actor=MAINT)
    agents = Agents()
    r = Runner(c, NativeBackend(agents), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    r.tick()
    name = "int-t24"
    assert name in agents.started, agents.started
    recdir = Path(agents.started[name])
    assert (recdir / ".git").exists()
    # #235: the pane starts CLEAN - interactive agents refuse to start in a
    # mid-merge tree; RECOVERY.md carries the brief and the resolver runs
    # the merge itself as its first act.
    assert "same.txt" not in git(recdir, "ls-files", "-u").stdout, \
        "#235: resolver must start on a reset tree, not mid-merge"
    assert (recdir / "RECOVERY.md").exists()
    t = c.state().get("T24")
    assert t.integration["resolver"] == name
    assert t.attempts == 1 and t.repairs == 0
    # the tab says what the pane is doing (#feature: labelled herdr tabs)
    assert agents.labels.get(name) == "T24 resolve: tT24", agents.labels
    # the prompt carries both revisions and the submit/escalate commands
    p = agents.prompts.get(name, "")
    assert "resolve submit" in p and "resolve escalate" in p, p[:200]
    assert "RECOVERY.md" in p, "prompt must name the brief (#235)"
    # the resolver resolves: its first act is the merge RECOVERY.md names,
    # then both sides kept, markers gone
    git(recdir, "merge", impl)   # conflicts on purpose, as briefed
    (recdir / "same.txt").write_text("IMPL\nTARGET\n")
    git(recdir, "add", "-A")
    r.tick()                                   # marks the idle window
    r.tick()                                   # grace elapsed -> finalize
    t = c.state().get("T24")
    assert t.status == "review_ready", (t.status, t.integration)
    R = t.commit
    assert R != impl
    assert git(f.repo, "merge-base", "--is-ancestor", impl, R).returncode == 0
    assert git(f.repo, "merge-base", "--is-ancestor", head, R).returncode == 0
    assert t.integration["resolved"] and t.integration["resolution"] == R
    # focused independent review + approval of the RESOLVED tree, then done
    c.verdict("vd-R", "T24", reviewer="r2", decision="accept", findings=[],
              review_of=R, actor=REV)
    c.approve("ap-R", "T24", approver="a2", decision="accept", findings=[],
              review_of=R, actor=APP)
    assert c.state().get("T24").status == "merge_ready"
    r.tick()
    settled = 0
    while c.state().get("T24").status != "done" and settled < 10:
        r.tick()
        settled += 1
    t = c.state().get("T24")
    assert t.status == "done", t.projection()
    assert t.attempts == 1 and t.repairs == 0, \
        "no full implementation round was consumed"


# -- C: independence protects the resolved tree --------------------------------

def t_resolver_cannot_self_certify(tmp):
    f, c = rig(tmp)
    impl = conflicting_pair(f.repo, "T24")
    add_approved(c, "T24", impl, ["same.txt"])
    c.merge_start("ms-0", "T24", actor=MAINT)
    c.integration_conflict("ic-1", "T24", classification="conflict",
                           reason="merge conflict", conflict_paths=["same.txt"],
                           actor=MAINT)
    c.recover_claim("rc-1", "T24", integrator="int-T24", actor=INTEG)
    R = "a" * 40
    try:
        c.resolve_submit("rs-1", "T24", integrator="int-T24", commit=R,
                         evidence="done", actor=INTEG)
    except Rejection as e:
        # controller accepts a syntactic sha; git validation lives in the
        # runner/CLI - this op only records. If it refused, show why.
        raise AssertionError(f"resolve_submit unexpectedly refused: {e}")
    assert c.state().get("T24").status == "review_ready"
    try:
        c.verdict("vd-x", "T24", reviewer="int-T24", decision="accept",
                  findings=[], review_of=R, actor=REV)
        raise AssertionError("resolver must not review its own resolution")
    except Rejection as e:
        assert "own resolution" in str(e), str(e)
    c.verdict("vd-ok", "T24", reviewer="r2", decision="accept", findings=[],
              review_of=R, actor=REV)
    try:
        c.approve("ap-x", "T24", approver="int-T24", decision="accept",
                  findings=[], review_of=R, actor=APP)
        raise AssertionError("resolver must not approve its own resolution")
    except Rejection as e:
        assert "own resolution" in str(e), str(e)


# -- D/E: escalation, staleness, restart --------------------------------------

def t_escalation_returns_to_implementation(tmp):
    f, c = rig(tmp)
    impl = conflicting_pair(f.repo, "T24")
    add_approved(c, "T24", impl, ["same.txt"])
    c.merge_start("ms-0", "T24", actor=MAINT)
    c.integration_conflict("ic-1", "T24", classification="conflict",
                           reason="merge conflict", conflict_paths=["same.txt"],
                           actor=MAINT)
    c.recover_claim("rc-1", "T24", integrator="int-T24", actor=INTEG)
    c.resolve_escalate("re-1", "T24", integrator="int-T24",
                       reason="resolution requires changing the event schema",
                       actor=INTEG)
    t = c.state().get("T24")
    assert t.status == "proposed"
    assert t.repairs == 1, "escalation is the charged transition"
    assert any("integration_defect" in str(x) for x in t.findings), t.findings
    # the superseded resolver has no authority left
    try:
        c.resolve_submit("rs-late", "T24", integrator="int-T24",
                         commit="b" * 40, evidence="late", actor=INTEG)
        raise AssertionError("stale resolver must be refused")
    except Rejection:
        pass


def t_restart_and_stale_lease(tmp):
    f, c = rig(tmp)
    impl = conflicting_pair(f.repo, "T24")
    add_approved(c, "T24", impl, ["same.txt"])
    c.merge_start("ms-0", "T24", actor=MAINT)
    c.integration_conflict("ic-1", "T24", classification="conflict",
                           reason="merge conflict", conflict_paths=["same.txt"],
                           actor=MAINT)
    c.recover_claim("rc-1", "T24", integrator="int-T24", actor=INTEG)
    c2 = Controller(f)                          # controller restart
    t = c2.state().get("T24")
    assert t.status == "integration_conflict"
    assert t.integration["resolver"] == "int-T24"
    try:
        c2.resolve_submit("rs-mallory", "T24", integrator="mallory",
                          commit="c" * 40, evidence="x", actor=INTEG)
        raise AssertionError("non-resolver must be refused")
    except Rejection as e:
        assert "leased to" in str(e), str(e)
    # a re-claim replaces the resolver deterministically; the old one goes stale
    c2.recover_claim("rc-2", "T24", integrator="int2-T24", actor=INTEG)
    try:
        c2.resolve_submit("rs-old", "T24", integrator="int-T24",
                          commit="d" * 40, evidence="x", actor=INTEG)
        raise AssertionError("superseded resolver must be refused")
    except Rejection:
        pass
    c2.resolve_submit("rs-new", "T24", integrator="int2-T24",
                      commit="e" * 40, evidence="ok", actor=INTEG)
    assert c2.state().get("T24").status == "review_ready"


# -- F: target advancement ------------------------------------------------------

def t_target_advance_reworks_resolution(tmp):
    f, c = rig(tmp)
    impl = conflicting_pair(f.repo, "T24")
    add_approved(c, "T24", impl, ["same.txt"])
    head1 = git(f.repo, "rev-parse", "HEAD").stdout.strip()
    c.merge_start("ms-0", "T24", actor=MAINT)
    c.integration_conflict("ic-1", "T24", classification="conflict",
                           reason="merge conflict", base=head1,
                           conflict_paths=["same.txt"], actor=MAINT)
    c.recover_claim("rc-1", "T24", integrator="int-T24", base=head1, actor=INTEG)
    R = "f" * 40
    c.resolve_submit("rs-1", "T24", integrator="int-T24", commit=R,
                     evidence="resolved", actor=INTEG)
    accepted_review = dict(c.state().get("T24").integration["accepted"])
    c.verdict("vd-R", "T24", reviewer="r2", decision="accept", findings=[],
              review_of=R, actor=REV)
    c.approve("ap-R", "T24", approver="a2", decision="accept", findings=[],
              review_of=R, actor=APP)
    # target advances before the publish: the integration attempt conflicts
    c.merge_start("ms-R", "T24", actor=MAINT)
    head2 = "0" * 40
    c.integration_conflict("ic-2", "T24", classification="conflict",
                           reason="merge conflict: target advanced",
                           base=head2, conflict_paths=["other.txt"],
                           actor=MAINT)
    t = c.state().get("T24")
    assert t.status == "integration_conflict"
    assert t.integration["attempts"] == 2
    assert t.commit == impl, \
        "the unreviewed resolution is dropped; the accepted tip returns"
    assert t.integration["impl_commit"] == impl
    assert t.integration["accepted"] == accepted_review, \
        "the original acceptance evidence survives both cycles"


# -- G: recovery is bounded separately and visibly ------------------------------

def t_recovery_cap_raises_decision(tmp):
    f, c = rig(tmp)
    impl = conflicting_pair(f.repo, "T24")
    add_approved(c, "T24", impl, ["same.txt"])
    c.merge_start("ms-1", "T24", actor=MAINT)
    c.integration_conflict("ic-1", "T24", classification="conflict",
                           reason="merge conflict", conflict_paths=["same.txt"],
                           actor=MAINT)
    # four full recovery cycles: resolve -> review -> approve -> merge -> conflict
    for i in range(2, model.RECOVER_CAP + 2):
        sha = f"{i:040d}"
        c.recover_claim(f"rc-{i}", "T24", integrator=f"int-{i}", actor=INTEG)
        c.resolve_submit(f"rs-{i}", "T24", integrator=f"int-{i}", commit=sha,
                         evidence="r", actor=INTEG)
        c.verdict(f"vd-{i}", "T24", reviewer=f"r{i}", decision="accept",
                  findings=[], review_of=sha, actor=REV)
        c.approve(f"ap-{i}", "T24", approver=f"a{i}", decision="accept",
                  findings=[], review_of=sha, actor=APP)
        c.merge_start(f"ms-{i}", "T24", actor=MAINT)
        c.integration_conflict(f"ic-{i}", "T24", classification="conflict",
                               reason="merge conflict again",
                               conflict_paths=["same.txt"], actor=MAINT)
    t = c.state().get("T24")
    assert t.integration["attempts"] == model.RECOVER_CAP + 1
    assert t.repairs == 0 and t.attempts == 1
    ds = blockers.compute(c.state(), capacity=c.capacity, policy=c.policy,
                          laws_list=[], objectives_declared={})
    ub = [d for d in ds if d["kind"] == "integration_unresolved"]
    assert ub and ub[0]["tickets"] == ["T24"], ds
    # and dispatch honors the cap: no fifth resolver
    agents = Agents()
    r = Runner(c, NativeBackend(agents), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    r.tick()
    assert c.state().get("T24").integration.get("resolver") in (None, "")
    assert "int-t24" not in agents.started


# -- H: a stale resolver slot cannot storm the re-claim (#215) -----------------

def _conflict_t24(f, c):
    impl = conflicting_pair(f.repo, "T24")
    add_approved(c, "T24", impl, ["same.txt"])
    c.merge_start("ms-1", "T24", actor=MAINT)
    c.integration_conflict("ic-1", "T24", classification="conflict",
                           reason="merge conflict", conflict_paths=["same.txt"],
                           actor=MAINT)


def t_stale_slot_released_before_reclaim(tmp):
    # the storm: the previous attempt reserved the int- slot but died
    # before any intent existed (refused launch, failed auto-resolution).
    # Pre-fix every tick: claim (epoch+1) -> launch refused "already holds
    # a slot" -> note -> repeat; T15 burned 161 epochs in 30 min and no
    # cap engaged. The recover path owns its session name: it releases
    # the stale reservation, and the slot is reserved BEFORE the re-claim
    # so a refused launch can never consume a resolve_epoch.
    f, c = rig(tmp)
    _conflict_t24(f, c)
    c.recover_claim("rc-1", "T24", integrator="int-t24", actor=INTEG)
    c.worker_start("ws-1", "int-t24", role="integrator", ticket="T24",
                   kind="recover", actor=INTEG)      # leaked: no pane
    agents = Agents()
    r = Runner(c, NativeBackend(agents), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    r.tick()
    assert "int-t24" in agents.started, \
        f"stale slot wedged recovery: {r._blocked.get('recover')}"
    t = c.state().get("T24")
    assert t.integration["resolve_epoch"] == 3, \
        f"exactly one re-claim past the leaked epoch 2, got {t.integration['resolve_epoch']}"
    assert "int-t24" in c.state().reservations, \
        "the launched resolver must hold exactly one slot"
    # the resolver is mid-turn (conflict unresolved): the finalize pass
    # must leave it alone, and dispatch must not re-claim over a live pane
    agents.statuses["int-t24"] = "working"
    r.tick()
    r.tick()
    assert c.state().get("T24").integration["resolve_epoch"] == 3, \
        "a live resolver must not re-claim: the epoch is stable"


def t_crash_between_events_self_heals(tmp):
    # crash landed between worker.start and recover_claim: the slot is
    # held but the ledger names no resolver, so the path cannot know the
    # holder is its own. Pre-fix: claim (epoch+1) -> refused -> storm.
    # Post-fix the wake-release clears the slot and the launch proceeds.
    f, c = rig(tmp)
    _conflict_t24(f, c)
    c.worker_start("ws-1", "int-t24", role="integrator", ticket="T24",
                   kind="recover", actor=INTEG)
    agents = Agents()
    r = Runner(c, NativeBackend(agents), cwd=str(f.repo),
               bin_path=str(REPO / "bin" / "codic"))
    r.tick()
    assert "int-t24" in agents.started, \
        f"orphan slot wedged recovery: {r._blocked.get('recover')}"
    assert c.state().get("T24").integration["resolve_epoch"] == 2


if __name__ == "__main__":
    for name, fn in [
        ("conflict preserves acceptance", t_conflict_preserves_acceptance),
        ("native resolver roundtrip", t_native_resolver_roundtrip),
        ("resolver cannot self-certify", t_resolver_cannot_self_certify),
        ("escalation returns to implementation", t_escalation_returns_to_implementation),
        ("restart and stale lease", t_restart_and_stale_lease),
        ("target advance reworks resolution", t_target_advance_reworks_resolution),
        ("recovery cap raises decision", t_recovery_cap_raises_decision),
        ("stale slot released before reclaim", t_stale_slot_released_before_reclaim),
        ("crash between events self heals", t_crash_between_events_self_heals),
    ]:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("ALL PASSED")
