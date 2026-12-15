"""codic.cache_gc — build-cache garbage collection (#211).

The fleet's build wrapper keys each worktree's cargo target dir by the
worktree's absolute path: slashes become dashes, the leading dash is
dropped (``key=${root//\\//-}; key=${key#-}``). Every attempt, review round
and merge clone adds one dir (~2.5-3G) and nothing removes them: on the
live fleet the cache reached 166G, filled /home to 100%, and killed the
runner writing its journal (OSError 28).

The sweep is safe in the encode direction. Decoding a key is lossy (a
path with literal dashes, ``T01-e1``, decodes to a path that never
existed), so instead every live worktree dir under Codicil's state root
is encoded and cache dirs matching nothing live are deleted. A live
worktree always exists on disk while its session or gate can run, so its
cache dir is live too; a merge clone is journalled and removed by the
merge backend, which orphans its cache dir on the same tick. Dirs touched
inside the grace window are kept: builds started outside Codicil (manual
``nx`` runs) touch their target dir continuously, and the grace keeps the
sweep from deleting a dir mid-build. The LRU cap is the backstop - when
the cache still exceeds it, dirs go oldest-first (a live dir that goes is
a rebuild, never a correctness loss; the grace window protects anything
actively building).
"""
from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

# state subtrees that hold per-build worktrees
_LIVE_SUBTREES = ("worktrees", "merges", "reviews", "recoveries")


def key_for(path) -> str:
    """The build wrapper's cache key for a worktree root: absolute path,
    '/' -> '-', one leading dash dropped."""
    key = str(Path(path).resolve()).replace("/", "-")
    return key[1:] if key.startswith("-") else key


def live_keys(state_root) -> set[str]:
    """Cache keys of every worktree dir that currently exists on disk."""
    out: set[str] = set()
    root = Path(state_root)
    for sub in _LIVE_SUBTREES:
        d = root / sub
        if not d.is_dir():
            continue
        for p in d.iterdir():
            if p.is_dir():
                out.add(key_for(p))
    return out


def dir_size(path: Path) -> int:
    total = 0
    for dirpath, _dirs, files in os.walk(path):
        for fn in files:
            try:
                total += os.lstat(os.path.join(dirpath, fn)).st_size
            except OSError:
                pass
    return total


def sweep(cache_root, state_root, *, max_bytes: int = 0,
          grace_secs: float = 3600.0, now: float | None = None) -> list[str]:
    """Delete orphaned ``target/<key>`` dirs; return the deleted keys.

    An orphan is a target dir whose key matches no live worktree and
    whose mtime is older than the grace window. With ``max_bytes`` set,
    the cache is additionally LRU-trimmed to the cap, oldest mtime first,
    skipping dirs inside the grace window (an active build's dir).
    Only dirs directly under ``target/`` are ever touched - the shared
    registry/caches beside it are not ours to prune.
    """
    target = Path(cache_root) / "target"
    if not target.is_dir():
        return []
    now = time.time() if now is None else float(now)
    live = live_keys(state_root)
    deleted: list[str] = []

    def _dirs():
        out = []
        for p in target.iterdir():
            if p.name.startswith(".") or not p.is_dir():
                continue
            try:
                out.append((p.stat().st_mtime, p))
            except OSError:
                pass
        return out

    orphans = [(mt, p) for mt, p in _dirs()
               if p.name not in live and now - mt >= grace_secs]
    for _mt, p in sorted(orphans):
        shutil.rmtree(p, ignore_errors=True)
        deleted.append(p.name)

    if max_bytes > 0:
        remaining, total = [], 0
        for mt, p in _dirs():
            if now - mt < grace_secs:
                continue  # actively building: never trim mid-build
            sz = dir_size(p)
            remaining.append((mt, sz, p))
            total += sz
        remaining.sort()
        i = 0
        while total > max_bytes and i < len(remaining):
            _mt, sz, p = remaining[i]
            i += 1
            shutil.rmtree(p, ignore_errors=True)
            total -= sz
            deleted.append(p.name)
    return deleted
