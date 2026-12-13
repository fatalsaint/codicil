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


def recover_path(repo: Path, tag: str) -> Path:
    """Directory of an integration-recovery merge worktree inside Codicil's
    own root (issue #142)."""
    import re as _re
    repo = Path(repo)
    return (repo / ".codic" / "state" / "recoveries"
            / _re.sub(r"[^A-Za-z0-9_.-]", "-", str(tag))[:120])


def delta_is_mechanical(repo, impl: str, resolution: str, *, target: str = "",
                        conflict_paths=()) -> bool:
    """#243: provably-unchanged implementation semantics. BOTH must hold:
    (a) the diff between the accepted implementation and the resolution,
    restricted to the paths the implementation itself touched, is empty
    under whitespace-insensitive comparison; (b) when the integration target
    and conflict paths are given, every content line the target carried in
    each conflicted file still exists in the resolution (whitespace-
    normalized multiset). Without (b) a "keep only my side" resolution could
    silently revert another ticket's merged work while reading mechanical.
    Anything else - target-side content dropped or integrated inside a
    conflicted region, deleted/binary files, any git failure - reads
    SUBSTANTIVE (conservative). Unknown objects raise; callers treat errors
    as substantive."""
    repo = Path(repo)
    if conflict_paths and not target:
        raise RuntimeError("conflict paths given without an integration "
                           "target: cannot prove target content preserved")
    touched = subprocess.run(
        ["git", "-C", str(repo), "diff-tree", "-z", "--no-commit-id",
         "--name-only", "-r", impl],
        capture_output=True, text=True, timeout=60)
    if touched.returncode != 0:   # unknown object or bad repo: substantive
        raise RuntimeError(f"diff-tree {impl}: {touched.stderr.strip()}")
    paths = [p for p in touched.stdout.split("\0") if p]
    if not paths:
        raise RuntimeError(f"implementation {impl} touches no paths")
    probe = _git(repo, "diff", "-w", "--ignore-blank-lines",
                 "--ignore-cr-at-eol", "--quiet", impl, resolution,
                 "--", *paths)
    if probe.returncode != 0:
        return False
    if target:
        from collections import Counter
        mb = _git(repo, "merge-base", impl, target)
        if mb.returncode != 0:
            raise RuntimeError(f"merge-base {impl} {target}: "
                               f"{mb.stderr.strip()}")
        merge_base = mb.stdout.strip()
        for path in conflict_paths:
            path = str(path)
            tgt = _git(repo, "show", f"{target}:{path}")
            res = _git(repo, "show", f"{resolution}:{path}")
            if tgt.returncode != 0 or res.returncode != 0:
                return False          # dropped or deleted: substantive
            try:
                t_lines = Counter(l.strip() for l in
                                  tgt.stdout.split("\n") if l.strip())
                r_lines = Counter(l.strip() for l in
                                  res.stdout.split("\n") if l.strip())
            except Exception:  # noqa: BLE001 - binary/undecodable
                return False
            if any(r_lines[line] < n for line, n in t_lines.items()):
                return False          # target content lost: substantive
            # (c) deletion-revert: lines the TARGET removed from the
            # merge base must stay removed. Keeping the impl side over a
            # target-side deletion (the classic `checkout --ours`) would
            # otherwise resurrect another ticket's accepted deletion.
            bas = _git(repo, "show", f"{merge_base}:{path}")
            if bas.returncode != 0:
                return False          # cannot prove the delta: substantive
            try:
                b_lines = Counter(l.strip() for l in
                                  bas.stdout.split("\n") if l.strip())
            except Exception:  # noqa: BLE001
                return False
            deleted = b_lines - t_lines
            if deleted & r_lines:
                return False          # resurrection: substantive
        # (d) sneaked edits: outside the implementation's own paths a
        # mechanical resolution must equal the target exactly (modulo
        # whitespace) - any other change (e.g. rewriting a file another
        # ticket merged) is authored work and reads substantive.
        rc_changed = _git(repo, "diff", "-z", "--name-only", impl, resolution)
        if rc_changed.returncode != 0:
            return False
        changed = [p for p in rc_changed.stdout.split("\0") if p]
        outside = [p for p in changed if p not in set(paths)]
        if outside:
            sneaked = _git(repo, "diff", "-w", "--ignore-blank-lines",
                           "--ignore-cr-at-eol", "--quiet", target,
                           resolution, "--", *outside)
            if sneaked.returncode != 0:
                return False
    return True


