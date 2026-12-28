#!/usr/bin/env python3
"""M2 lifecycle proof for Codicil V2: review -> approval -> merge -> done.

Run: python3 tests/test_m2.py
No network, no LLM, no database. Deterministic mock approvers/validators and a
mock merge backend stand in for real agents and Git. Every M2 property from the
amendment is asserted:

  * the canonical lifecycle is always-on (no bypass states);
  * review acceptance is distinct from final approval;
  * a verdict binds the exact commit, contract identity and evidence;
  * reviewer/approver model-family independence is enforced mechanically;
  * a change to reviewed source invalidates the verdict (re-review required);
  * merge success is verified against actual external state before done;
  * dependencies become satisfied only after successful integration;
  * merge intent is persisted before the external Git action;
  * an interrupted merge is reconciled from actual Git state, never assumed;
  * rejected implementation work and findings survive for the next attempt;
  * a crash between claim, launch-intent and launch cannot double-launch;
  * a terminated worker cannot act on a superseded assignment.
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import evidence  # noqa: E402
from codic_fleet.backend import MockBackend  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic_fleet.intents import Intents  # noqa: E402
from codic_fleet.merge import MockMergeBackend  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.reconciler import reconcile  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402
from codic_fleet import install as fleet_install  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "test"}
REV = {"role": "reviewer", "id": "test"}
APP = {"role": "approver", "id": "test"}
BIN = str(REPO / "bin" / "codic")

CAPACITY = """
[pool]
global = 4

[providers.p]
available = true
quota = "available"

[models.impl-a]
family = "alpha"
provider = "p"
[models.rev-a]
family = "alpha"
provider = "p"
[models.rev-b]
family = "beta"
provider = "p"
[models.app-c]
family = "gamma"
provider = "p"

[roles.implementer]
models = ["impl-a"]
[roles.reviewer]
models = ["rev-a", "rev-b"]
independent_of = ["implementer"]
[roles.approver]
models = ["app-c"]
independent_of = ["implementer", "reviewer"]
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-m2-"))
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


def new_codic(tmp: Path, *, capacity: str | None = None) -> Codic:
    f = Codic(tmp / ".codic")
    f.ensure()
    if capacity:
        f.capacity_path.write_text(capacity)
    return f


def add(c: Controller, tid, deps=()):
    return c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                        question=f"Q{tid}?", acceptance="true", files=["a.py"],
                        deps=list(deps), priority=0, actor=MAINT)


def control(tmp: Path, worker, review, approver=None) -> str:
    p = tmp / "control.json"
    doc = {"worker": worker, "review": review}
    if approver is not None:
        doc["approver"] = approver
    p.write_text(json.dumps(doc))
    return str(p)


def runner_for(f: Codic, ctrl: str, *, max_workers=3, ttl=3600, merge_backend=None):
    c = fleet_install(Controller(f, lease_ttl_secs=ttl))
    b = MockBackend(f.sessions_dir)
    return Runner(c, b, control=ctrl, cwd=str(f.root), max_workers=max_workers,
                  bin_path=BIN, merge_backend=merge_backend)


def drive(runner: Runner, *, max_ticks=400, settle=0.02):
    for _ in range(max_ticks):
        runner.tick()
        st = runner.c.state()
        if st.tickets and all(t.status in ("done", "cancelled") for t in st.tickets.values()):
            return st
        time.sleep(settle)
    return runner.c.state()


def to_review(c: Controller, tid, commit="c1", ev="evidence-body"):
    """claim -> submit -> review_ready, returning the lease epoch."""
    cl = c.claim(f"c-{tid}", tid, worker="w1", actor=IMPL)
    ep = cl.result["lease_epoch"]
    c.submit(f"s-{tid}", tid, worker="w1", lease_epoch=ep, commit=commit,
             evidence=ev, actor=IMPL)
    return ep


