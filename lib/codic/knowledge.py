"""codic.knowledge — typed continuity records and their integrity rules.

Design contract: docs/design/knowledge-model.md. Entries are flat typed
records with explicit relationships: no ontology, no inference, no
embeddings. This module validates at record time and answers bounded
queries over folded state; it never judges engineering truth, only
structure, authority inputs, and relationship integrity.
"""
from __future__ import annotations

from . import model

KINDS = ("objective", "constraint", "decision", "finding", "hypothesis",
         "negative_result", "question", "session_note", "checkpoint")

LIFECYCLES = ("active", "withdrawn", "superseded")

STANDINGS = ("asserted", "accepted", "disputed", "refuted")

# Legal standing transitions (design §5). refuted is terminal: a revived
# claim is a new entry, optionally superseding the refuted one.
STANDING_TRANSITIONS = {
    "asserted": {"accepted", "disputed", "refuted"},
    "accepted": {"disputed", "refuted"},
    "disputed": {"accepted", "refuted"},
    "refuted": set(),
}

LINK_TYPES = ("informs", "blocks", "requires", "contradicts", "answers")

# `answers` may only point at a question; every link target must exist.
SCOPES = ("project",)


class KnowledgeError(Exception):
    pass


def check_scope(scope: str) -> None:
    if scope == "project":
        return
    for prefix in ("objective:", "ticket:", "session:"):
        if scope.startswith(prefix) and scope[len(prefix):].strip():
            return
    raise KnowledgeError(
        f"scope {scope!r} must be 'project', 'objective:<id>', 'ticket:<id>'"
        " (or 'session:<id>' for notes and checkpoints)")


def validate_entry(entry: dict) -> dict:
    """Validate a knowledge.add payload entry; return it normalized."""
    if not str(entry.get("id", "")).strip():
        raise KnowledgeError("entry needs an id")
    kind = str(entry.get("kind", ""))
    if kind not in KINDS:
        raise KnowledgeError(f"kind {kind!r} not in {KINDS}")
    if kind in ("session_note", "checkpoint"):
        raise KnowledgeError(
            f"{kind} entries are recorded via note.add / checkpoint.record")
    if not str(entry.get("title", "")).strip():
        raise KnowledgeError("entry needs a title")
    if not str(entry.get("body", "")).strip():
        raise KnowledgeError("entry needs a body")
    scope = str(entry.get("scope", "project"))
    check_scope(scope)
    conds = entry.get("conditions") or {}
    if not isinstance(conds, dict) or any(
            not isinstance(k, str) or not isinstance(v, str)
            for k, v in conds.items()):
        raise KnowledgeError("conditions must be string -> string pairs")
    if kind == "negative_result":
        if not conds:
            raise KnowledgeError(
                "a negative result must carry the conditions it was observed "
                "under (no silent generalization)")
        if not str(entry.get("generalization", "")).strip():
            raise KnowledgeError(
                "a negative result must state its generalization: what it "
                "does and does not rule out")
    for link in entry.get("links") or []:
        check_link(link)
    return entry


def check_link(link: dict) -> None:
    if not isinstance(link, dict):
        raise KnowledgeError(f"link must be an object: {link!r}")
    ltype = str(link.get("type", ""))
    if ltype not in LINK_TYPES:
        raise KnowledgeError(f"link type {ltype!r} not in {LINK_TYPES}")
    if not str(link.get("target", "")).strip():
        raise KnowledgeError("link needs a target entry id")


def validate_standing_change(current: str, target: str) -> None:
    if target not in STANDINGS:
        raise KnowledgeError(f"standing {target!r} not in {STANDINGS}")
    if target == current:
        raise KnowledgeError(f"entry already has standing {current}")
    if target not in STANDING_TRANSITIONS.get(current, set()):
        raise KnowledgeError(
            f"illegal standing transition {current} -> {target} "
            "(refuted is terminal; revive as a new entry)")


