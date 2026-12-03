"""codic.paths — the V2 on-disk layout (SPEC 5).

The clone lives at `.codic` inside the user's repository. `root` is that
directory. Contracts and laws are human-editable inputs; `state/events` is
the authoritative journal; `state/tickets` and `state/BOARD.md` are
regenerable projections that are never a source of truth.
"""
from __future__ import annotations

from pathlib import Path


class Codic:
    def __init__(self, root: Path):
        self.root = Path(root)

    # inputs (human-editable, versioned by digest)
    @property
    def laws_dir(self) -> Path:
        return self.root / "laws"

    @property
    def capacity_path(self) -> Path:
        return self.root / "capacity.toml"

    @property
    def policy_path(self) -> Path:
        return self.root / "policy.toml"

    @property
    def objectives_path(self) -> Path:
        return self.root / "objectives.toml"

    @property
    def contracts_dir(self) -> Path:
        return self.root / "contracts"

    # authoritative operational state
    @property
    def state(self) -> Path:
        return self.root / "state"

    @property
    def events_dir(self) -> Path:
        return self.state / "events"

    @property
    def evidence_dir(self) -> Path:
        return self.state / "evidence"

    @property
    def snapshots_dir(self) -> Path:
        return self.state / "snapshots"

    # external-action intent journal: intent recorded BEFORE the action.
    # Not the operational truth; it is the reconciler's record of what the
    # controller intended to do to the outside world, so a restart can tell
    # "did not happen" from "happened but unacknowledged".
    @property
    def intents_dir(self) -> Path:
        return self.state / "intents"

    # mock backend session bookkeeping (pidfiles); real backends have their
    # own external state (Herdr panes, tmux panes) and use none of this.
    @property
    def sessions_dir(self) -> Path:
        return self.state / "sessions"

    # regenerable projections (never authoritative)
    @property
    def tickets_dir(self) -> Path:
        return self.state / "tickets"

    @property
    def board_path(self) -> Path:
        return self.state / "BOARD.md"

    # control
    @property
    def locks_dir(self) -> Path:
        return self.state / "locks"

    @property
    def writer_lock(self) -> Path:
        return self.locks_dir / "writer.lock"

    def ensure(self) -> None:
        for d in (self.laws_dir, self.contracts_dir, self.events_dir,
                  self.evidence_dir, self.snapshots_dir, self.intents_dir,
                  self.sessions_dir, self.tickets_dir, self.locks_dir):
            d.mkdir(parents=True, exist_ok=True)