# -- canonical lifecycle ---------------------------------------------------
def t_full_lifecycle(tmp):
    c = fleet_install(Controller(new_codic(tmp)))
    add(c, "1")
    to_review(c, "1")
    assert c.state().get("1").status == "review_ready"
    c.verdict("v1", "1", reviewer="r1", decision="accept", findings=[],
              review_of="c1", actor=REV)
    assert c.state().get("1").status == "approval_ready", "review != approval"
    c.approve("a1", "1", approver="p1", decision="accept", findings=[],
              review_of="c1", actor=APP)
    assert c.state().get("1").status == "merge_ready"
    c.merge_start("ms1", "1", actor=MAINT)
    assert c.state().get("1").status == "merging"
    c.merge_complete("mc1", "1", merge_commit="m-1", actor=MAINT)
    t = c.state().get("1")
    assert t.status == "done" and t.merge_commit == "m-1", t.projection()


def t_no_skip_stages(tmp):
    # approval cannot precede review; merge cannot precede approval
    c = fleet_install(Controller(new_codic(tmp)))
    add(c, "1")
    to_review(c, "1")
    try:
        c.approve("a1", "1", approver="p1", decision="accept", findings=[],
                  review_of="c1", actor=APP)
        raise AssertionError("approval before review must be refused")
    except Rejection as e:
        assert "approval_ready" in str(e), str(e)
    c.verdict("v1", "1", reviewer="r1", decision="accept", findings=[],
              review_of="c1", actor=REV)
    try:
        c.merge_start("ms1", "1", actor=MAINT)
        raise AssertionError("merge before approval must be refused")
    except Rejection as e:
        assert "merge_ready" in str(e), str(e)


# -- verdict binding -------------------------------------------------------
def t_verdict_binds_commit_contract_evidence(tmp):
    f = new_codic(tmp)
    c = fleet_install(Controller(f))
    add(c, "1")
    to_review(c, "1", commit="c1", ev="the-evidence-body")
    t = c.state().get("1")
    # evidence is content-addressed, not the raw body
    assert t.evidence == evidence.digest("the-evidence-body"), t.evidence
    assert (f.evidence_dir / t.evidence).exists(), "evidence body not stored"
    # verdict on the wrong commit is refused
    try:
        c.verdict("v1", "1", reviewer="r1", decision="accept", findings=[],
                  review_of="other", actor=REV)
        raise AssertionError("verdict on wrong commit must be refused")
    except Rejection as e:
        assert "bound to" in str(e), str(e)
    c.verdict("v1", "1", reviewer="r1", decision="accept", findings=[],
              review_of="c1", actor=REV)
    r = c.state().get("1").review
    assert r["commit"] == "c1" and r["contract"] == t.pinned_contract, r
    assert r["evidence"] == t.evidence, "verdict must bind the submitted evidence"


# -- mechanical independence ----------------------------------------------
def t_independence_enforced(tmp):
    c = fleet_install(Controller(new_codic(tmp, capacity=CAPACITY)))
    add(c, "1")
    c.claim("c1", "1", worker="w1", model_id="impl-a", actor=IMPL)   # family alpha
    c.submit("s1", "1", worker="w1", lease_epoch=1, commit="c1", evidence="e", actor=IMPL)
    assert c.state().get("1").impl_family == "alpha"
    # reviewer from the implementer's family is refused
    try:
        c.verdict("v1", "1", reviewer="r1", decision="accept", findings=[],
                  review_of="c1", model_id="rev-a", actor=REV)
        raise AssertionError("same-family reviewer must be refused")
    except Rejection as e:
        assert "independence" in str(e), str(e)
    # a different family is accepted
    c.verdict("v1", "1", reviewer="r1", decision="accept", findings=[],
              review_of="c1", model_id="rev-b", actor=REV)   # family beta
    assert c.state().get("1").status == "approval_ready"
    # approver must differ from BOTH implementer (alpha) and reviewer (beta)
    try:
        c.approve("a1", "1", approver="p1", decision="accept", findings=[],
                  review_of="c1", model_id="rev-b", actor=APP)
        raise AssertionError("approver sharing the reviewer family must be refused")
    except Rejection as e:
        assert "independence" in str(e), str(e)
    c.approve("a1", "1", approver="p1", decision="accept", findings=[],
              review_of="c1", model_id="app-c", actor=APP)   # family gamma
    assert c.state().get("1").status == "merge_ready"


