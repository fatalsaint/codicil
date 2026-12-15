"""codic.context — deterministic, scoped, budget-aware context reconstruction.

Design contract: docs/design/context-reconstruction.md. A bundle is a pure
function of folded journal state plus arguments: same journal prefix plus
same arguments yields byte-identical output. It selects, ranks, and rotates;
it never accumulates history. Mandatory items are fully present or the
result is explicitly incomplete; there is no silent mandatory omission.

Token estimator is fixed and dumb by design: ceil(chars / 4), printed with
the bundle. No tokenizer, no embeddings, no AI ranking.
"""
from __future__ import annotations

import math

from . import knowledge, model

INCOMPLETE_EXIT = 3


def est_tokens(text: str) -> int:
    return math.ceil(len(text) / 4)


def _entry_text(e, flags=()) -> str:
    lines = [f"[{e.kind}/{e.standing}] {e.title}"]
    if e.body:
        lines.append(e.body)
    if e.conditions:
        conds = ", ".join(f"{k}={v}" for k, v in sorted(e.conditions.items()))
        lines.append(f"conditions: {conds}")
    if e.generalization:
        lines.append(f"generalization: {e.generalization}")
    ab = e.asserted_by or {}
    lines.append(f"asserted by {ab.get('id', '?')} ({ab.get('role', '?')}) "
                 f"at {e.created_at}")
    for v in e.validated_by[-2:]:
        lines.append(f"validated {v.get('standing')} by {v.get('by')} "
                     f"at {v.get('at')}"
                     + (f" evidence={v.get('evidence')}" if v.get("evidence")
                        else ""))
    for d in e.disputes[-2:]:
        lines.append(f"disputed by {d.get('by')} at {d.get('at')}: "
                     f"{d.get('reason')}")
    if e.links:
        lines.append("links: " + ", ".join(
            f"{l['type']}:{l['target']}" for l in e.links))
    if flags:
        lines.append("flags: " + ", ".join(sorted(flags)))
    return "\n".join(lines)


def _item(cls, e, text, flags=(), ident=None):
    return {"id": ident or e.id, "kind": e.kind, "standing": e.standing,
            "scope": e.scope, "class": cls, "tokens": est_tokens(text),
            "text": text, "flags": sorted(flags)}


class Bundle:
    def __init__(self, budget):
        self.budget = int(budget)
        self.items = []
        self.spent = 0
        self.omitted_optional = []
        self.mandatory_omitted = []

    def _fits(self, tokens):
        return self.spent + tokens <= self.budget

    def add_mandatory(self, item):
        if self._fits(item["tokens"]):
            self.items.append(item)
            self.spent += item["tokens"]
        else:
            self.mandatory_omitted.append(
                {"id": item["id"], "kind": item["kind"],
                 "tokens": item["tokens"]})

    def add_optional(self, item):
        if self._fits(item["tokens"]):
            self.items.append(item)
            self.spent += item["tokens"]
        else:
            self.omitted_optional.append(
                {"id": item["id"], "kind": item["kind"],
                 "tokens": item["tokens"]})


def _scope_set_for(state, view, anchors, objective_id, ticket_id):
    scopes = {"project"}
    tickets = set()
    objectives = set()
    if objective_id:
        objectives.add(objective_id)
        scopes.add(f"objective:{objective_id}")
    if ticket_id:
        tickets.add(ticket_id)
        scopes.add(f"ticket:{ticket_id}")
        t = state.tickets.get(ticket_id)
        if t is not None and t.objective:
            objectives.add(t.objective)
            scopes.add(f"objective:{t.objective}")
        for d in _dep_closure(state, ticket_id):
            tickets.add(d)
            scopes.add(f"ticket:{d}")
    for a in anchors:
        if a in state.tickets:
            tickets.add(a)
            scopes.add(f"ticket:{a}")
    return scopes, tickets, objectives


def _dep_closure(state, tid, seen=None):
    seen = seen if seen is not None else set()
    t = state.tickets.get(tid)
    if t is None:
        return set()
    out = set()
    for d in t.deps:
        d = str(d)
        if d not in seen:
            seen.add(d)
            out.add(d)
            out |= _dep_closure(state, d, seen)
    return out


def _default_context_values(state, ticket_id):
    """Context values used for condition matching. Derived from recorded
    state only (never the wall clock): the ticket's declared resources/model
    family show up as `model`; projects pass explicit --value pairs."""
    vals = {}
    if ticket_id:
        t = state.tickets.get(ticket_id)
        if t is not None:
            if t.model:
                vals["model"] = str(t.model)
            if t.provider:
                vals["provider"] = str(t.provider)
    return vals


