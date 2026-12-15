"""codic.attachments — worker-run gate output bound to the revision (#256).

The collect harness re-runs the project's fast submission gates against
exactly the commit being submitted (#148), but a long-running host-side
suite (remote fixture host, shared-path coordination) cannot be re-run
there: whatever the worker ran during its working turns never reached the
submission bundle, and reviewers rejected submissions whose evidence
"contains no bounded host-suite result for this revision" (fleet T52).

`codic evidence attach` records one execution - command, exit code,
output, and the TREE BYTES it ran against, as a Git tree sha computed the
same way finalize computes the commit tree (HEAD + modifications +
untracked additions, session residue excluded). Finalize ingests the
records into the submission evidence and marks each BOUND or NOT-BOUND
against the tree of the commit actually submitted. The ledger stays
honest about a suite that ran before later edits moved the tree; the
reviewer sees the facts, not a bare claim.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

#: per-record output cap: head + tail with the elided middle counted
#: (#229 learned that unbounded evidence breaks transport; the journal
#: stores the bundle verbatim, so attachment blocks stay excerpted).
OUT_CAP = 8000


def slug(tid) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "-", str(tid))[:80]


def dir_for(f, tid, epoch) -> Path:
    return Path(f.attachments_dir) / f"{slug(tid)}-e{int(epoch)}"


def _git(cwd: Path, *args, env=None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args],
                          capture_output=True, text=True, env=env)


def tree_sha(clone: Path) -> str:
    """The tree the collect step would commit RIGHT NOW: HEAD plus tracked
    modifications plus untracked additions, with session residue excluded
    exactly as finalize excludes it (it deletes the residue before
    `git add -A`). Computed through a throwaway index so the worker's real
    index and worktree are untouched. '' when Git cannot answer."""
    fd, idx = tempfile.mkstemp(prefix="codic-idx-")
    os.close(fd)
    os.unlink(idx)    # git creates the index file itself
    env = {**os.environ, "GIT_INDEX_FILE": idx}
    try:
        if _git(clone, "read-tree", "HEAD", env=env).returncode != 0:
            return ""
        _git(clone, "add", "-A", "--", ".",
             ":(exclude,glob).codic-evidence*", ":(exclude)opencode.json",
             env=env)
        r = _git(clone, "write-tree", env=env)
        return r.stdout.strip() if r.returncode == 0 else ""
    finally:
        try:
            os.unlink(idx)
        except OSError:
            pass


def head_state(clone: Path) -> tuple[str, bool]:
    """(HEAD sha, tracked-or-untracked-clean) for the record header."""
    head = _git(clone, "rev-parse", "HEAD").stdout.strip()
    st = _git(clone, "status", "--porcelain", "--untracked-files=all")
    return head, st.returncode == 0 and not st.stdout.strip()


def record(f, tid, epoch, *, cmd: str, exit_code: int, output: str,
           head: str, clean: bool, tree: str, duration: float) -> Path:
    """One execution record, written atomically so a crashed attach leaves
    no half-file for finalize to ingest."""
    d = dir_for(f, tid, epoch)
    d.mkdir(parents=True, exist_ok=True)
    seq = len(list(d.glob("*.json")))
    path = d / f"{seq:04d}-{int(time.time())}.json"
    blob = json.dumps({
        "cmd": cmd, "exit": int(exit_code), "output": output[:OUT_CAP],
        "bytes": len(output.encode(errors="replace")),
        "head": head, "clean": bool(clean), "tree": tree,
        "duration": round(float(duration), 3),
        "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    })
    tmp = path.with_suffix(".tmp")
    tmp.write_text(blob)
    os.replace(tmp, path)
    return path


def _excerpt(output: str, nbytes: int) -> str:
    if len(output) <= OUT_CAP:
        return output.rstrip()
    head = output[:OUT_CAP - 4096]
    tail = output[-4096:]
    elided = len(output) - len(head) - len(tail)
    return (head.rstrip() + f"\n... {elided} bytes elided ...\n"
            + tail.lstrip())


def commit_tree(clone: Path, sha: str) -> str:
    r = _git(clone, "rev-parse", f"{sha}^{{tree}}")
    return r.stdout.strip() if r.returncode == 0 else ""


def ingest(f, tid, epoch, clone: Path, sha: str) -> tuple[str, int]:
    """Evidence block for this attempt's attachment records, plus the
    count. A record is BOUND when the tree it ran against is exactly the
    tree of `sha`; every record lands either way, with its facts. The
    attempt's directory is removed after ingestion; burned epochs' older
    directories go with it (a new attempt is a new epoch)."""
    d = dir_for(f, tid, epoch)
    if not d.is_dir():
        _sweep_older(f, tid, int(epoch))
        return "", 0
    ct = commit_tree(Path(clone), sha)
    lines = ["# attached gate output (worker-run during this attempt)"]
    n = nb = 0
    for p in sorted(d.glob("*.json")):
        try:
            rec = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        n += 1
        bound = bool(ct) and bool(rec.get("tree")) and rec.get("tree") == ct
        nb += 1 if bound else 0
        tree_state = "clean" if rec.get("clean") else "modified"
        lines.append(
            f"\n## [{'BOUND' if bound else 'NOT-BOUND'}] exit={rec.get('exit')} "
            f"run-at {str(rec.get('head') or '?')[:12]} tree={tree_state} "
            f"at {rec.get('at', '?')} duration={rec.get('duration')}s\n"
            f"$ {rec.get('cmd', '')}\n" + _excerpt(str(rec.get("output", "")),
                                                   int(rec.get("bytes") or 0)))
    out = "" if n == 0 else (
        "\n".join(lines) + f"\n[{nb}/{n} bound to {sha[:12]}]")
    shutil.rmtree(d, ignore_errors=True)
    _sweep_older(f, tid, int(epoch))
    return out, n


def _sweep_older(f, tid, epoch: int) -> None:
    """Attachment dirs for this ticket's older epochs are dead attempts:
    their submission (if any) already ingested them, and their trees can
    no longer bind anything."""
    base = Path(f.attachments_dir)
    if not base.is_dir():
        return
    s = slug(tid)
    for p in base.iterdir():
        m = re.fullmatch(rf"{re.escape(s)}-e(\d+)", p.name)
        if m and int(m.group(1)) < epoch:
            shutil.rmtree(p, ignore_errors=True)
