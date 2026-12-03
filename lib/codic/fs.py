"""codic.fs — durability primitives for the V2 control plane.

V1 shipped `atomic_write` (temp + rename, no fsync) and a per-domain flock.
Those are reused here, but their failure semantics are stated, not assumed:

* rename is atomic on a POSIX filesystem, so a reader of a *projection*
  never sees a partial file. That is enough for regenerable output.
* rename alone does NOT make a write durable across power loss: without an
  fsync of the file before rename and of the directory after, the bytes or
  the directory entry can be lost. The authoritative journal therefore uses
  `durable_append`, which fsyncs the temp file, renames with O_EXCL so a
  committed event is never overwritten, then fsyncs the directory before the
  caller is told the event is committed.

Single-writer is a process-lifetime advisory flock on one host and one
filesystem. It serializes cooperating writers; it is NOT a lock on NFS or
other network filesystems, and V2 does not claim otherwise.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

UTC = "%Y-%m-%dT%H:%M:%SZ"


def now_utc() -> str:
    """Wall-clock stamp for RECORDING only. Reducers must never call this;
    they consume the `at` field already stored in an event."""
    return datetime.now(timezone.utc).strftime(UTC)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _fsync_dir(path: Path) -> None:
    fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_write(path: Path, text: str) -> None:
    """Regenerable projection write: unique temp + atomic rename. Not durable
    on its own; callers use it only for output that can be rebuilt."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise


def durable_append(path: Path, data: bytes) -> bool:
    """Commit `data` at `path` durably and exactly once.

    Returns True if this call created the file, False if it already existed
    (a committed event is never overwritten). The commit point is the O_EXCL
    rename; the file is fsynced before it and the directory fsynced after, so
    a return of True means the bytes and the directory entry are durable.
    A crash before the rename leaves only an orphan temp that replay ignores.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        # O_EXCL rename target: if the final path already exists, another
        # writer committed first. os.link+unlink gives an atomic no-clobber
        # publish; fall back to rename when link is unsupported.
        try:
            os.link(tmp, path)
            committed = True
        except FileExistsError:
            committed = False
        except OSError:
            # Filesystem without hardlinks: rename is atomic but clobbers, so
            # guard with a non-clobber rename via link semantics unavailable;
            # refuse rather than risk overwriting a committed event.
            raise RuntimeError(f"cannot publish {path} without no-clobber rename")
        _fsync_dir(path.parent)
        return committed
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


@contextlib.contextmanager
def single_writer(lock_path: Path):
    """Hold an exclusive advisory flock for the whole transaction."""
    import fcntl
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lf = open(lock_path, "w")
    try:
        fcntl.flock(lf, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(lf, fcntl.LOCK_UN)
        lf.close()
