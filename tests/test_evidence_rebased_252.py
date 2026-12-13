#!/usr/bin/env python3
"""Evidence-based rejection: the sha-door must admit a fresh bundle (#252).

The incident (ninox T17, 2026-12-13): an approver rejected commit X
because the acceptance MANIFEST was a revision-field relabel of an older
bundle - the finding demanded fresh exact-commit acceptance evidence, not
a code change. The next attempt re-ran the acceptance chain; the tree was
already exactly what had been reviewed, so collection finalized X again
with a NEW evidence digest - and the #154 sha-door refused it before the
op key (ticket, commit, evidence) was ever considered. Fleet burned two
attempts and five corrective turns on an evidence-only corrective action
the ledger could not ingest.

#252 (option a, narrowly): when the newest rejection of X is
EVIDENCE-BASED - its findings reference the rejected bundle, by digest or
in evidence terms - the same-sha resubmit passes the door iff the
submitted evidence digest is new, re-binding the verdict to (commit, new
evidence). Code-based rejections keep the door closed.

Run: python3 tests/test_evidence_rebased_252.py
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import model  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic import evidence as evstore  # noqa: E402
from codic.paths import Codic  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "w-a"}
REV = {"role": "reviewer", "id": "r1"}

CAP = """
[pool]
global = 4
[providers.p]
available = true
quota = "available"
[models.i]
family = "i"
provider = "p"
cost = "free"
[roles.implementer]
models = ["i"]
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""

FAILURES: list[str] = []

E1_TEXT = "acceptance chain run log, bundle rev 7 (relabeled from rev 4)\n"
E2_TEXT = "acceptance chain run log, fresh capture at exact commit, exits 0\n"


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-252-"))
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


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def rig(tmp):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    git(f.repo, "init", "-q", "-b", "main")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit",
        "--allow-empty", "-qm", "base")
    c = Controller(f)
    c.add_ticket("add-T", "T", title="verify chain", role="implementer",
                 question="is the chain green?",
                 acceptance="verify.sh exits 0", files=["a.py"], deps=[],
                 actor=MAINT)
    return f, c


def submit_work(f, c, *, evidence):
    """claim -> commit real work -> submit with `evidence`."""
    epoch = c.claim("cl", "T", worker="w-a", actor=IMPL,
                    session="w-a").result["lease_epoch"]
    (f.repo / "a.py").write_text("work\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit",
        "-qm", "work")
    commit = git(f.repo, "rev-parse", "HEAD").stdout.strip()
    c.submit("sub-1", "T", worker="w-a", lease_epoch=epoch, commit=commit,
             evidence=evidence, actor=IMPL)
    assert c.state().get("T").status == "review_ready"
    return commit


def reject(c, commit, findings, op):
    c.verdict(op, "T", reviewer="r1", decision="reject",
              findings=findings, review_of=commit, actor=REV)
    return c.state().get("T")


# -- controller lifecycle (e2e) --------------------------------------------------

def t_evidence_based_reject_admits_fresh_bundle(tmp):
    f, c = rig(tmp)
    commit = submit_work(f, c, evidence=E1_TEXT)
    e1 = c.state().get("T").evidence
    t = reject(c, commit, [f"the submitted manifest is a revision-field "
                           f"relabel of bundle {e1[:12]}; submit fresh "
                           f"exact-commit acceptance evidence with the "
                           f"historical bundle preserved"], "vd-1")
    assert t.status == "proposed"
    # #252: the reject marker records the bundle the verdict bound to.
    marker = [x for x in t.findings if isinstance(x, dict)
              and x.get("rejected_commit")][0]
    assert marker["rejected_evidence"] == e1
    # re-claim; the tree is already complete: resubmit the SAME commit
    # with fresh evidence (the only corrective action the finding names).
    epoch = c.claim("cl-2", "T", worker="w-a", actor=IMPL,
                    session="w-a").result["lease_epoch"]
    out = c.submit("sub-2", "T", worker="w-a", lease_epoch=epoch,
                   commit=commit, evidence=E2_TEXT, actor=IMPL)
    assert not out.deduped and c.state().get("T").status == "review_ready"
    assert c.state().get("T").evidence == evstore.digest(E2_TEXT)
    assert c.state().get("T").commit == commit


def t_admitted_resubmit_earns_a_real_decision(tmp):
    f, c = rig(tmp)
    commit = submit_work(f, c, evidence=E1_TEXT)
    e1 = c.state().get("T").evidence
    reject(c, commit, [f"evidence bundle {e1} is a relabel; rerun the "
                       f"acceptance chain and resubmit"], "vd-1")
    epoch = c.claim("cl-2", "T", worker="w-a", actor=IMPL,
                    session="w-a").result["lease_epoch"]
    c.submit("sub-2", "T", worker="w-a", lease_epoch=epoch, commit=commit,
             evidence=E2_TEXT, actor=IMPL)
    # the verdict key (ticket, commit, NEW evidence) is unspent: the fresh
    # bundle earns a real decision instead of duplicate-operation.
    out = c.verdict("vd-2", "T", reviewer="r2", decision="accept",
                    findings=[], review_of=commit, actor=REV)
    assert not out.deduped
    assert c.state().get("T").status == "approval_ready"