def build_bundle(state, *, view="project", ticket=None, objective=None,
                 session=None, anchors=(), excludes=(), budget,
                 notes_per_ticket=2, values=None, include_superseded=False,
                 objectives=None):
    """Pure fold: returns the bundle dict. `objectives` is the parsed
    objectives config (list of objectives.Objective) for summaries.
    `session` keys the unticketed-session view (context-reconstruction §2)."""
    ticket_id = str(ticket) if ticket else None
    objective_id = str(objective) if objective else None
    session_id = str(session) if session else None
    anchor_entries = {str(a) for a in anchors if str(a) in state.knowledge}
    scopes, tickets, _objs = _scope_set_for(
        state, view, tuple(str(a) for a in anchors), objective_id, ticket_id)
    if session_id:
        scopes.add(f"session:{session_id}")
    values = dict(values or {})
    values = {**_default_context_values(state, ticket_id), **values}
    b = Bundle(budget)
    exclude_ids = {str(x) for x in excludes}

    def base_relevant(e):
        if e.id in exclude_ids:
            return False
        if e.lifecycle == "withdrawn":
            return False
        if e.lifecycle == "superseded" and not include_superseded:
            return False
        if e.standing == "refuted" and not include_superseded:
            return False
        if e.id in anchor_entries:
            return True
        if e.scope in scopes:
            return True
        if e.ticket and e.ticket in tickets:
            return True
        return False

    # Relevance set = scope match ∪ one hop of typed links from that set in
    # either direction (context-reconstruction §2). Depth capped at one hop;
    # no transitive closure explosion.
    pool = [e for e in state.knowledge.values()]
    first = {e.id for e in pool if base_relevant(e)}

    def hop_links(e):
        # relevance hops follow typed relationship links only; supersedes
        # edges are history, not relevance (superseded entries stay out)
        return {str(l.get("target")) for l in e.links
                if l.get("type") != "supersedes"}

    linked_from_first = set()
    for e in pool:
        if e.id in first:
            linked_from_first |= hop_links(e)
    keep = set(first)
    for e in pool:
        if e.id in keep:
            continue
        targets = hop_links(e)
        if targets & first or e.id in linked_from_first:
            keep.add(e.id)
    entries = [e for e in pool if e.id in keep]
    by = lambda kind: knowledge.order_desc(
        [e for e in entries if e.kind == kind])

    # ---- mandatory -----------------------------------------------------
    if ticket_id:
        t = state.tickets.get(ticket_id)
        if t is None:
            raise ValueError(f"no ticket {ticket_id!r}")
        c = t.contract
        text = (f"[contract] ticket {t.id} rev {t.contract_rev} "
                f"digest {t.contract_digest[:12]}\n"
                f"question: {c.get('question', '')}\n"
                f"acceptance: {c.get('acceptance', '')}")
        b.add_mandatory(_item("mandatory:contract", t_as_entry(t), text,
                              ident=f"ticket:{t.id}"))
    if objective_id and objectives:
        for o in objectives:
            if o.id == objective_id:
                text = f"[objective] {o.id}: {o.title}"
                if o.acceptance:
                    text += "\nacceptance: " + "; ".join(str(x)
                                                         for x in o.acceptance)
                b.add_mandatory(_item("mandatory:objective", o_as_entry(o),
                                      text, ident=f"objective:{o.id}"))
    if view == "project" and objectives:
        for o in objectives:
            text = f"[objective] {o.id}: {o.title}"
            b.add_mandatory(_item("mandatory:objective", o_as_entry(o), text,
                                  ident=f"objective:{o.id}"))

    for e in by("constraint"):
        if e.lifecycle == "active":
            b.add_mandatory(_item("mandatory:constraint", e, _entry_text(e)))
    for e in by("decision"):
        if e.standing == "accepted" and e.lifecycle == "active":
            b.add_mandatory(_item("mandatory:decision", e, _entry_text(e)))

    # ownership and lease state for in-scope active tickets
    for tid in sorted(tickets):
        t = state.tickets.get(tid)
        if t is None or t.status not in ("implementing", "review_ready",
                                         "approval_ready", "merge_ready",
                                         "merging"):
            continue
        if t.leased_to:
            text = (f"[ownership] ticket {tid} status {t.status} leased to "
                    f"{t.leased_to} (epoch {t.lease_epoch}, deadline "
                    f"{t.lease_deadline or 'n/a'})")
        else:
            text = f"[ownership] ticket {tid} status {t.status}, unleased"
        b.add_mandatory(_item("mandatory:ownership", t_as_entry(t), text,
                              ident=f"ownership:{tid}"))
        # unaddressed review rejection bound to the current revision
        rejected = sorted(model.rejected_revisions(t))
        if rejected and t.status in ("implementing", "review_ready"):
            text = (f"[required-fact] ticket {tid} carries rejected "
                    f"revision(s): {', '.join(r[:12] for r in rejected)}; "
                    "the next actor must address them")
            b.add_mandatory(_item("mandatory:required-fact", t_as_entry(t),
                                  text, ident=f"rejections:{tid}"))

    # essential continuation: latest checkpoint + latest note per in-scope
    # active ticket (and per session for unticketed anchors)
    cont_keys = set(tickets)
    if session_id:
        cont_keys.add(session_id)
    if view == "caller" and not tickets and not session_id:
        cont_keys = {a for a in anchor_entries}
    for key in sorted(cont_keys):
        notes = knowledge.order_desc(
            [e for e in entries if e.kind == "session_note"
             and (e.ticket == key or e.session == key)])
        ckpts = knowledge.order_desc(
            [e for e in entries if e.kind == "checkpoint"
             and (e.ticket == key or e.session == key)])
        if ckpts:
            b.add_mandatory(_item("mandatory:checkpoint", ckpts[0],
                                  _checkpoint_text(ckpts[0])))
        if notes:
            b.add_mandatory(_item("mandatory:note", notes[0],
                                  _entry_text(notes[0])))

    # open questions in scope
    for e in by("question"):
        if knowledge.question_is_open(state, e):
            b.add_mandatory(_item("mandatory:open-question", e,
                                  _entry_text(e)))

    # ---- optional, ranked (context-reconstruction §3) -------------------
    # §5: reconstruction includes asserted entries but ranks them below
    # accepted ones and always shows their standing.
    findings = [e for e in by("finding")
                if e.standing in ("accepted", "asserted")]
    findings.sort(key=lambda e: 0 if e.standing == "accepted" else 1)
    for e in findings:
        b.add_optional(_item("optional:findings", e, _entry_text(e)))
    neg = by("negative_result")
    for e in neg:
        m = knowledge.conditions_match(e.conditions, values)
        if m == "match":
            b.add_optional(_item("optional:negative-matching", e,
                                 _entry_text(e)))
    # recommended actions: asserted decisions are context, not policy;
    # only accepted decisions are mandatory (§3 mandatory list)
    for e in by("decision"):
        if e.standing == "asserted":
            b.add_optional(_item("optional:recommended-decisions", e,
                                 _entry_text(e)))
    hyp = [e for e in by("hypothesis")
           if e.standing in ("accepted", "asserted")]
    hyp.sort(key=lambda e: 0 if e.standing == "accepted" else 1)
    for e in hyp:
        b.add_optional(_item("optional:hypotheses", e, _entry_text(e)))
    for e in by("question"):
        if not knowledge.question_is_open(state, e):
            b.add_optional(_item("optional:resolved-questions", e,
                                 _entry_text(e)))
    for e in neg:
        m = knowledge.conditions_match(e.conditions, values)
        if m in ("differ", "unknown"):
            b.add_optional(_item("optional:negative-flagged", e,
                                 _entry_text(e),
                                 flags={f"conditions-{m}"}))
    # older session notes: keep last N per ticket/session key
    notes_all = by("session_note")
    per_key = {}
    for e in notes_all:
        key = e.ticket or e.session
        per_key.setdefault(key, []).append(e)
    for key in sorted(per_key):
        for e in per_key[key][1:notes_per_ticket]:
            b.add_optional(_item("optional:older-notes", e, _entry_text(e)))
    for e in knowledge.order_desc([x for x in entries
                                   if x.standing == "disputed"]):
        b.add_optional(_item("optional:disputed", e, _entry_text(e)))
    if include_superseded:
        added = ({i["id"] for i in b.items}
                 | {o["id"] for o in b.omitted_optional})
        for e in knowledge.order_desc([x for x in entries
                                       if x.standing == "refuted"
                                       or x.lifecycle == "superseded"]):
            if e.id not in added:
                b.add_optional(_item("optional:history", e, _entry_text(e)))

    incomplete = bool(b.mandatory_omitted)
    out = {
        "view": view,
        "budget": int(budget),
        "estimated_tokens": b.spent,
        "items": b.items,
        "omitted_optional": b.omitted_optional,
        "remainder_hint": (
            f"{len(b.omitted_optional)} optional entries omitted; retrieve "
            "with `codic knowledge query ...`"
            if b.omitted_optional else ""),
        "incomplete_context": incomplete,
        "mandatory_omitted": b.mandatory_omitted,
        "mandatory_tokens": sum(m["tokens"] for m in b.mandatory_omitted),
    }
    return out


def _checkpoint_text(e) -> str:
    lines = [f"[checkpoint/{e.standing}] {e.id} session {e.session}"]
    if e.sha:
        lines.append(f"sha: {e.sha}")
    if e.artifacts:
        lines.append("artifacts: " + ", ".join(e.artifacts))
    lines.append(e.body)
    if e.verified:
        v = e.verified
        lines.append(f"verified: {'ok' if v.get('ok') else 'MISSING'} "
                     f"by {v.get('by')} at {v.get('at')}"
                     + (f" ({v.get('reason')})" if v.get("reason") else ""))
    else:
        lines.append("verified: not yet")
    lines.append(f"recorded by {(e.asserted_by or {}).get('id', '?')} "
                 f"at {e.created_at}")
    return "\n".join(lines)


def t_as_entry(t):
    """Adapter so tickets can flow through _item() metadata fields."""
    class _T:
        id = f"ticket:{t.id}"
        kind = "ticket"
        standing = ""
        scope = f"ticket:{t.id}"
    return _T()


def o_as_entry(o):
    class _O:
        id = f"objective:{o.id}"
        kind = "objective"
        standing = ""
        scope = f"objective:{o.id}"
    return _O()
