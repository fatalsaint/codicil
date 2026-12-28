"""codic.projections — regenerate readable output from the journal.

`state/tickets/<id>.md` and `state/BOARD.md` are pure functions of State.
They are conveniences for humans and agents; they are never read back as
truth. `verify` recomputes them and reports any file that a human edited, so
a projection can never silently become a second source of truth.
"""
from __future__ import annotations

import json

from . import eligibility, model
from .capacity import Capacity
from .fs import atomic_write
from .paths import Codic

BOARD_HEADER = "# Codicil board (generated; do not edit)\n"


def _priority_class(cap: Capacity, t: model.Ticket) -> str:
    return t.priority_class or cap.priority_class_name(t.priority)


def _profile_names(cap: Capacity, t: model.Ticket) -> tuple[str, str]:
    declared = t.profile or cap.profile_default
    return declared, model.effective_profile(t, cap.profile_default)


def _ticket_md(t: model.Ticket, cap: Capacity, effective: int) -> str:
    fm = t.projection()
    fm["priority_class"] = _priority_class(cap, t)
    fm["effective_priority"] = int(effective)
    fm["effective_priority_class"] = cap.priority_class_name(effective)
    declared_profile, effective_profile = _profile_names(cap, t)
    fm["profile"] = declared_profile
    fm["profile_effective"] = effective_profile
    lines = ["---"]
    for k in ("id", "title", "role", "priority", "priority_class",
              "effective_priority", "effective_priority_class",
              "profile", "profile_effective", "escalations",
              "escalation_reason",
              "status", "held", "lease_epoch", "leased_to", "attempts",
              "reservations",
              "contract_digest", "commit", "evidence", "pinned_contract",
              "pinned_law", "created_at", "updated_at"):
        lines.append(f"{k}: {json.dumps(fm[k])}")
    lines.append(f"deps: {json.dumps(fm['deps'])}")
    if t.integration:
        integ = {k: v for k, v in t.integration.items() if k != "accepted"}
        lines.append(f"integration: {json.dumps(integ, sort_keys=True)}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def _label(cap: Capacity, t: model.Ticket, effective: int) -> str:
    declared = _priority_class(cap, t)
    eff = cap.priority_class_name(effective)
    declared_profile, effective_profile = _profile_names(cap, t)
    label = (f"priority {declared}={t.priority}, "
             f"effective {eff}={effective}")
    if effective_profile != declared_profile:
        label += (f", profile {declared_profile}->"
                  f"{effective_profile} ({t.escalations})")
    else:
        label += f", profile {declared_profile}"
    return label


def render(f: Codic, state: model.State, capacity: Capacity | None = None) -> None:
    cap = capacity or Capacity.load(f.capacity_path)
    memo = eligibility.effective_priorities(state)
    f.tickets_dir.mkdir(parents=True, exist_ok=True)
    live = set()
    for tid, t in state.tickets.items():
        name = f"{tid}.md"
        live.add(name)
        atomic_write(f.tickets_dir / name,
                     _ticket_md(t, cap, memo.get(tid, t.priority)))
    # drop projections for tickets that no longer exist (shouldn't happen;
    # tickets are never deleted, but keep the dir honest)
    for p in f.tickets_dir.glob("*.md"):
        if p.name not in live:
            p.unlink()
    atomic_write(f.board_path, _board(state, cap, memo))
    atomic_write(f.knowledge_path, _knowledge(state))


KNOWLEDGE_HEADER = """# Codicil knowledge (generated; do not edit)

Active curated entries. Superseded, withdrawn, and refuted history lives in
the journal: `codic knowledge history <id>`.
"""


def _knowledge(state: model.State) -> str:
    from . import knowledge as knowledge_mod
    out = [KNOWLEDGE_HEADER, f"seq: {state.seq}", ""]
    active = [e for e in state.knowledge.values() if e.lifecycle == "active"]
    if not active:
        out.append("(no knowledge entries)")
        return "\n".join(out) + "\n"
    by_scope: dict = {}
    for e in active:
        by_scope.setdefault(e.scope, []).append(e)
    for scope in sorted(by_scope):
        out.append(f"## {scope}")
        for e in knowledge_mod.order_desc(by_scope[scope]):
            out.append(f"- {e.id} [{e.kind}/{e.standing}] {e.title}")
        out.append("")
    return "\n".join(out)


def _board(state: model.State, cap: Capacity, memo: dict[str, int]) -> str:
    cols = ("implementing", "review_ready", "approval_ready", "merge_ready",
            "merging", "done")
    out = [BOARD_HEADER,
           f"admission: {state.admission}  law_rev: {state.law_rev}  seq: {state.seq}",
           ""]
    ready = [t for t in state.tickets.values() if model.is_ready(state, t)]
    out.append(f"## ready ({len(ready)})")
    for t in eligibility.priority_order(state, ready, memo):
        out.append(f"- {t.id} [{t.role}] {t.title} "
                   f"({_label(cap, t, memo.get(t.id, t.priority))}, "
                   f"attempts {t.attempts})")
    for col in cols:
        rows = [t for t in state.tickets.values() if t.status == col]
        out.append("")
        out.append(f"## {col} ({len(rows)})")
        for t in eligibility.priority_order(state, rows, memo):
            extra = f" lease {t.lease_epoch}" if col == "implementing" else ""
            out.append(f"- {t.id} {t.title}{extra} "
                       f"({_label(cap, t, memo.get(t.id, t.priority))})")
    blocked = [t for t in state.tickets.values() if model.is_blocked(state, t)]
    out.append("")
    out.append(f"## blocked ({len(blocked)})")
    for t in eligibility.priority_order(state, blocked, memo):
        missing = [d for d in t.deps
                   if state.tickets.get(str(d)) is None or state.tickets[str(d)].status != "done"]
        out.append(f"- {t.id} {t.title} waiting on {', '.join(map(str, missing))} "
                   f"({_label(cap, t, memo.get(t.id, t.priority))})")
    held = [t for t in state.tickets.values() if t.held and t.status != "done"]
    if held:
        out.append("")
        out.append(f"## held ({len(held)})")
        for t in eligibility.priority_order(state, held, memo):
            out.append(f"- {t.id} {t.title} "
                       f"({_label(cap, t, memo.get(t.id, t.priority))})")
    if state.budgets:
        out.append("")
        out.append(f"## spend caps ({len(state.budgets)})")
        for key in sorted(state.budgets):
            e = state.budgets[key]
            lim = e.get("limit_usd") or "unbounded"
            flags = " exhausted" if e.get("exhausted") else ""
            flags += " closed" if e.get("closed") else ""
            out.append(f"- {key}: {e.get('spent_usd', 0)} / {lim} USD, "
                       f"{e.get('spent_tokens', 0)} tokens reserved "
                       f"{e.get('reserved_usd', 0)}{flags}")
    return "\n".join(out) + "\n"


def verify(f: Codic, state: model.State,
           capacity: Capacity | None = None) -> list[str]:
    """Return a list of drift messages: projections that no longer match the
    journal (a human edited a generated file)."""
    cap = capacity or Capacity.load(f.capacity_path)
    memo = eligibility.effective_priorities(state)
    drift: list[str] = []
    expected_board = _board(state, cap, memo)
    if f.board_path.exists() and f.board_path.read_text() != expected_board:
        drift.append("BOARD.md was edited; it is generated")
    for tid, t in state.tickets.items():
        p = f.tickets_dir / f"{tid}.md"
        want = _ticket_md(t, cap, memo.get(tid, t.priority))
        if p.exists() and p.read_text() != want:
            drift.append(f"tickets/{tid}.md was edited; it is generated")
    return drift