def t_independence_fails_closed(tmp):
    # independence configured but the actor's family is unknown -> refuse
    c = fleet_install(Controller(new_codic(tmp, capacity=CAPACITY)))
    add(c, "1")
    c.claim("c1", "1", worker="w1", model_id="impl-a", actor=IMPL)
    c.submit("s1", "1", worker="w1", lease_epoch=1, commit="c1", evidence="e", actor=IMPL)
    try:
        c.verdict("v1", "1", reviewer="r1", decision="accept", findings=[],
                  review_of="c1", actor=REV)   # no model -> family unknown
        raise AssertionError("unknown-family reviewer must fail closed")
    except Rejection as e:
        assert "family unknown" in str(e), str(e)


# -- stale-verdict invalidation -------------------------------------------
def t_source_change_invalidates_verdict(tmp):
    c = fleet_install(Controller(new_codic(tmp)))
    add(c, "1")
    to_review(c, "1", commit="c1")
    c.verdict("v1", "1", reviewer="r1", decision="accept", findings=[],
              review_of="c1", actor=REV)
    assert c.state().get("1").status == "approval_ready"
    # maintainer requeues (source will change): the accepted verdict is void
    c.requeue("rq", "1", reason="rework", actor=MAINT)
    assert c.state().get("1").review == {}, "requeue must clear the verdict"
    # a fresh attempt must be re-reviewed, not silently approved
    cl = c.claim("c2", "1", worker="w2", actor=IMPL)
    c.submit("s2", "1", worker="w2", lease_epoch=cl.result["lease_epoch"],
             commit="c2", evidence="e2", actor=IMPL)
    assert c.state().get("1").status == "review_ready", "new commit needs a fresh review"
    # approval of the stale revision is refused: review is bound to c1, not c2
    try:
        c.approve("a1", "1", approver="p1", decision="accept", findings=[],
                  review_of="c2", actor=APP)
        raise AssertionError("approval without a current accepted review must fail")
    except Rejection as e:
        assert "approval_ready" in str(e) or "review" in str(e), str(e)


# -- merge verification ----------------------------------------------------
def t_merge_verified_before_done(tmp):
    f = new_codic(tmp)
    c = fleet_install(Controller(f))
    mb = MockMergeBackend(f.sessions_dir / "refs")
    add(c, "1")
    to_review(c, "1", commit="c1")
    c.verdict("v1", "1", reviewer="r1", decision="accept", findings=[],
              review_of="c1", actor=REV)
    c.approve("a1", "1", approver="p1", decision="accept", findings=[],
              review_of="c1", actor=APP)
    # done is refused until the ticket is actually merging
    try:
        c.merge_complete("mc0", "1", merge_commit="m", actor=MAINT)
        raise AssertionError("done before merge_start must be refused")
    except Rejection:
        pass
    c.merge_start("ms1", "1", actor=MAINT)
    res = mb.integrate("1", "c1", "main")
    assert res.ok and mb.contains("c1", "main")
    c.merge_complete("mc1", "1", merge_commit=res.merge_commit, actor=MAINT)
    assert c.state().get("1").status == "done"


def t_merge_failure_reworks(tmp):
    f = new_codic(tmp)
    fail = f.sessions_dir / "fail.txt"
    fail.write_text("c1\n")
    mb = MockMergeBackend(f.sessions_dir / "refs", fail_file=fail)
    c = fleet_install(Controller(f))
    add(c, "1")
    to_review(c, "1", commit="c1")
    c.verdict("v1", "1", reviewer="r1", decision="accept", findings=[],
              review_of="c1", actor=REV)
    c.approve("a1", "1", approver="p1", decision="accept", findings=[],
              review_of="c1", actor=APP)
    c.merge_start("ms1", "1", actor=MAINT)
    res = mb.integrate("1", "c1", "main")
    assert not res.ok, "conflicting commit must fail integration"
    c.merge_fail("mf1", "1", reason=res.reason, actor=MAINT)
    t = c.state().get("1")
    assert t.status == "proposed", t.status
    assert any("merge_failure" in str(x) for x in t.findings), t.findings


