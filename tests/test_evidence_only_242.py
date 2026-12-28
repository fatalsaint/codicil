#!/usr/bin/env python3
"""#242: verification-only contracts had no satisfiable submission path.

The base tree already satisfied the acceptance and the work product was the
run-log evidence, but the #159 no-work guard burned attempts with
"agent produced no changes" - live fleet T51 failed 3 consecutive attempts
(substantive) before ops amended the contract twice purely to force a
nonzero diff. `--evidence-only` now lets a zero-tree-change submission land
at the current tip when the run log is non-empty; an empty run log still
fails with a reason that names the missing evidence; the same revision may
be re-verified with new evidence after a rejection.

Run: python3 tests/test_evidence_only_242.py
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

from codic_fleet import agent_worker, worktree  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic_fleet.merge import GitMergeBackend  # noqa: E402
from codic.paths import Codic  # noqa: E402

MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "w-a"}
REV = {"role": "reviewer", "id": "r1"}
APP = {"role": "approver", "id": "a1"}
BIN = str(REPO / "bin" / "codic")

FAILURES: list[str] = []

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
[harness]
idle_grace_secs = 0
correction_grace_secs = 0
[integration]
branch = "main"
gates = []
timeout_secs = 30
"""


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-242-"))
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


def rig(tmp, *, evidence_only=True):
    f = Codic(tmp / ".codic")
    f.ensure()
    f.capacity_path.write_text(CAP)
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    (f.repo / "README.md").write_text("base\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    c = Controller(f)
    c.add_ticket("add-242", "242", title="verify PLAN.md tracked",
                 role="implementer", question="is the verifier green?",
                 acceptance="python3 verify.sh exits 0", files=["product.py"],
                 deps=[], priority=0, actor=MAINT,
                 evidence_only=evidence_only)
    return f, c


def claim(f, c):
    cl = c.claim("c-242", "242", worker="w-a", actor=IMPL, session="w-a")
    return cl.result["lease_epoch"]


def clone_for(f, epoch):
    wt = worktree.ensure(f.repo, "242", epoch, "main")
    return wt


def events(f):
    out = []
    for p in glob.glob(str(f.state / "events" / "*.json")):
        e = json.load(open(p))
        out.append((int(e["seq"]), e["type"], e.get("payload") or {}))
    return sorted(out)


def finalize(f, epoch, *, allow_zero_diff):
    wt = clone_for(f, epoch)
    base = git(f.repo, "rev-parse", "main").stdout.strip()
    return agent_worker.finalize_implement(
        f.root, f.repo, BIN, "242", epoch, "w-a", "m", str(wt),
        base=base, allow_zero_diff=allow_zero_diff)


# -- (a) zero changes + empty run log still fails, naming the evidence ------

def t_zero_diff_without_evidence_fails(tmp):
    f, c = rig(tmp)
    epoch = claim(f, c)
    clone_for(f, epoch)  # untouched tree, no run log
    finalize(f, epoch, allow_zero_diff=True)
    fails = [p for _, ty, p in events(f) if ty == "attempt.fail"]
    assert len(fails) == 1, fails
    assert "empty run log" in fails[0]["reason"], fails[0]
    # attempt.fail requeues: the ticket returns to proposed, unfired verdict
    assert c.state().get("242").status == "proposed", \
        c.state().get("242").status


# -- (b) zero changes + run log submits at the current tip ------------------

def t_zero_diff_with_evidence_submits(tmp):
    f, c = rig(tmp)
    epoch = claim(f, c)
    wt = clone_for(f, epoch)
    tip = git(f.repo, "rev-parse", "main").stdout.strip()
    (wt / ".codic-evidence.md").write_text(
        "python3 verify.sh -> exit 0\nPLAN.md tracked: git ls-files says yes\n")
    rc, err = finalize(f, epoch, allow_zero_diff=True)
    assert rc == 0, (rc, err)
    t = c.state().get("242")
    assert t.status == "review_ready", t.status
    assert t.commit == tip, "the submission is the current tip"
    ev = (f.evidence_dir / t.evidence).read_text()
    assert "verify.sh" in ev, ev[:200]
    assert not [p for _, ty, p in events(f) if ty == "attempt.fail"]


# -- (c) control: ordinary contracts keep the no-work guard ------------------

def t_ordinary_contract_still_burns(tmp):
    f, c = rig(tmp, evidence_only=False)
    epoch = claim(f, c)
    wt = clone_for(f, epoch)
    (wt / ".codic-evidence.md").write_text("checked, nothing to change\n")
    finalize(f, epoch, allow_zero_diff=False)
    fails = [p for _, ty, p in events(f) if ty == "attempt.fail"]
    assert len(fails) == 1 and "agent produced no changes" in fails[0]["reason"], \
        fails
    assert c.state().get("242").status == "proposed"


# -- (d) rejection then re-verification of the same revision ----------------

def t_reverify_same_revision_with_new_evidence(tmp):
    f, c = rig(tmp)
    epoch = claim(f, c)
    wt = clone_for(f, epoch)
    (wt / ".codic-evidence.md").write_text("run 1: exit 0\n")
    finalize(f, epoch, allow_zero_diff=True)
    t = c.state().get("242")
    tip = t.commit
    c.verdict("v-1", "242", reviewer="r1", decision="reject",
              findings=["run log does not name the verifier path"],
              review_of=tip, actor=REV)
    # repair round: the ticket requeued; claim again, same worker. Submitting
    # the same tip with better evidence is the ONLY submission shape this
    # contract has; pre-fix the controller refused it as a resubmission.
    cl2 = c.claim("c-242b", "242", worker="w-a", actor=IMPL, session="w-a2")
    ep2 = cl2.result["lease_epoch"]
    c.submit("s-2", "242", worker="w-a", lease_epoch=ep2,
             commit=tip, evidence="run 2: verifier path + exit 0 logged",
             actor=IMPL)
    assert c.state().get("242").status == "review_ready"


# -- (e) the ancestor candidate integrates: gates, verified, done ------------

def t_zero_diff_integrates_end_to_end(tmp):
    f, c = rig(tmp)
    epoch = claim(f, c)
    wt = clone_for(f, epoch)
    (wt / ".codic-evidence.md").write_text("verified green\n")
    finalize(f, epoch, allow_zero_diff=True)
    t = c.state().get("242")
    tip = t.commit
    c.verdict("v-e", "242", reviewer="r1", decision="accept", findings=[],
              review_of=tip, actor=REV)
    c.approve("a-e", "242", approver="a1", decision="accept", findings=[],
              review_of=tip, actor=APP)
    c.merge_start("ms-e", "242", actor=MAINT)
    res = GitMergeBackend(f.repo).integrate_verified(
        "242", tip, "main", gates=[], timeout=30)
    assert res.ok, (res.reason, res.evidence)
    assert res.merge_commit, res
    c.merge_verified("mv-e", "242", commit=tip, merge_commit=res.merge_commit,
                     base=res.base, evidence=res.evidence, actor=MAINT)
    c.merge_complete("mc-e", "242", merge_commit=res.merge_commit, actor=MAINT)
    assert c.state().get("242").status == "done"


# -- (f) CLI surface: add flag, amend tri-state, digest stability ------------

def t_cli_flags(tmp):
    f, c = rig(tmp)
    r = subprocess.run([sys.executable, BIN, "--codic", str(f.root),
                        "ticket", "add", "243", "--title", "t", "--role",
                        "implementer", "--question", "Q?", "--accept", "true",
                        "--file", "x.py", "--evidence-only",
                        "--op-id", "add-243"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[:200]
    assert c.state().get("243").contract.get("evidence_only") is True
    # amend tri-state: setting on 243 keeps other fields, off drops the key
    r = subprocess.run([sys.executable, BIN, "--codic", str(f.root),
                        "ticket", "amend", "243", "--no-evidence-only",
                        "--op-id", "am-243"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[:200]
    assert "evidence_only" not in c.state().get("243").contract
    # an ordinary add never carries the key: digests stay stable
    r = subprocess.run([sys.executable, BIN, "--codic", str(f.root),
                        "ticket", "add", "244", "--title", "t", "--role",
                        "implementer", "--question", "Q?", "--accept", "true",
                        "--file", "y.py", "--op-id", "add-244"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[:200]
    assert "evidence_only" not in c.state().get("244").contract, \
        "unflagged contracts must not grow the key"


# -- (g) retracting the flag fences the accepted zero-diff verdict ----------

def t_flag_flip_fences_accepted_verdict(tmp):
    f, c = rig(tmp)
    epoch = claim(f, c)
    wt = clone_for(f, epoch)
    (wt / ".codic-evidence.md").write_text("verified green\n")
    finalize(f, epoch, allow_zero_diff=True)
    t = c.state().get("242")
    c.verdict("v-g", "242", reviewer="r1", decision="accept", findings=[],
              review_of=t.commit, actor=REV)
    assert c.state().get("242").status == "approval_ready"
    # MAJOR 1 regression: silent flag retraction must invalidate the verdict
    c.amend_ticket("am-g", "242", actor=MAINT, evidence_only=False)
    t = c.state().get("242")
    assert t.status == "proposed", (
        "retracted evidence-only flag left the zero-diff verdict alive: "
        + t.status)
    assert t.review == {}, "verdict must not survive the obligation flip"


# -- (h) concurrent merge: ancestry keeps the empty-evidence guarantee ------

def t_moved_tip_still_fails_without_evidence(tmp):
    f, c = rig(tmp)
    epoch = claim(f, c)
    wt = clone_for(f, epoch)          # clone HEAD == claim-time base
    # another ticket publishes while the attempt is live
    (f.repo / "other.md").write_text("landed meanwhile\n")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit",
        "-qm", "concurrent merge")
    # agent ends having changed nothing and left NO run log
    finalize(f, epoch, allow_zero_diff=True)
    fails = [p for _, ty, p in events(f) if ty == "attempt.fail"]
    assert len(fails) == 1 and "empty run log" in fails[0]["reason"], fails
    assert c.state().get("242").status == "proposed"
    assert not [1 for _, ty, _ in events(f) if ty == "ticket.submit"], \
        "MAJOR 2: ancestor HEAD with empty evidence must not submit"


# -- (i) after a reject, dispatch re-runs: divergence gate exempts ----------

def t_divergence_gate_exempts_evidence_only(tmp):
    from codic_fleet.backend import MockBackend
    from codic_fleet.runner import Runner
    f, c = rig(tmp)
    epoch = claim(f, c)
    wt = clone_for(f, epoch)
    (wt / ".codic-evidence.md").write_text("run 1\n")
    finalize(f, epoch, allow_zero_diff=True)
    t = c.state().get("242")
    tip = t.commit
    c.verdict("v-i", "242", reviewer="r1", decision="reject",
              findings=["log the command output"], review_of=tip, actor=REV)
    t = c.state().get("242")
    assert any(isinstance(x, dict) and x.get("rejected_commit") == tip
               for x in (t.findings or [])), t.findings
    r = Runner(c, MockBackend(f.sessions_dir), cwd=str(f.root),
               max_workers=2, bin_path=BIN)
    assert r._producer_divergence(t) is None, \
        "MAJOR 3: rejected tip must not wedge re-verification dispatch"
    # control: the same pointer on an ordinary contract still blocks
    tmp2 = tmp / "second"
    tmp2.mkdir()
    f2, c2 = rig(tmp2, evidence_only=False)
    t2 = c2.state().get("242")
    tip2 = git(f2.repo, "rev-parse", "main").stdout.strip()
    t2.findings = [{"rejected_commit": tip2}]
    r2 = Runner(c2, MockBackend(f2.sessions_dir), cwd=str(f2.root),
                max_workers=2, bin_path=BIN)
    assert r2._producer_divergence(t2) is not None, \
        "the #175 gate must stay armed for ordinary contracts"


# -- (j) stale completion is refused against the durable verification -------

def t_stale_merge_completion_refused(tmp):
    f, c = rig(tmp)
    epoch = claim(f, c)
    wt = clone_for(f, epoch)
    (wt / ".codic-evidence.md").write_text("verified green\n")
    finalize(f, epoch, allow_zero_diff=True)
    t = c.state().get("242")
    tip = t.commit
    c.verdict("v-j", "242", reviewer="r1", decision="accept", findings=[],
              review_of=tip, actor=REV)
    c.approve("a-j", "242", approver="a1", decision="accept", findings=[],
              review_of=tip, actor=APP)
    c.merge_start("ms-j", "242", actor=MAINT)
    res = GitMergeBackend(f.repo).integrate_verified(
        "242", tip, "main", gates=[], timeout=30)
    assert res.ok, res.reason
    c.merge_verified("mv-j", "242", commit=tip, merge_commit=res.merge_commit,
                     base=res.base, evidence=res.evidence, actor=MAINT)
    try:
        c.merge_complete("mc-j", "242", merge_commit="deadbeef" + "0" * 32,
                         actor=MAINT)
        raise AssertionError("completion naming a different merge landed")
    except Rejection as e:
        assert "stale completion" in str(e), e
    c.merge_complete("mc-j2", "242", merge_commit=res.merge_commit,
                     actor=MAINT)
    assert c.state().get("242").status == "done"


def main():
    tests = [
        ("zero changes + empty run log fails naming the missing evidence",
         t_zero_diff_without_evidence_fails),
        ("zero changes + run log submits review_ready at tip",
         t_zero_diff_with_evidence_submits),
        ("ordinary contract keeps the no-work guard",
         t_ordinary_contract_still_burns),
        ("rejected revision may be re-verified with new evidence",
         t_reverify_same_revision_with_new_evidence),
        ("ancestor candidate integrates through gates to done",
         t_zero_diff_integrates_end_to_end),
        ("CLI --evidence-only add/amend, absent key keeps digests",
         t_cli_flags),
        ("retracted flag fences the accepted zero-diff verdict",
         t_flag_flip_fences_accepted_verdict),
        ("tip moved mid-attempt: empty evidence still cannot submit",
         t_moved_tip_still_fails_without_evidence),
        ("rejected tip does not wedge re-verification dispatch",
         t_divergence_gate_exempts_evidence_only),
        ("stale merge completion refused against durable verification",
         t_stale_merge_completion_refused),
    ]
    print("[evidence-only-242]")
    for name, fn in tests:
        check(name, fn)
    if FAILURES:
        print(f"\n{len(FAILURES)} FAILED")
        for fmsg in FAILURES:
            print(f"  - {fmsg}")
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
