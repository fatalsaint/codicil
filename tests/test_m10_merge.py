#!/usr/bin/env python3
"""M10 merge integrity: tentative merges, integration gates, CAS publish.

Run: python3 tests/test_m10_merge.py

Uses a real disposable Git repository and the real controller merge lifecycle.
No LLM or network.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "lib"))

from codic_fleet.backend import MockBackend  # noqa: E402
from codic.controller import Controller, Rejection  # noqa: E402
from codic_fleet.merge import GitMergeBackend  # noqa: E402
from codic.paths import Codic  # noqa: E402
from codic_fleet.runner import Runner  # noqa: E402

FAILURES: list[str] = []
MAINT = {"role": "maintainer", "id": "test"}
IMPL = {"role": "implementer", "id": "w1"}
REV = {"role": "reviewer", "id": "r1"}
APP = {"role": "approver", "id": "a1"}
BIN = str(REPO / "bin" / "codic")


def check(name, fn):
    tmp = Path(tempfile.mkdtemp(prefix="codic-m10-"))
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


def git(repo: Path, *args):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True)


def repo_with_capacity(tmp: Path, gates: list[str]) -> tuple[Codic, Path]:
    f = Codic(tmp / ".codic")
    f.ensure()
    f.repo.mkdir(parents=True, exist_ok=True)
    (f.repo / "base.txt").write_text("base\n")
    (f.repo / ".gitignore").write_text(".codic/\n")
    git(f.repo, "init", "-q")
    git(f.repo, "branch", "-M", "main")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "add", "-A")
    git(f.repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "base")
    f.capacity_path.write_text(
        "[integration]\nbranch = \"main\"\n"
        f"gates = {json.dumps(gates)}\ntimeout_secs = 30\n")
    return f, f.repo


def commit_file(repo: Path, name: str, path: str, content: str) -> str:
    base = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "-q", "-B", name, base)
    p = repo / path
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content)
    git(repo, "add", path)
    git(repo, "-c", "user.email=t@e", "-c", "user.name=t",
        "commit", "-qm", name)
    sha = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "-q", "main")
    return sha


def add_approved(c: Controller, tid: str, sha: str, files: list[str],
                 deps=(), gates: str = "") -> None:
    c.add_ticket(f"add-{tid}", tid, title=f"t{tid}", role="implementer",
                 question="Q?", acceptance=gates or "true", files=files,
                 deps=list(deps), priority=0, actor=MAINT)
    cl = c.claim(f"c-{tid}", tid, worker="w1", actor=IMPL, session=f"w-{tid}")
    ep = cl.result["lease_epoch"]
    c.submit(f"s-{tid}", tid, worker="w1", lease_epoch=ep, commit=sha,
             evidence=f"ev-{tid}", actor=IMPL)
    c.verdict(f"v-{tid}", tid, reviewer="r1", decision="accept", findings=[],
              review_of=sha, actor=REV)
    c.approve(f"a-{tid}", tid, approver="a1", decision="accept", findings=[],
              review_of=sha, actor=APP)


def runner(f: Codic, gates: list[str]) -> Runner:
    return Runner(Controller(f), MockBackend(f.sessions_dir),
                  cwd=str(f.root), max_workers=2,
                  merge_backend=GitMergeBackend(f.repo), bin_path=BIN)


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "refs/heads/main").stdout.strip()


def settle(r: Runner, timeout: float = 90.0) -> None:
    """Integration runs as a detached child; give it time to settle instead of
    trusting the synchronous fast-path window. Re-runs only the merge phase:
    a full extra tick would dispatch released dependents early."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r._merge()
        if not any(t.status == "merging"
                   for t in r.c.state().tickets.values()):
            return
        time.sleep(0.05)


def t_combined_gates_fail_and_leave_target(tmp):
    f, repo = repo_with_capacity(tmp, ["test ! -f b.txt"])
    a = commit_file(repo, "fa", "a.txt", "A\n")
    b = commit_file(repo, "fb", "b.txt", "B\n")
    c = Controller(f)
    add_approved(c, "A", a, ["a.txt"])
    r = runner(f, ["test ! -f b.txt"])
    r.tick()
    settle(r)
    assert c.state().get("A").status == "done", c.state().get("A").status
    mid = head(repo)
    add_approved(c, "B", b, ["b.txt"])
    r.tick()
    settle(r)
    tb = c.state().get("B")
    assert tb.status == "integration_conflict", tb.status
    assert head(repo) == mid, "failed gate must not move the target branch"
    assert not mb_contains(repo, b), "failed candidate must not be published"
    assert tb.integration.get("evidence"), "gate failure evidence must be recorded"
    assert tb.integration.get("classification") == "gate", tb.integration
    assert tb.commit == b, "the accepted implementation must survive recovery entry"
    assert any("integration_failure" in str(x) for x in tb.findings), tb.findings