# -- dependency gated on integration --------------------------------------
def t_dependency_after_integration(tmp):
    c = fleet_install(Controller(new_codic(tmp)))
    add(c, "1"); add(c, "2", deps=["1"])
    to_review(c, "1", commit="c1")
    c.verdict("v1", "1", reviewer="r1", decision="accept", findings=[],
              review_of="c1", actor=REV)
    c.approve("a1", "1", approver="p1", decision="accept", findings=[],
              review_of="c1", actor=APP)
    # approved but not yet integrated: dependent stays blocked
    try:
        c.claim("c2", "2", worker="w2", actor=IMPL)
        raise AssertionError("dependent must stay blocked before integration")
    except Rejection as e:
        assert "blocked" in str(e), str(e)
    c.merge_start("ms1", "1", actor=MAINT)
    c.merge_complete("mc1", "1", merge_commit="m-1", actor=MAINT)
    # only after done does the dependent become claimable
    c.claim("c2", "2", worker="w2", actor=IMPL)
    assert c.state().get("2").status == "implementing"


# -- runner: intent before git, interrupted merge reconciled --------------
def t_runner_intent_before_git_and_done(tmp):
    f = new_codic(tmp)
    c = fleet_install(Controller(f))
    add(c, "1")
    ctrl = control(tmp, {"*": "submit"}, {"*": "accept"}, {"*": "accept"})
    mb = MockMergeBackend(f.sessions_dir / "refs")
    r = runner_for(f, ctrl, max_workers=3, merge_backend=mb)
    st = drive(r)
    assert st.tickets["1"].status == "done", st.tickets["1"].status
    # merge intent was persisted before the external action
    by_sess = Intents(f.intents_dir).by_session()
    assert any(v.get("kind") == "merge" for v in by_sess.values()), \
        "no merge intent recorded"
    # the integration actually landed in the mock target branch
    assert mb.contains(st.tickets["1"].commit, "main")


def t_interrupted_merge_reconciled(tmp):
    # crash after integrate but before merge_complete: reconcile from actual state
    f = new_codic(tmp)
    c = fleet_install(Controller(f))
    mb = MockMergeBackend(f.sessions_dir / "refs")
    add(c, "1")
    to_review(c, "1", commit="c1")
    c.verdict("v1", "1", reviewer="r1", decision="accept", findings=[],
              review_of="c1", actor=REV)
    c.approve("a1", "1", approver="p1", decision="accept", findings=[],
              review_of="c1", actor=APP)
    c.merge_start("ms1", "1", actor=MAINT)
    mb.integrate("1", "c1", "main")     # external action succeeded...
    # ...but the controller never recorded completion (crash). The runner's
    # merge pass sees the commit already in the target and completes it.
    ctrl = control(tmp, {"*": "submit"}, {"*": "accept"}, {"*": "accept"})
    r = runner_for(f, ctrl, max_workers=3, merge_backend=mb)
    for _ in range(10):
        r.tick()
        if c.state().get("1").status == "done":
            break
        time.sleep(0.02)
    assert c.state().get("1").status == "done", c.state().get("1").status


# -- reject preserves work -------------------------------------------------
def t_reject_preserves_work(tmp):
    c = fleet_install(Controller(new_codic(tmp)))
    add(c, "1")
    to_review(c, "1", commit="c1")
    c.verdict("v1", "1", reviewer="r1", decision="reject",
              findings=["missing null check"], review_of="c1", actor=REV)
    t = c.state().get("1")
    assert t.status == "proposed"
    assert "missing null check" in t.findings, t.findings
    assert any(isinstance(f, dict) and f.get("rejected_commit") == "c1"
               for f in t.findings), "rejected work must be preserved"
    # the next attempt inherits the findings
    c.claim("c2", "1", worker="w2", actor=IMPL)
    assert "missing null check" in c.state().get("1").findings


