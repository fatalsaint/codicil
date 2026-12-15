"""consecutive-attempt-failure ledger (issue #158).

An attempt failure recorded as non-substantive returns the ticket to
`proposed` with nothing changed about the contract, so the next tick
relaunches the same agent prompt against the same unsatisfiable or
protocol-broken situation. Two deployment loops burned prepaid specialist
quota that way: a worker exiting without a submission, and a worker
correctly refusing a contract whose acceptance its own instructions made
unreachable. This ledger bounds consecutive non-substantive failures per
ticket while the contract digest is unchanged: at the bound the runner
stops claiming and blockers raises one high decision naming the repeated
reason, so a contract defect becomes an operator decision instead of a
spending loop. Operational state, never journal input - like the launch
notes, the blockers compute reads it and the journal never does.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import fs

LOOP_LIMIT = 3      # consecutive non-substantive failures before dispatch stops


def _path(f) -> Path:
    return Path(f.state) / "lifecycle" / "attemptloop.json"


def read(f) -> dict:
    try:
        return json.loads(_path(f).read_text())
    except (OSError, ValueError):
        return {}


def write(f, notes: dict) -> None:
    d = _path(f).parent
    d.mkdir(parents=True, exist_ok=True)
    fs.atomic_write(_path(f), json.dumps(notes, sort_keys=True))


def bump(f, tid: str, digest: str, reason: str, at: str) -> int:
    """Record one non-substantive failure; the count only chains while the
    ticket's contract digest is unchanged. Returns the new count."""
    notes = read(f)
    note = notes.get(str(tid)) or {}
    count = int(note.get("count") or 0) + 1 if note.get("digest") == digest \
        else 1
    notes[str(tid)] = {"count": count, "digest": digest,
                       "reason": str(reason)[:400], "at": at}
    write(f, notes)
    return count


def clear(f, tid: str) -> bool:
    notes = read(f)
    if str(tid) in notes:
        del notes[str(tid)]
        write(f, notes)
        return True
    return False


def blocked(notes: dict, tid: str, digest: str = "") -> dict | None:
    """A pause applies only while the contract digest is unchanged: an
    amendment re-opens attempts (issue #185 - the decision text promised
    this, the code did not deliver it, and amended tickets stayed silently
    paused because the next bump that would reset the count could never
    happen while dispatch was blocked)."""
    note = notes.get(str(tid)) or {}
    if int(note.get("count") or 0) < LOOP_LIMIT:
        return None
    if digest and note.get("digest") and note.get("digest") != digest:
        return None
    return note