def mb_contains(repo: Path, commit: str) -> bool:
    return git(repo, "merge-base", "--is-ancestor", commit, "main").returncode == 0


def t_head_change_is_retried(tmp):
    sentinel = tmp / "advanced"
    f, repo = repo_with_capacity(tmp, [])
    a = commit_file(repo, "fa", "a.txt", "A\n")
    gate = (f"if [ ! -f {sentinel} ]; then touch {sentinel}; "
            f"git -C {repo} -c user.email=t@e -c user.name=t "
            f"commit --allow-empty -qm external; fi")
    f.capacity_path.write_text(
        "[integration]\nbranch = \"main\"\n"
        f"gates = {json.dumps([gate])}\ntimeout_secs = 30\n")
    c = Controller(f)
    add_approved(c, "A", a, ["a.txt"])
    r = runner(f, [gate])
    r.tick()
    settle(r)
    assert c.state().get("A").status == "done", c.state().get("A").status
    subjects = git(repo, "log", "--format=%s", "main").stdout
    assert "external" in subjects and "Integrate ticket A" in subjects, subjects
    assert mb_contains(repo, a)


def t_interrupted_publish_reconciled(tmp):
    f, repo = repo_with_capacity(tmp, [])
    a = commit_file(repo, "fa", "a.txt", "A\n")
    c = Controller(f)
    add_approved(c, "A", a, ["a.txt"])
    c.merge_start("ms", "A", actor=MAINT)
    mb = GitMergeBackend(repo)
    res = mb.integrate_verified("A", a, "main", gates=[], timeout=30)
    assert res.ok and res.merge_commit, res
    published = head(repo)
    # controller died before merge_complete; a restart must reconcile, not merge twice
    r = runner(f, [])
    r.tick()
    settle(r)
    assert c.state().get("A").status == "done", c.state().get("A").status
    assert head(repo) == published
    merges = int(git(repo, "rev-list", "--count", "--merges",
                       f"{res.base}..main").stdout.strip())
    assert merges == 1, merges


def t_success_releases_dependents(tmp):
    f, repo = repo_with_capacity(tmp, ["test -f a.txt"])
    a = commit_file(repo, "fa", "a.txt", "A\n")
    c = Controller(f)
    add_approved(c, "A", a, ["a.txt"])
    c.add_ticket("add-B", "B", title="tB", role="implementer", question="Q?",
                 acceptance="true", files=["b.txt"], deps=["A"], priority=0,
                 actor=MAINT)
    try:
        c.claim("cb", "B", worker="w2", actor=IMPL)
        raise AssertionError("dependent must not be eligible before integration")
    except Rejection as e:
        assert "blocked" in str(e), str(e)
    r = runner(f, ["test -f a.txt"])
    r.tick()
    settle(r)
    assert c.state().get("A").status == "done"
    assert (repo / "a.txt").read_text() == "A\n", "clean worktree must follow main"
    # #277: integration dispatches before new implement claims in the same
    # tick, so the runner may already have claimed B when A completed.
    if c.state().get("B").status != "implementing":
        c.claim("cb2", "B", worker="w2", actor=IMPL)
    assert c.state().get("B").status == "implementing"


def t_conflict_is_durable_and_repairable(tmp):
    f, repo = repo_with_capacity(tmp, [])
    base = git(repo, "rev-parse", "HEAD").stdout.strip()
    a = commit_file(repo, "fa", "same.txt", "A\n")
    # second commit from the original base conflicts with A on the same path
    git(repo, "checkout", "-q", "-B", "fb", base)
    (repo / "same.txt").write_text("B\n")
    git(repo, "add", "same.txt")
    git(repo, "-c", "user.email=t@e", "-c", "user.name=t", "commit", "-qm", "fb")
    b = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "checkout", "-q", "main")
    c = Controller(f)
    add_approved(c, "A", a, ["same.txt"])
    r = runner(f, [])
    r.tick()
    settle(r)
    assert c.state().get("A").status == "done"
    mid = head(repo)
    add_approved(c, "B", b, ["same.txt"])
    r.tick()
    settle(r)
    tb = c.state().get("B")
    # Issue #142: a recoverable conflict is an integration-stage condition.
    # The accepted commit and lease stay intact; no implementation repair is
    # charged and the target branch never moves.
    assert tb.status == "integration_conflict", tb.status
    assert head(repo) == mid
    assert tb.commit == b, "the accepted implementation must be preserved"
    assert tb.repairs == 0, "a mechanical conflict is not a repair"
    assert tb.integration.get("classification") == "conflict", tb.integration
    assert tb.integration.get("impl_commit") == b, tb.integration
    ev = (f.evidence_dir / tb.integration["evidence"]).read_text()
    assert "merge conflict" in ev, ev


