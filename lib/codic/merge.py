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

import subprocess
from dataclasses import dataclass
from pathlib import Path


@dataclass
class MergeResult:
    ok: bool
    merge_commit: str | None
    reason: str = ""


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
    """Real git integration on a repository checkout. The runner is the only
    caller, so merges are serialized by the single-writer lock; no agent pushes
    to the protected branch directly."""
    def __init__(self, repo_dir: Path):
        self.repo = Path(repo_dir)

    def _git(self, *args, timeout: int = 120) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(self.repo), *args],
                              capture_output=True, text=True, timeout=timeout)

    def contains(self, commit: str, target: str) -> bool:
        cp = self._git("merge-base", "--is-ancestor", commit, target)
        return cp.returncode == 0

    def integrate(self, ticket: str, commit: str, target: str) -> MergeResult:
        co = self._git("checkout", target)
        if co.returncode != 0:
            return MergeResult(False, None, f"checkout {target} failed: {co.stderr.strip()}")
        mg = self._git("merge", "--no-ff", "-m", f"Merge ticket {ticket} ({commit})", commit)
        if mg.returncode != 0:
            self._git("merge", "--abort")
            return MergeResult(False, None, f"merge conflict: {mg.stderr.strip()}")
        head = self._git("rev-parse", "HEAD")
        return MergeResult(True, head.stdout.strip(), "")
