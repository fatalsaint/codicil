#!/usr/bin/env python3
"""Pointer-less (pre-#252) rejection markers can open the sha-door (#255).

#252 tagged reject markers with the bundle the verdict bound to, and
made a marker WITHOUT that pointer a policy-closed case. The fleet's
incident ticket is exactly one of those: ninox T17, approver rejection
of f2b71748 journaled before the tagging shipped. Deploying main did
not unblock it: the corrective action the rejection demanded - submit
fresh exact-commit acceptance evidence - remained un-performable.

#255 (arm 1): a pointer-less marker opens the door only when the
rejection findings cite a hex digest (12+ chars, the digest display
form) or a strong evidence phrase (evidence bundle / manifest / relabel
/ raw hashes / run log), AND the submission's evidence digest differs
from the ticket's recorded evidence digest. Tagged behavior is
unchanged.

Run: python3 tests/test_legacy_marker_escape_255.py
"""
from __future__ import annotations

import glob
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic import model  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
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

E1_TEXT = "acceptance manifest bundle rev 7 (relabeled from rev 4)\n"
E2_TEXT = "fresh exact-commit acceptance capture, chain exits 0\n"

# the fleet's actual wording (ninox T17, journal reject of f2b71748)
T17_FINDINGS = ["the raw evidence hashes in the submitted bundle are "
                "identical to the archived rev-4 manifest; the only "
                "difference is the revision field. Submit fresh "
                "exact-commit acceptance evidence with the historical "
                "bundle preserved"]
CODE_FINDINGS = ["the handler races the sweeper; serialize the sweep "
                 "under the claim lock"]


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-255-"))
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


def reject(c, commit, findings):
    c.verdict("vd-1", "T", reviewer="r1", decision="reject",
              findings=findings, review_of=commit, actor=REV)


def strip_pointer(f):
    """Rewrite the journalled verdict: a journal recorded before evidence
    tagging carries no evidence_digest, so the reduced marker has no
    pointer. This is the exact state the fleet deployed into."""
    for p in glob.glob(str(f.events_dir / "*.json")):
        obj = json.loads(Path(p).read_text())
        if obj.get("type") == "verdict.record":
            obj.get("payload", {}).pop("evidence_digest", None)
            Path(p).write_text(json.dumps(obj))
            return True
    raise AssertionError("no verdict.record event to strip")


def resubmit(c, commit, evidence):
    epoch = c.claim("cl-2", "T", worker="w-a", actor=IMPL,
                    session="w-a").result["lease_epoch"]
    c.submit("sub-2", "T", worker="w-a", lease_epoch=epoch, commit=commit,
             evidence=evidence, actor=IMPL)


# -- journal e2e ------------------------------------------------------------------

def t_t17_shaped_legacy_marker_opens(tmp):
    f, c = rig(tmp)
    commit = submit_work(f, c, evidence=E1_TEXT)
    e1 = c.state().get("T").evidence
    reject(c, commit, T17_FINDINGS)
    assert strip_pointer(f)
    t = c.state().get("T")
    marker = [x for x in t.findings if isinstance(x, dict)
              and x.get("rejected_commit")][0]
    assert not marker.get("rejected_evidence")      # pointerless in effect
    assert t.evidence == e1                         # the rejected bundle
    resubmit(c, commit, E2_TEXT)                    # must not raise
    t = c.state().get("T")
    assert t.status == "review_ready", t.status
    assert t.commit == commit and t.evidence not in (e1, "", None), \
        (t.commit, t.evidence, e1)


def t_legacy_code_rejection_stays_closed(tmp):
    f, c = rig(tmp)
    commit = submit_work(f, c, evidence=E1_TEXT)
    reject(c, commit, CODE_FINDINGS)
    assert strip_pointer(f)
    try:
        resubmit(c, commit, E2_TEXT)
        raise AssertionError("pointerless CODE rejection opened the door")
    except Rejection as e:
        assert "resubmits already-rejected" in str(e), e
    assert c.state().get("T").status != "review_ready"


def t_legacy_identical_bundle_stays_closed(tmp):
    f, c = rig(tmp)
    commit = submit_work(f, c, evidence=E1_TEXT)
    reject(c, commit, T17_FINDINGS)
    assert strip_pointer(f)
    try:
        resubmit(c, commit, E1_TEXT)    # same bundle: nothing was fixed
        raise AssertionError("identical evidence reopened a spent verdict")
    except Rejection as e:
        assert "resubmits already-rejected" in str(e), e


# -- classifier (unit) -------------------------------------------------------------

def _ticket(findings, evidence="e" * 64):
    # pointer-less: the marker dict has NO rejected_evidence key
    return model.Ticket(id="T", title="t", role="implementer", priority=0,
                        contract={"question": "q", "acceptance": "a"},
                        contract_digest="d",
                        findings=list(findings) + [{"rejected_commit": "abc"}],
                        evidence=evidence)


def t_pointerless_needs_recorded_bundle(tmp):
    t = _ticket(T17_FINDINGS, evidence=None)
    assert not model.evidence_rebased_resubmit(t, "abc", "b" * 64)
    t2 = _ticket(T17_FINDINGS, evidence="")
    assert not model.evidence_rebased_resubmit(t2, "abc", "b" * 64)


def t_pointerless_short_sha_citation_not_enough(tmp):
    # a bare 8-char commit-sha mention is not a digest citation and the
    # wording names no evidence-bundle defect
    t = _ticket([f"the fix in {'a' * 8} reintroduces the double reap"])
    assert not model.evidence_rebased_resubmit(t, "abc", "b" * 64)


def t_pointerless_digest_citation_opens(tmp):
    t = _ticket([f"the manifest rebinds bundle {'9f3a' + 'c' * 40} "
                 f"under a new revision field"])
    assert model.evidence_rebased_resubmit(t, "abc", "b" * 64)


def t_tagged_arm_unchanged(tmp):
    e1 = "40fd" + "a" * 60
    t = model.Ticket(id="T", title="t", role="implementer", priority=0,
                     contract={"question": "q", "acceptance": "a"},
                     contract_digest="d", evidence=e1,
                     findings=["the bundle is a relabel",
                               {"rejected_commit": "abc",
                                "rejected_evidence": e1}])
    assert model.evidence_rebased_resubmit(t, "abc", "b" * 64)
    assert not model.evidence_rebased_resubmit(t, "abc", e1)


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