def t_failed_gate_records_durable_evidence(tmp):
    f, repo = repo_with_capacity(tmp, [])
    a = commit_file(repo, "fa", "a.txt", "A\n")
    f.capacity_path.write_text(
        "[integration]\nbranch = \"main\"\ngates = [\"false\"]\ntimeout_secs = 30\n")
    c = Controller(f)
    add_approved(c, "A", a, ["a.txt"])
    before = head(repo)
    r = runner(f, ["false"])
    r.tick()
    settle(r)
    t = c.state().get("A")
    assert t.status == "integration_conflict", t.status
    assert t.integration.get("evidence"), t.projection()
    assert t.integration.get("classification") == "gate", t.integration
    ev = (f.evidence_dir / t.integration["evidence"]).read_text()
    assert "integration gate failed" in ev, ev
    assert head(repo) == before, "failed gate moved the target branch"


# -- issue #145: a checked-out target must never be silently left behind -----

def t_dirty_operator_checkout_refuses_publish(tmp):
    f, repo = repo_with_capacity(tmp, [])
    a = commit_file(repo, "fa", "a.txt", "A\n")
    (repo / "base.txt").write_text("local edit\n")   # uncommitted tracked
    be = GitMergeBackend(f.repo)
    res = be.integrate_verified("A", a, "main", gates=[], timeout=30)
    assert not res.ok, res
    assert res.reason.startswith("checked_out_and_dirty"), res.reason
    assert str(repo) in res.reason
    assert not git(repo, "status", "--porcelain",
                   "--untracked-files=no").stdout.startswith("D"), \
        "publish must not touch a dirty checkout"


def t_clean_checkout_with_untracked_publishes_and_syncs(tmp):
    f, repo = repo_with_capacity(tmp, [])
    a = commit_file(repo, "fa", "a.txt", "A\n")
    (repo / "scratch.txt").write_text("mine\n")      # untracked is fine
    be = GitMergeBackend(f.repo)
    res = be.integrate_verified("A", a, "main", gates=[], timeout=30)
    assert res.ok, res.reason
    assert (repo / "a.txt").read_text() == "A\n", "worktree not advanced"
    assert (repo / "scratch.txt").exists(), "untracked file destroyed"
    tracked = git(repo, "status", "--porcelain", "--untracked-files=no").stdout
    assert not tracked.strip(), f"tracked drift after publish: {tracked}"


def t_linked_worktree_of_target(tmp):
    f, repo = repo_with_capacity(tmp, [])
    a = commit_file(repo, "fa", "a.txt", "A\n")
    wt = tmp / "linked"
    # 'main' can only be checked out in one worktree: hand it to the linked
    # one and detach the operator repo. The backend must find it anyway.
    git(repo, "checkout", "-q", "--detach")
    assert git(repo, "worktree", "add", "-q", str(wt), "main").returncode == 0
    (wt / "base.txt").write_text("wt edit\n")        # dirty in linked wt
    be = GitMergeBackend(f.repo)
    res = be.integrate_verified("A", a, "main", gates=[], timeout=30)
    assert not res.ok and res.reason.startswith("checked_out_and_dirty"), res
    assert str(wt.resolve()) in res.reason, res.reason
    git(wt, "checkout", "-q", "--", "base.txt")      # clean it
    res = be.integrate_verified("A", a, "main", gates=[], timeout=30)
    assert res.ok, res.reason
    assert (wt / "a.txt").read_text() == "A\n", "linked checkout not advanced"
    assert not git(wt, "status", "--porcelain",
                   "--untracked-files=no").stdout.strip()


if __name__ == "__main__":
    for name, fn in [
        ("combined approvals fail gates; target unchanged", t_combined_gates_fail_and_leave_target),
        ("head change invalidates and retries", t_head_change_is_retried),
        ("interrupted publish reconciles without duplicate merge", t_interrupted_publish_reconciled),
        ("successful integration releases dependents", t_success_releases_dependents),
        ("failed gate records durable evidence", t_failed_gate_records_durable_evidence),
        ("conflict is durable and repairable", t_conflict_is_durable_and_repairable),
        ("dirty operator checkout refuses publish (#145)", t_dirty_operator_checkout_refuses_publish),
        ("clean checkout with untracked publishes and syncs (#145)", t_clean_checkout_with_untracked_publishes_and_syncs),
        ("linked worktree of target (#145)", t_linked_worktree_of_target),
    ]:
        check(name, fn)
    if FAILURES:
        print(f"\nFAILED ({len(FAILURES)}):")
        for x in FAILURES:
            print(f"  - {x}")
        sys.exit(1)
    print("\nALL PASSED")