def ensure_recovery(repo: Path, tag: str, base: str, impl: str) -> bool:
    """Create a fresh clone checked out at the current integration target and
    attempt `git merge --no-ff --no-commit impl`. Conflicts are LEFT IN THE
    TREE: the resolver agent works the actual conflicted state. Returns True
    when the merge applied cleanly (no agent needed)."""
    repo = Path(repo)
    path = recover_path(repo, tag)
    shutil.rmtree(path, ignore_errors=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(["git", "clone", "--quiet", "--shared", str(repo),
                        str(path)], capture_output=True, text=True, timeout=180)
    if r.returncode != 0:
        raise RuntimeError(f"clone failed: {r.stderr.strip()}")
    b = _git(path, "checkout", "-q", "-B", f"codic-recover-{tag}", base)
    if b.returncode != 0:
        raise RuntimeError(f"checkout {base} failed: {b.stderr.strip()}")
    m = _git(path, "merge", "--no-ff", "--no-commit", impl)
    return m.returncode == 0


def validate_resolution(repo: Path, workdir, sha: str, impl: str, base: str,
                        conflict_paths: list) -> list[str]:
    """Mechanical rules an integration resolution must satisfy (issue #142).
    Returns problem strings; empty means publishable. `repo` must already
    contain `sha`; `workdir` (the recovery tree, when available) is checked
    for unresolved conflict entries."""
    repo = Path(repo)
    problems: list[str] = []
    if not sha:
        return ["resolution commit missing"]
    if _git(repo, "cat-file", "-e", f"{sha}^{{commit}}").returncode != 0:
        return ["resolution commit is not in the main repository"]
    if impl and _git(repo, "merge-base", "--is-ancestor", impl, sha).returncode != 0:
        problems.append("resolution does not contain the accepted "
                        f"implementation {impl[:12]}")
    if base and _git(repo, "merge-base", "--is-ancestor", base,
                     sha).returncode != 0:
        problems.append("resolution does not contain the integration "
                        f"target {base[:12]}")
    if workdir:
        w = Path(workdir)
        if (w / ".git").exists() and _git(w, "ls-files", "-u").stdout.strip():
            problems.append("unresolved conflict entries remain in the "
                            "resolution worktree")
    paths = [str(p) for p in (conflict_paths or [])]
    if paths:
        g = _git(repo, "grep", "-l", "-E", "^(<<<<<<<|>>>>>>>)", sha, "--", *paths)
        if g.returncode == 0 and g.stdout.strip():
            problems.append("conflict markers remain in: "
                            + ", ".join(g.stdout.split()[:10]))
    # Resolution scope: content edits beyond the conflict paths are only
    # legitimate where the TARGET itself changed those files. Anything else
    # means the resolver rewrote accepted, uncontested engineering.
    if impl and base:
        mb = _git(repo, "merge-base", impl, base)
        if mb.returncode != 0:
            problems.append("no merge base between the accepted commit and "
                            "the integration target")
        else:
            mbb = mb.stdout.strip()
            tgt = set(p for p in _git(repo, "diff", "--name-only",
                                      f"{mbb}..{base}").stdout.splitlines()
                      if p.strip())
            res = set(p for p in _git(repo, "diff", "--name-only",
                                      f"{impl}..{sha}").stdout.splitlines()
                      if p.strip())
            out = sorted(res - tgt - set(paths))
            if out:
                problems.append("resolution edits outside conflict scope: "
                                + ", ".join(out[:10]))
    return problems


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