def t_code_based_reject_keeps_door_closed(tmp):
    f, c = rig(tmp)
    commit = submit_work(f, c, evidence=E1_TEXT)
    reject(c, commit, ["the handler races the sweeper; serialize the sweep "
                       "under the claim lock"], "vd-1")
    epoch = c.claim("cl-2", "T", worker="w-a", actor=IMPL,
                    session="w-a").result["lease_epoch"]
    try:
        c.submit("sub-2", "T", worker="w-a", lease_epoch=epoch,
                 commit=commit, evidence=E2_TEXT, actor=IMPL)
        raise AssertionError("code-based rejection admitted a same-sha "
                             "resubmit")
    except Rejection as e:
        assert "resubmits already-rejected" in str(e), e
    assert c.state().get("T").status != "review_ready"


def t_identical_bundle_still_closed(tmp):
    f, c = rig(tmp)
    commit = submit_work(f, c, evidence=E1_TEXT)
    e1 = c.state().get("T").evidence
    reject(c, commit, [f"bundle {e1[:12]} relabels the older run log"],
           "vd-1")
    epoch = c.claim("cl-2", "T", worker="w-a", actor=IMPL,
                    session="w-a").result["lease_epoch"]
    try:
        c.submit("sub-2", "T", worker="w-a", lease_epoch=epoch,
                 commit=commit, evidence=E1_TEXT, actor=IMPL)
        raise AssertionError("identical evidence reopened a spent verdict")
    except Rejection as e:
        assert "resubmits already-rejected" in str(e), e


def t_approval_reject_tags_bundle(tmp):
    f, c = rig(tmp)
    commit = submit_work(f, c, evidence=E1_TEXT)
    e1 = c.state().get("T").evidence
    c.verdict("vd-1", "T", reviewer="r1", decision="accept", findings=[],
              review_of=commit, actor=REV)
    c.approve("ap-1", "T", approver="a1", decision="reject",
              findings=["the run log names a stale bundle; resubmit with a "
                        f"fresh capture of {e1[:12]}"], review_of=commit,
              actor={"role": "approver", "id": "a1"})
    t = c.state().get("T")
    marker = [x for x in t.findings if isinstance(x, dict)
              and x.get("rejected_commit")][0]
    assert marker["rejected_evidence"] == e1
    epoch = c.claim("cl-2", "T", worker="w-a", actor=IMPL,
                    session="w-a").result["lease_epoch"]
    c.submit("sub-2", "T", worker="w-a", lease_epoch=epoch, commit=commit,
             evidence=E2_TEXT, actor=IMPL)
    assert c.state().get("T").status == "review_ready"


# -- classifier (unit) -------------------------------------------------------------

def _ticket(findings):
    return model.Ticket(id="T", title="t", role="implementer", priority=0,
                        contract={"question": "q", "acceptance": "a"},
                        contract_digest="d", findings=list(findings))


def t_legacy_marker_without_recorded_bundle_stays_closed(tmp):
    # Journals written before #252 have no bundle pointer (#255 adds the
    # text arm); with no recorded evidence digest either, the door stays
    # closed - the submission cannot be shown to be new against anything.
    t = _ticket(["relabel of the evidence bundle", {"rejected_commit": "abc"}])
    assert t.evidence is None
    assert not model.evidence_rebased_resubmit(t, "abc", "deadbeef" * 8)


def t_digest_prefix_citation(tmp):
    e1 = "40fd" + "a" * 60
    t = _ticket([f"identical raw hashes to bundle {e1[:12]}",
                 {"rejected_commit": "abc", "rejected_evidence": e1}])
    assert model.evidence_rebased_resubmit(t, "abc", "b" * 64)
    assert not model.evidence_rebased_resubmit(t, "abc", e1)  # not new
    assert not model.evidence_rebased_resubmit(t, "abc", "")  # no bundle


def t_code_wording_does_not_open(tmp):
    e1 = "40fd" + "a" * 60
    t = _ticket(["the handler deadlocks when the sweeper reaps mid-repair",
                 {"rejected_commit": "abc", "rejected_evidence": e1}])
    assert not model.evidence_rebased_resubmit(t, "abc", "b" * 64)


def t_superseded_rejection_stays_closed(tmp):
    # Verdict rejections REPLACE the findings list, so via the controller
    # the newest rejected_commit marker is always the newest rejection.
    # A marker for another revision after this one still closes the door.
    e1 = "40fd" + "a" * 60
    e2 = "99ee" + "b" * 60
    t = _ticket([f"bundle {e1[:12]} relabels the older run log",
                 {"rejected_commit": "shaA", "rejected_evidence": e1},
                 {"rejected_commit": "shaB", "rejected_evidence": e2}])
    assert not model.evidence_rebased_resubmit(t, "shaA", "b" * 64)
    t2 = _ticket([f"bundle {e2[:12]} is stale",
                  {"rejected_commit": "shaA", "rejected_evidence": e1},
                  {"rejected_commit": "shaB", "rejected_evidence": e2}])
    assert model.evidence_rebased_resubmit(t2, "shaB", "c" * 64)


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("t_") and callable(fn):
            check(name, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} failure(s):")
        for x in FAILURES:
            print(f"  {x}")
        sys.exit(1)
    print("all passed")