def supersession_check(state: model.State, new_id: str, old_id: str) -> None:
    """Integrity for knowledge.supersede (design §7.1)."""
    new = state.knowledge.get(new_id)
    old = state.knowledge.get(old_id)
    if new is None or old is None:
        raise KnowledgeError(f"supersede needs both entries to exist "
                             f"({new_id!r}, {old_id!r})")
    if new_id == old_id:
        raise KnowledgeError("an entry cannot supersede itself")
    if new.kind != old.kind:
        raise KnowledgeError(
            f"a {new.kind} cannot supersede a {old.kind}; corrections stay "
            "within their kind")
    if old.lifecycle != "active":
        raise KnowledgeError(
            f"{old_id} is {old.lifecycle}; only active entries are superseded")
    # competing corrections: at most one active superseder per entry
    for e in state.knowledge.values():
        if e.lifecycle == "active" and e.id != new_id and any(
                l.get("type") == "supersedes" and l.get("target") == old_id
                for l in e.links):
            raise KnowledgeError(
                f"{old_id} already has an active superseder ({e.id}); "
                "withdraw or dispute it before a competing correction")
    # cycle prevention: old must not already (transitively) supersede new.
    # The walk sees every supersedes edge, including history: a cycle in the
    # recorded graph is a cycle even if an intermediate link is withdrawn.
    seen, cur = set(), new_id
    while True:
        superseder = None
        for e in state.knowledge.values():
            if any(l.get("type") == "supersedes" and l.get("target") == cur
                   for l in e.links):
                superseder = e.id
                break
        if superseder is None:
            break
        if superseder in seen or superseder == old_id:
            raise KnowledgeError(
                f"supersede {new_id} -> {old_id} would create a cycle")
        seen.add(superseder)
        cur = superseder


def question_is_open(state: model.State, entry) -> bool:
    """A question is open while no active entry answers it (design §3)."""
    if entry.kind != "question" or entry.lifecycle != "active":
        return False
    return not any(e.lifecycle == "active"
                   and any(l.get("type") == "answers"
                           and l.get("target") == entry.id for l in e.links)
                   for e in state.knowledge.values())


def conditions_match(conditions: dict, context_values: dict) -> str:
    """Literal key/value comparison only (design §6)."""
    if not conditions:
        return "match"
    state = "match"
    for k, v in conditions.items():
        if k not in context_values:
            return "unknown"
        if context_values[k] != v:
            state = "differ"
    return state


def order_desc(entries):
    """Deterministic ordering: recency descending, then id ascending.

    updated_at is an ISO-8601 string, so lexicographic order equals time
    order. Sort by id first, then stable-sort by recency descending: ties
    keep id ascending.
    """
    by_id = sorted(entries, key=lambda e: e.id)
    return sorted(by_id, key=lambda e: (e.updated_at or "", e.created_seq),
                  reverse=True)


def query(state: model.State, *, kind=None, scope=None, standing=None,
          lifecycle=None, text=None, since=None, ticket=None,
          limit=50, cursor=0):
    """Bounded, deterministic query over folded state (context-reconstruction §8).

    Linear scan by design: the curated store stays small because supersession
    and resolution retire entries. Returns (rows, next_cursor).
    """
    limit = max(1, min(int(limit), 500))
    rows = []
    for e in state.knowledge.values():
        if kind and e.kind != kind:
            continue
        if scope and e.scope != scope:
            continue
        if standing and e.standing != standing:
            continue
        if lifecycle and e.lifecycle != lifecycle:
            continue
        if ticket and e.ticket != str(ticket) and e.scope != f"ticket:{ticket}":
            continue
        if since and (e.updated_at or "") < str(since):
            continue
        if text:
            hay = f"{e.title}\n{e.body}".lower()
            if str(text).lower() not in hay:
                continue
        rows.append(e)
    rows = order_desc(rows)
    total = len(rows)
    page = rows[cursor:cursor + limit]
    nxt = cursor + limit if cursor + limit < total else None
    return page, nxt


def history(state: model.State, entry_id: str) -> list:
    """The full supersession chain for an entry, oldest first."""
    if entry_id not in state.knowledge:
        raise KnowledgeError(f"no entry {entry_id!r}")
    # walk down: who does this entry supersede
    down, cur, seen = [], entry_id, set()
    while cur and cur not in seen:
        seen.add(cur)
        e = state.knowledge.get(cur)
        if e is None:
            break
        down.append(e)
        targets = [l["target"] for l in e.links
                   if l.get("type") == "supersedes"]
        cur = targets[0] if targets else None
    # walk up: who supersedes this entry (chain stays linear per §7.1)
    up, cur = [], entry_id
    while True:
        nxt = None
        for e in state.knowledge.values():
            if any(l.get("type") == "supersedes" and l.get("target") == cur
                   for l in e.links):
                nxt = e.id
                break
        if nxt is None or nxt in seen:
            break
        up.append(state.knowledge[nxt])
        seen.add(nxt)
        cur = nxt
    return list(reversed(down)) + up
