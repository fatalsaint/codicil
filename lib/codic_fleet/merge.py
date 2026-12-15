"""codic.merge — serialized integration into the protected branch (SPEC 6).

Merge is an external action: it cannot be atomic with a journal commit. The
runner persists merge intent first, performs the integration, then verifies it
against the ACTUAL external state before the controller marks a ticket done.
An interrupted merge is reconciled by asking the backend whether the commit is
now on the target branch — never by assuming.

MockMergeBackend models the target branch as a file of merged commits, so
"verified before done" and "reconcile against actual state" are testable
without git. GitMergeBackend performs real `git merge` for production.
"""
from __future__ import annotations

import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from codic.fs import single_writer


@dataclass
class MergeResult:
    ok: bool
    merge_commit: str | None
    reason: str = ""
    base: str = ""
    head_changed: bool = False
    evidence: str = ""
    gates: list = field(default_factory=list)
    conflict_paths: list = field(default_factory=list)


class MergeBackend:
    def contains(self, commit: str, target: str) -> bool:
        raise NotImplementedError

    def integrate(self, ticket: str, commit: str, target: str) -> MergeResult:
        raise NotImplementedError


class MockMergeBackend(MergeBackend):
    """Target branch = a file listing merged commits. integrate is idempotent;
    a commit listed in the fail file conflicts (models an integration failure).
    """
    def __init__(self, refs_dir: Path, fail_file: Path | None = None):
        self.dir = Path(refs_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.fail_file = Path(fail_file) if fail_file else None

    def _ref(self, target: str) -> Path:
        return self.dir / target

    def _fails(self, commit: str) -> bool:
        if not self.fail_file or not self.fail_file.exists():
            return False
        return commit in self.fail_file.read_text().split()

    def contains(self, commit: str, target: str) -> bool:
        ref = self._ref(target)
        return ref.exists() and commit in ref.read_text().split()

    def integrate(self, ticket: str, commit: str, target: str) -> MergeResult:
        if self._fails(commit):
            return MergeResult(False, None, f"integration conflict for {commit}")
        ref = self._ref(target)
        merged = ref.read_text().split() if ref.exists() else []
        if commit not in merged:
            merged.append(commit)
            ref.write_text("".join(f"{c}\n" for c in merged))
        return MergeResult(True, f"merge-{commit}", "")


class GitMergeBackend(MergeBackend):
    """Real git integration. Integration is controller-owned and serialized per
    target branch. A tentative merge is constructed in an isolated clone from
    the actual target HEAD, configurable gates run against that merged tree,
    and the target is published with a compare-and-swap update only if every
    gate passed and HEAD is still the base that was verified."""
    def __init__(self, repo_dir: Path):
        self.repo = Path(repo_dir)

    def head(self, target: str) -> str:
        cp = self._git("rev-parse", f"refs/heads/{target}")
        return cp.stdout.strip() if cp.returncode == 0 else ""

    def _clone_at(self, tag: str, base: str) -> Path:
        root = self.repo / ".codic" / "state" / "merges"
        path = root / re.sub(r"[^A-Za-z0-9_.-]", "-", tag)[:120]
        shutil.rmtree(path, ignore_errors=True)
        path.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(["git", "clone", "--quiet", "--shared",
                            str(self.repo), str(path)],
                           capture_output=True, text=True, timeout=180)
        if r.returncode != 0:
            raise RuntimeError(f"clone failed: {r.stderr.strip()}")
        c = self._git_at(path, "checkout", "--quiet", "--detach", base)
        if c.returncode != 0:
            raise RuntimeError(f"checkout {base} failed: {c.stderr.strip()}")
        return path

    def _git_at(self, cwd: Path, *args, timeout: int = 120):
        return subprocess.run(["git", "-C", str(cwd), *args],
                              capture_output=True, text=True, timeout=timeout)

    def _run_gates(self, clone: Path, gates: list[str], timeout: int,
                   evidence: list[str]):
        """Run gates in a checkout and append their full output to evidence.
        Returns (ok, gate_results, reason)."""
        gate_results = []
        for gate in gates:
            evidence.append(f"$ {gate}")
            try:
                cp = subprocess.run(["bash", "-lc", gate], cwd=clone,
                                    capture_output=True, text=True,
                                    timeout=timeout)
                rc, out, err = cp.returncode, cp.stdout, cp.stderr
            except subprocess.TimeoutExpired:
                rc, out, err = 124, "", f"timed out after {timeout}s"
            gate_results.append({"gate": gate, "rc": rc,
                                 "stdout": out[-20000:],
                                 "stderr": err[-8000:]})
            evidence += [f"exit: {rc}"]
            if out:
                evidence += ["stdout:", out[-20000:]]
            if err:
                evidence += ["stderr:", err[-8000:]]
            if rc != 0:
                # The bare "gate failed (exit N)" line made the repair
                # context useless: the worker had to rediscover which
                # lint denied where (#156). Carry a bounded excerpt; the
                # full output is already in the evidence file.
                lines = (err or out or "").splitlines()[:40]
                exc = "\n".join(lines)[:4000]
                return False, gate_results, (
                    f"integration gate failed: {gate} (exit {rc})"
                    + (f":\n{exc}" if exc else ""))
        return True, gate_results, ""

    def integrate_verified(self, ticket: str, commit: str, target: str, *,
                           gates=None, timeout: int = 300) -> MergeResult:
        """Tentative merge, isolated gate execution, CAS publish.

        The target branch is never touched until every gate passes. A HEAD
        change during verification returns `head_changed` with no publish, so
        the caller re-evaluates against the new HEAD.
        """
        gates = [str(g) for g in (gates or [])]
        timeout = int(timeout or 300)
        safe_target = re.sub(r"[^A-Za-z0-9_.-]", "-", target)
        lock = self.repo / ".codic" / "state" / "locks" / f"merge-{safe_target}.lock"
        with single_writer(lock):
            base = self.head(target)
            if not base:
                return MergeResult(False, None, f"target branch {target!r} has no HEAD")
            # Issue #145: publishing by update-ref must never leave a
            # checked-out worktree behind. Every registered worktree that
            # holds the target branch is examined under this lock: an
            # uncommitted tracked change REFUSES the publish (operational,
            # retried, never silent), a clean checkout is advanced with the
            # ref after the CAS succeeds. Untracked files are irrelevant to
            # a hard reset and do not count as dirty.
            checks = [self.repo]
            lt = self._git("worktree", "list", "--porcelain")
            for ln in lt.stdout.splitlines():
                if ln.startswith("worktree "):
                    p = Path(ln[len("worktree "):]).resolve()
                    if p not in checks:
                        checks.append(p)
            dirty: list[str] = []
            sync_worktrees: list[Path] = []
            for wt in checks:
                cur = self._git_at(wt, "symbolic-ref", "--quiet", "--short", "HEAD")
                if cur.returncode != 0 or cur.stdout.strip() != target:
                    continue
                st = self._git_at(wt, "status", "--porcelain",
                                  "--untracked-files=no")
                if st.returncode != 0:
                    dirty.append(str(wt))
                elif st.stdout.strip():
                    dirty.append(str(wt))
                else:
                    sync_worktrees.append(wt)
            tag = f"{ticket}-{base[:12]}-{commit[:12]}"
            clone = None
            evidence = [f"# Integration evidence for {ticket}",
                        f"target: {target}", f"base: {base}",
                        f"candidate: {commit}", ""]
            try:
                clone = self._clone_at(tag, base)
                # A candidate may already be an ancestor after a prior publish
                # or an external integration. That proves only ancestry: run
                # the gates against the current target before treating the
                # integration as verified. A reverted candidate still reaches
                # this path, so a failing gate now fails the ticket.
                if self.contains(commit, target):
                    ok, gate_results, reason = self._run_gates(
                        clone, gates, timeout, evidence)
                    if not ok:
                        evidence.append(reason)
                        return MergeResult(False, None, reason, base=base,
                                           evidence="\n".join(evidence),
                                           gates=gate_results)
                    if self.head(target) != base:
                        reason = "target HEAD changed during gate verification"
                        evidence.append(reason)
                        return MergeResult(False, None, reason, base=base,
                                           head_changed=True,
                                           evidence="\n".join(evidence),
                                           gates=gate_results)
                    evidence.append("candidate already integrated; gates verified "
                                    "against current target")
                    return MergeResult(True, base, "", base=base,
                                       evidence="\n".join(evidence),
                                       gates=gate_results)
                mg = self._git_at(clone, "merge", "--no-ff", "--no-commit", commit)
                if mg.returncode != 0:
                    # Name the conflicts BEFORE aborting: recovery dispatches
                    # a resolver against exactly these paths (issue #142).
                    u = self._git_at(clone, "diff", "--name-only",
                                     "--diff-filter=U")
                    conflicts = [p for p in u.stdout.splitlines() if p.strip()]
                    self._git_at(clone, "merge", "--abort")
                    reason = "merge conflict: " + (mg.stderr or mg.stdout).strip()
                    evidence.append(reason)
                    return MergeResult(False, None, reason, base=base,
                                       evidence="\n".join(evidence),
                                       conflict_paths=conflicts)
                ok, gate_results, reason = self._run_gates(
                    clone, gates, timeout, evidence)
                if not ok:
                    self._git_at(clone, "merge", "--abort")
                    evidence.append(reason)
                    return MergeResult(False, None, reason, base=base,
                                       evidence="\n".join(evidence),
                                       gates=gate_results)
                # HEAD may have moved while gates ran; the tentative tree is
                # then stale even though it passed.
                if self.head(target) != base:
                    reason = "target HEAD changed during gate verification"
                    evidence.append(reason)
                    return MergeResult(False, None, reason, base=base,
                                       head_changed=True,
                                       evidence="\n".join(evidence),
                                       gates=gate_results)
                cm = self._git_at(
                    clone, "-c", "user.name=Codicil",
                    "-c", "user.email=codic@invalid", "commit", "-q", "-m",
                    f"Integrate ticket {ticket} ({commit[:12]})")
                if cm.returncode != 0:
                    reason = f"tentative merge commit failed: {cm.stderr.strip()}"
                    evidence.append(reason)
                    return MergeResult(False, None, reason, base=base,
                                       evidence="\n".join(evidence),
                                       gates=gate_results)
                merge_sha = self._git_at(clone, "rev-parse", "HEAD").stdout.strip()
                if dirty:
                    # The tentative work was worth computing, but publishing
                    # now would silently strand a checkout (#145). Operational
                    # refusal: retried, blocker after a streak, never a charge.
                    reason = ("checked_out_and_dirty: target "
                              f"{target!r} has uncommitted tracked changes in "
                              + ", ".join(dirty))
                    evidence.append(reason)
                    return MergeResult(False, None, reason, base=base,
                                       evidence="\n".join(evidence))
                # A final CAS publish. If HEAD moved between the check and this
                # update, update-ref refuses and the caller retries.
                safe_tag = re.sub(r"[^A-Za-z0-9_.-]", "-", tag)[:100]
                branch = f"codic-merge-{safe_tag}"
                self._git_at(clone, "branch", "-f", branch, merge_sha)
                ref = f"refs/codic/merge/{safe_tag}"
                f = self._git("fetch", "--quiet", str(clone),
                              f"+refs/heads/{branch}:{ref}")
                if f.returncode != 0:
                    reason = f"fetch tentative merge failed: {f.stderr.strip()}"
                    evidence.append(reason)
                    return MergeResult(False, None, reason, base=base,
                                       evidence="\n".join(evidence),
                                       gates=gate_results)
                up = self._git("update-ref", f"refs/heads/{target}", merge_sha, base)
                self._git("update-ref", "-d", ref)
                if up.returncode != 0:
                    reason = "target HEAD changed before publish"
                    evidence.append(reason)
                    return MergeResult(False, None, reason, base=base,
                                       head_changed=True,
                                       evidence="\n".join(evidence),
                                       gates=gate_results)
                if self.head(target) != merge_sha:
                    reason = "published merge is not the target HEAD"
                    evidence.append(reason)
                    return MergeResult(False, None, reason, base=base,
                                       head_changed=True,
                                       evidence="\n".join(evidence),
                                       gates=gate_results)
                # Every checkout of the target was clean against the verified
                # base (checked under this same lock), so advance index and
                # worktree to the published merge. Never done for a dirty
                # checkout: that publish was refused above.
                for wt in sync_worktrees:
                    rs = self._git_at(wt, "reset", "--hard", "--quiet",
                                      merge_sha)
                    if rs.returncode != 0:
                        # Published: the operator must not be the detector.
                        evidence.append(
                            f"WARNING checkout {wt} was not advanced "
                            f"({(rs.stderr or rs.stdout).strip()[:200]}); "
                            f"run: git -C {wt} reset --hard {merge_sha}")
                evidence.append(f"published merge: {merge_sha}")
                return MergeResult(True, merge_sha, "", base=base,
                                   evidence="\n".join(evidence),
                                   gates=gate_results)
            except (OSError, RuntimeError, subprocess.SubprocessError) as e:
                return MergeResult(False, None, f"integration setup failed: {e}",
                                   base=base, evidence="\n".join(evidence + [str(e)]))
            finally:
                if clone is not None:
                    shutil.rmtree(clone, ignore_errors=True)

    def _git(self, *args, timeout: int = 120) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(self.repo), *args],
                              capture_output=True, text=True, timeout=timeout)

    def contains(self, commit: str, target: str) -> bool:
        cp = self._git("merge-base", "--is-ancestor", commit, target)
        return cp.returncode == 0
