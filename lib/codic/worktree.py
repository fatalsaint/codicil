"""codic.worktree — isolated per-ticket checkout and changed-path write scope (P0).

Each in-flight implementation runs in its own Git clone of the repository so
parallel agents never share a working tree and never touch the integration
branch. A linked `git worktree` is not used: coding agents resolve a linked
worktree back to the main project root and edit the wrong tree, which was
observed. A plain clone has its own `.git` and is treated as an independent
project.

The clone lives under `.codic/state/worktrees/` (gitignored with the rest of
`.codic`), entirely inside Codicil's own root. The worker commits there and
fetches the commit into the main
repository before submitting, so the controller can verify changed paths and
the merge backend can integrate it. The ticket's declared ``files`` are
enforced mechanically against the commit's changed paths: a change outside
scope fails closed.
"""
from __future__ import annotations

import fnmatch
import shutil
import subprocess
from pathlib import Path


def _git(repo: Path, *args: str, timeout: int = 120) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, timeout=timeout)


def branch_for(ticket: str, epoch: int) -> str:
    return f"codic/{ticket}-e{epoch}"


def path_for(repo: Path, ticket: str, epoch: int) -> Path:
    """Inside Codicil's own root: ``<repo>/.codic/state/worktrees`` (gitignored).
    The clone has its own ``.git`` and is treated as an independent project."""
    repo = Path(repo)
    return repo / ".codic" / "state" / "worktrees" / f"{ticket}-e{epoch}"


def ensure(repo: Path, ticket: str, epoch: int, base: str) -> Path:
    """Create (or reuse) the isolated clone for this ticket attempt, checked out
    on a ``codic/<ticket>-e<epoch>`` branch from ``base``."""
    repo = Path(repo)
    path = path_for(repo, ticket, epoch)
    if (path / ".git").exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(["git", "clone", "--quiet", "--shared", str(repo), str(path)],
                       capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        raise RuntimeError(f"clone failed: {r.stderr.strip()}")
    branch = branch_for(ticket, epoch)
    b = _git(path, "checkout", "-B", branch, base)
    if b.returncode != 0:
        b = _git(path, "checkout", "-B", branch, f"origin/{base}")
        if b.returncode != 0:
            raise RuntimeError(f"checkout {base} failed: {b.stderr.strip()}")
    return path


def head(wt: Path) -> str | None:
    r = _git(wt, "rev-parse", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else None


def commit_all(wt: Path, message: str) -> str | None:
    """Stage every change and commit. Returns the new commit sha, or None when
    there are no changes."""
    _git(wt, "add", "-A")
    if _git(wt, "diff", "--cached", "--quiet").returncode == 0:
        return None
    c = _git(wt, "commit", "-q", "-m", message)
    if c.returncode != 0:
        return None
    return head(wt)


def fetch_into(repo: Path, wt: Path, sha: str) -> bool:
    """Fetch the clone's actual HEAD into the main repo, then verify the
    submitted commit exists there. A branch name reconstructed from ticket
    and epoch can differ from what the clone actually has checked out; HEAD
    is the content the agent produced. The presence check is the contract:
    the controller must resolve the commit before `ticket.submit` — a sha
    the main repo has never seen turns the next repair's worktree into a
    claim/fail loop (issue #140)."""
    r = _git(repo, "fetch", "--quiet", str(wt), "HEAD")
    if r.returncode != 0:
        return False
    return _git(repo, "cat-file", "-e", f"{sha}^{{commit}}").returncode == 0


def changed_paths(repo: Path, commit: str, base: str = "") -> list[str]:
    """Paths changed by `commit` relative to its first parent, or — when `base`
    is given — relative to the merge-base with `base`. The base form is the
    cumulative ticket delta: a repair commit's diff against its own parent
    hides paths the rejected implementation introduced."""
    if base:
        r = _git(repo, "diff", "--name-only", f"{base}...{commit}")
    else:
        r = _git(repo, "diff", "--name-only", f"{commit}^", commit)
    return [p for p in r.stdout.splitlines() if p.strip()]


def verify_scope(repo: Path, commit: str, allowed: list[str],
                 base: str = "") -> list[str]:
    """Return changed paths outside the declared write scope. An empty scope
    permits nothing (fail closed). Supports exact paths and shell-style globs."""
    return [p for p in changed_paths(repo, commit, base)
            if not any(fnmatch.fnmatch(p, a) or p == a for a in allowed)]


def remove(repo: Path, ticket: str, epoch: int) -> None:
    shutil.rmtree(path_for(Path(repo), ticket, epoch), ignore_errors=True)


def review_path(repo: Path, tag: str) -> Path:
    """Directory of a reviewer/approver clone inside Codicil's own root."""
    repo = Path(repo)
    return repo / ".codic" / "state" / "reviews" / tag


def checkout_at(repo: Path, tag: str, commit: str) -> Path:
    """A fresh clone checked out at a specific commit for reviewer/approver
    agents, so each gets its own opencode project/session and role model (a
    shared clone made opencode reuse a previous agent's model)."""
    repo = Path(repo)
    path = review_path(repo, tag)
    if (path / ".git").exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(["git", "clone", "--quiet", "--shared", str(repo), str(path)],
                       capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        raise RuntimeError(f"clone failed: {r.stderr.strip()}")
    c = _git(path, "checkout", "-q", commit)
    if c.returncode != 0:
        raise RuntimeError(f"checkout {commit} failed: {c.stderr.strip()}")
    return path


def cleanup(path: Path) -> None:
    shutil.rmtree(Path(path), ignore_errors=True)