# -- crash between claim, intent, launch ----------------------------------
def t_crash_between_claim_and_launch(tmp):
    f = new_codic(tmp)
    c = fleet_install(Controller(f))
    b = MockBackend(f.sessions_dir)
    add(c, "1")
    # claim committed and a launch intent recorded, but the worker never started
    c.claim("c1", "1", worker="w1-e1", actor=IMPL)
    Intents(f.intents_dir).record("launch-1", kind="implement", ticket="1",
                                  session="w1-e1", cmd=["true"], cwd=str(f.root),
                                  env={}, lease_epoch=1)
    rep = reconcile(c, b)
    assert "1" in rep["pending"], rep          # uncertain: do not relaunch blindly
    assert rep["expired"] == [], rep           # lease still fresh
    # a second reconcile must not spawn a duplicate owner
    rep2 = reconcile(c, b)
    assert rep2["busy"] == [] and rep2["expired"] == [], rep2
    assert c.state().get("1").status == "implementing"


# -- terminated worker cannot touch a newer assignment --------------------
def t_termination_cannot_affect_newer(tmp):
    c = fleet_install(Controller(new_codic(tmp)))
    add(c, "1")
    ep = to_review(c, "1", commit="c1")
    # maintainer requeues: epoch advances, the old worker is fenced out
    c.requeue("rq", "1", reason="takeover", actor=MAINT)
    try:
        c.submit("s2", "1", worker="w1", lease_epoch=ep, commit="cX", evidence="e", actor=IMPL)
        raise AssertionError("terminated worker must not submit on a superseded epoch")
    except Rejection as e:
        assert ("superseded" in str(e) or "stale" in str(e)
                or "not accepting" in str(e)), str(e)
    # and its verdict cannot land either (ticket no longer review_ready)
    try:
        c.verdict("v2", "1", reviewer="r1", decision="accept", findings=[],
                  review_of="c1", actor=REV)
        raise AssertionError("stale verdict must not apply to a requeued ticket")
    except Rejection as e:
        assert "review_ready" in str(e), str(e)


# -- runner: approval rejection reworks -----------------------------------
def t_approval_reject_reworks(tmp):
    f = new_codic(tmp)
    c = fleet_install(Controller(f))
    add(c, "1")
    # reviewer accepts, approver rejects once then accepts
    ctrl = control(tmp, {"*": "submit"}, {"*": "accept"},
                   {"1": {"c-1-e1": "reject"}, "*": "accept"})
    r = runner_for(f, ctrl, max_workers=3)
    # drive until the ticket is back to proposed after the approval rejection
    saw_rework = False
    for _ in range(200):
        r.tick()
        st = r.c.state()
        t = st.tickets["1"]
        if t.status == "proposed" and t.attempts >= 1 and t.review == {} and t.commit:
            saw_rework = True
        if t.status == "done":
            break
        time.sleep(0.02)
    # the approval rejection must have fenced the attempt (epoch bumped) and
    # cleared the review; the ticket eventually completes on a later attempt
    assert saw_rework or r.c.state().tickets["1"].lease_epoch >= 2, \
        "approval rejection did not rework the ticket"


if __name__ == "__main__":
    tests = [
        ("full lifecycle", t_full_lifecycle),
        ("no skip stages", t_no_skip_stages),
        ("verdict binds commit+contract+evidence", t_verdict_binds_commit_contract_evidence),
        ("mechanical independence", t_independence_enforced),
        ("independence fails closed", t_independence_fails_closed),
        ("source change invalidates verdict", t_source_change_invalidates_verdict),
        ("merge verified before done", t_merge_verified_before_done),
        ("merge failure reworks", t_merge_failure_reworks),
        ("dependency after integration", t_dependency_after_integration),
        ("runner intent-before-git + done", t_runner_intent_before_git_and_done),
        ("interrupted merge reconciled", t_interrupted_merge_reconciled),
        ("reject preserves work", t_reject_preserves_work),
        ("crash between claim and launch", t_crash_between_claim_and_launch),
        ("termination cannot affect newer", t_termination_cannot_affect_newer),
        ("approval reject reworks", t_approval_reject_reworks),
    ]
    for name, fn in tests:
        check(name, fn)
    print()
    if FAILURES:
        print(f"FAILED ({len(FAILURES)}):")
        for f in FAILURES:
            print(f"  - {f}")
        sys.exit(1)
    print(f"ALL PASSED ({len(tests)})")
