"""codic.intents — the external-action intent journal.

External actions (launching a Herdr session, spawning a worker, a future git
merge or device window) cannot be atomic with a journal commit. The rule from
SPEC 5/9 is: persist the intent BEFORE the action, use a stable id, and
reconcile the actual outcome after a restart. This module is that intent
record. It is NOT operational truth (the event journal is); it is the
controller's durable note of "I decided to do X to the outside world under
this stable id", so a restart can distinguish an action that never started
from one that started but was never acknowledged.

One immutable JSON file per intent, keyed by the operation id that produced
it, written with O_EXCL so a recorded intent is never overwritten. Re-adding
the same op_id is a no-op (the intent already exists), which makes the
launch path idempotent across a crash between record and execute.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from codic import fs

_OPID_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")


class IntentError(Exception):
    pass


class Intents:
    def __init__(self, intents_dir: Path):
        self.dir = Path(intents_dir)

    def _path(self, op_id: str) -> Path:
        if not _OPID_RE.match(op_id):
            raise IntentError(f"intent op_id is not filesystem-safe: {op_id!r}")
        return self.dir / f"{op_id}.json"

    def record(self, op_id: str, *, kind: str, ticket, session: str,
               cmd: list[str], cwd: str, env: dict | None = None,
               lease_epoch=None) -> bool:
        """Durably record an intent before the action. Returns True if newly
        recorded, False if an intent with this op_id already exists (a retry
        after a crash). The caller must still reconcile actual state; a
        recorded intent does not prove the action ran."""
        rec = {"op_id": op_id, "kind": kind, "ticket": None if ticket is None
               else str(ticket), "session": session, "cmd": list(cmd),
               "cwd": cwd, "env": dict(env or {}),
               "lease_epoch": None if lease_epoch is None else int(lease_epoch),
               "at": fs.now_utc()}
        data = (json.dumps(rec, sort_keys=True) + "\n").encode()
        return fs.durable_append(self._path(op_id), data)

    def read(self) -> list[dict]:
        out = []
        for p in sorted(self.dir.glob("*.json")):
            try:
                out.append(json.loads(p.read_text()))
            except json.JSONDecodeError as e:
                raise IntentError(f"corrupt intent record {p.name}: {e}") from e
        return out

    def remove(self, op_id: str) -> bool:
        """Retire a reconciled intent: its outcome has been recorded, so the
        durable note must go. Keeping it would re-process the same dead
        action every tick, and re-recording the stable op id for a retry
        would silently no-op against the stale record. Returns True if a
        record was removed."""
        p = self._path(op_id)
        if p.exists():
            p.unlink()
            return True
        return False

    def by_session(self) -> dict[str, dict]:
        return {r["session"]: r for r in self.read() if r.get("session")}
