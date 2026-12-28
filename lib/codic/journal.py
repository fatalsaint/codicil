"""codic.journal — the authoritative append-only event log.

One immutable JSON file per event, named by zero-padded sequence number so
lexical order equals commit order. `append` commits durably and exactly once
(see fs.durable_append). `read` validates every event and refuses to return
a log with a gap or a corrupt record: a controller must fail closed rather
than replay a partial history and act on a wrong State.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import fs
from .events import Event, EventError


class JournalError(Exception):
    pass


class Journal:
    # side marker recording the highest sequence ever handed out (#163)
    _HW = ".highwater"

    def __init__(self, events_dir: Path):
        self.dir = Path(events_dir)

    def _path(self, seq: int) -> Path:
        return self.dir / f"{seq:010d}.json"

    def next_seq(self) -> int:
        # #163: numbers are allocated above every sequence the journal has
        # ever handed out, not merely above the files that survive today.
        # An external writer that removes event files - a state-directory
        # snapshot doing `git clean` was the observed cause - then leaves a
        # gap that `read` refuses loudly, instead of handing a deleted
        # number to a different event and silently aliasing two histories.
        return max(self._last_seq(), self._highwater()) + 1

    def _highwater(self) -> int:
        try:
            return int((self.dir / self._HW).read_text().strip())
        except (OSError, ValueError):
            return 0

    def _bump(self, seq: int) -> None:
        if seq > self._highwater():
            fs.atomic_write(self.dir / self._HW, f"{seq}\n")

    def _last_seq(self) -> int:
        seqs = [int(p.stem) for p in self.dir.glob("*.json") if p.stem.isdigit()]
        return max(seqs) if seqs else 0

    def append(self, ev: Event) -> bool:
        """Durably commit an event. Returns False if its seq already exists
        (a committed event is never overwritten)."""
        data = (json.dumps(ev.to_dict(), sort_keys=True) + "\n").encode()
        committed = fs.durable_append(self._path(ev.seq), data)
        self._bump(ev.seq)     # the number is spent either way
        return committed

    def read(self) -> list[Event]:
        return self._read_from(1)

    def read_since(self, after_seq: int) -> list[Event]:
        """Events with seq > after_seq, continuity-validated from
        after_seq+1. Used by Controller incremental replay; a gap at
        the boundary or a corrupt new event raises JournalError
        (fail closed) exactly as read() does for the full history."""
        return self._read_from(after_seq + 1)

    def _read_from(self, first_expected: int) -> list[Event]:
        files = sorted(p for p in self.dir.glob("*.json")
                       if p.stem.isdigit() and int(p.stem) >= first_expected)
        events: list[Event] = []
        expected = first_expected
        for p in files:
            seq = int(p.stem)
            if seq != expected:
                raise JournalError(
                    f"journal gap: expected seq {expected}, found {seq} ({p.name}); "
                    "refusing to replay an incomplete history")
            try:
                obj = json.loads(p.read_text())
            except json.JSONDecodeError as e:
                raise JournalError(f"corrupt event {p.name}: {e}") from e
            try:
                ev = Event.from_dict(obj)
            except EventError as e:
                raise JournalError(f"invalid event {p.name}: {e}") from e
            if ev.seq != seq:
                raise JournalError(f"event {p.name} declares seq {ev.seq}")
            events.append(ev)
            expected += 1
        return events

    def op_ids(self) -> set[str]:
        return {ev.op_id for ev in self.read()}
