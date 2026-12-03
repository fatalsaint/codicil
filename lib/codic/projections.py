"""codic.projections — regenerate readable output from the journal.

`state/tickets/<id>.md` and `state/BOARD.md` are pure functions of State.
They are conveniences for humans and agents; they are never read back as
truth. `verify` recomputes them and reports any file that a human edited, so
a projection can never silently become a second source of truth.
"""
from __future__ import annotations

import json

from . import model
from .fs import atomic_write
from .paths import Codic

BOARD_HEADER = "# Codicil board (generated; do not edit)\n"


def _ticket_md(t: model.Ticket) -> str:
    fm = t.projection()
    lines = ["---"]
    for k in ("id", "title", "role", "priority", "status", "held", "lease_epoch",
              "leased_to", "attempts", "contract_digest", "commit", "evidence",
              "pinned_contract", "pinned_law", "created_at", "updated_at"):
        lines.append(f"{k}: {json.dumps(fm[k])}")
    lines.append(f"deps: {json.dumps(fm['deps'])}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def render(f: Codic, state: model.State) -> None:
    f.tickets_dir.mkdir(parents=True, exist_ok=True)
    live = set()
    for tid, t in state.tickets.items():
        name = f"{tid}.md"
        live.add(name)
        atomic_write(f.tickets_dir / name, _ticket_md(t))
    # drop projections for tickets that no longer exist (shouldn't happen;
    # tickets are never deleted, but keep the dir honest)
    for p in f.tickets_dir.glob("*.md"):
        if p.name not in live:
            p.unlink()
    atomic_write(f.board_path, _board(state))


def _board(state: model.State) -> str:
    cols = ("implementing", "review_ready", "approval_ready", "merge_ready", "merging", "done")
    out = [BOARD_HEADER, f"admission: {state.admission}  law_rev: {state.law_rev}  seq: {state.seq}", ""]
    ready = [t for t in state.tickets.values() if model.is_ready(state, t)]
    ready.sort(key=lambda t: (-t.priority, t.created_seq, str(t.id)))
    out.append(f"## ready ({len(ready)})")
    for t in ready:
        out.append(f"- {t.id} [{t.role}] {t.title} (prio {t.priority}, attempts {t.attempts})")
    for col in cols:
        rows = [t for t in state.tickets.values() if t.status == col]
        out.append("")
        out.append(f"## {col} ({len(rows)})")
        for t in rows:
            extra = f" lease {t.lease_epoch}" if col == "implementing" else ""
            out.append(f"- {t.id} {t.title}{extra}")
    blocked = [t for t in state.tickets.values() if model.is_blocked(state, t)]
    out.append("")
    out.append(f"## blocked ({len(blocked)})")
    for t in blocked:
        missing = [d for d in t.deps
                   if state.tickets.get(str(d)) is None or state.tickets[str(d)].status != "done"]
        out.append(f"- {t.id} {t.title} waiting on {', '.join(map(str, missing))}")
    held = [t for t in state.tickets.values() if t.held and t.status != "done"]
    if held:
        out.append("")
        out.append(f"## held ({len(held)})")
        for t in held:
            out.append(f"- {t.id} {t.title}")
    return "\n".join(out) + "\n"


def verify(f: Codic, state: model.State) -> list[str]:
    """Return a list of drift messages: projections that no longer match the
    journal (a human edited a generated file)."""
    drift: list[str] = []
    expected_board = _board(state)
    if f.board_path.exists() and f.board_path.read_text() != expected_board:
        drift.append("BOARD.md was edited; it is generated")
    for tid, t in state.tickets.items():
        p = f.tickets_dir / f"{tid}.md"
        want = _ticket_md(t)
        if p.exists() and p.read_text() != want:
            drift.append(f"tickets/{tid}.md was edited; it is generated")
    return drift
