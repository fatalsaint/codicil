"""codic.preconditions — the deliberately limited declarative evaluator.

Design contract: docs/design/policy-authority.md §4. Projects declare
workflow requirements as typed preconditions; Core evaluates them
mechanically at transition time. Conjunction only. No disjunction, no
nesting, no arithmetic, no string expressions, no callbacks, no
project-defined predicates, no execution semantics. The predicate allowlist
is fixed in Core code; adding a predicate is a Core release decision with an
ADR.

Modes (policy [preconditions] mode):
  v2-compat  the built-in compatibility profile: the V2 hardcoded gates
             apply unchanged (default; preserves existing behavior).
  declared   Core enforces ONLY the declared preconditions below plus
             generic state integrity (fencing, digests, transaction
             validity, authority). Zero declared rules means the
             transition imposes nothing beyond integrity.
"""
from __future__ import annotations

MODES = ("v2-compat", "declared")

TRANSITIONS = ("claim", "submit", "review", "approve", "done")

BOUND_MODES = ("current_revision", "current_contract", "current_evidence_pair",
               "any")

# v1 predicate allowlist (policy-authority.md §4). Args are typed scalars,
# enums, or lists of enums - validated here, never interpreted further.
PREDICATES = {
    "verdict_recorded": {"kind": str, "decision": str, "bound": str,
                         "independent": bool},
    "attestation_recorded": {"attestation_kind": str, "subject": str,
                             "bound": str},
    "qualification_recorded": {"outcomes": list, "bound": str},
    "integration_recorded": {"target": str},
    "check_passed": {"name": str, "bound": str},
    "scope_check_passed": {"bound": str},
    "evidence_bound": {"digest": str},
    "no_open_question": {"blocking_only": bool},
    "checkpoint_present": {"within_attempt": bool},
}

# The V2 compatibility profile, recorded as declarations for audit and
# diffing. Enforcement in v2-compat mode runs the existing V2 code paths;
# this table documents what those paths amount to, and is what a project
# copies to keep V2 behavior while moving to declared mode.
V2_COMPAT_DECLARATIONS = [
    {"transition": "claim", "predicate": "qualification_recorded",
     "outcomes": ["qualified", "self_sufficient"], "bound": "current_contract"},
    {"transition": "done", "predicate": "verdict_recorded", "kind": "review",
     "decision": "accept", "bound": "current_revision", "independent": True},
    {"transition": "done", "predicate": "verdict_recorded", "kind": "approval",
     "decision": "accept", "bound": "current_revision", "independent": True},
    {"transition": "done", "predicate": "scope_check_passed",
     "bound": "current_revision"},
    {"transition": "done", "predicate": "integration_recorded",
     "target": "main"},
]


class PreconditionError(Exception):
    pass


def parse_rules(raw_rules) -> list:
    """Validate [[preconditions.rule]] entries from policy.toml.

    Grammar: each rule is {transition, predicate, ...typed args}. Anything
    outside the grammar is refused at policy load, not at evaluation.
    """
    if raw_rules is None:
        return []
    if not isinstance(raw_rules, list):
        raise PreconditionError("[preconditions] rule must be a list of tables")
    rules = []
    for r in raw_rules:
        if not isinstance(r, dict):
            raise PreconditionError("each precondition rule must be a table")
        if "any" in r or "or" in r or "all" in r or "not" in r:
            raise PreconditionError(
                "preconditions are conjunction only: no or/any/all/not")
        tr = str(r.get("transition", ""))
        if tr not in TRANSITIONS:
            raise PreconditionError(
                f"precondition transition {tr!r} not in {TRANSITIONS}")
        pred = str(r.get("predicate", ""))
        if pred not in PREDICATES:
            raise PreconditionError(
                f"predicate {pred!r} not in the Core allowlist "
                f"({sorted(PREDICATES)}); projects select, never invent")
        spec = PREDICATES[pred]
        rule = {"transition": tr, "predicate": pred}
        for key, typ in spec.items():
            if key not in r:
                continue
            val = r[key]
            if typ is list:
                if not isinstance(val, list) or not all(
                        isinstance(x, str) and x.strip() for x in val):
                    raise PreconditionError(
                        f"{pred}.{key} must be a list of strings")
                rule[key] = [str(x) for x in val]
            elif typ is bool:
                if not isinstance(val, bool):
                    raise PreconditionError(f"{pred}.{key} must be a boolean")
                rule[key] = val
            else:
                if not isinstance(val, str) or not val.strip():
                    raise PreconditionError(f"{pred}.{key} must be a string")
                rule[key] = val
            if key == "bound" and rule[key] not in BOUND_MODES:
                raise PreconditionError(
                    f"{pred}.bound must be one of {BOUND_MODES}")
        extra = [k for k in r if k not in ("transition", "predicate") and
                 k not in spec]
        if extra:
            raise PreconditionError(f"{pred} got unknown args {extra}")
        rules.append(rule)
    return rules


# -- fact access ----------------------------------------------------------

def _facts(state, ftype):
    """Facts of a type, minus those a policy.revoke marked ineligible.
    Revocation never edits facts; it only excludes them going forward."""
    out = []
    for f in state.facts.values():
        if f.get("type") != ftype:
            continue
        revoked = False
        for r in state.revocations:
            sc = str(r.get("scope", "")).split(":")
            if sc[0] != ftype:
                continue
            if len(sc) > 1 and f.get("kind") != sc[1]:
                continue
            if int(f.get("seq", 0)) < int(r.get("seq", 0)):
                revoked = True
        if not revoked:
            out.append(f)
    return out


def _bound_ok(state, t, fact, bound) -> bool:
    """Revision binding per docs/design/revision-binding.md: a fact counts
    only if it is bound to what is current now."""
    if bound == "any":
        return True
    fb = fact.get("bound", {})
    if bound == "current_contract":
        return fb.get("contract_digest") == t.contract_digest
    if bound == "current_revision":
        return (fb.get("contract_digest") == t.contract_digest
                and fb.get("commit") == (t.commit or fb.get("commit")))
    if bound == "current_evidence_pair":
        return (fb.get("commit") == (t.commit or "")
                and fb.get("evidence") == (t.evidence or ""))
    return False


def _stale_note(stale: int) -> str:
    """Audit per revision-binding.md §5: a refusal names how many matching
    facts it refused as stale-bound, so 'why was this refused' is
    answerable from the journal alone."""
    return (f" ({stale} matching fact(s) refused as stale-bound)"
            if stale else "")


def _impl_identity(t) -> str:
    return str(t.impl_worker or t.leased_to or "")


def _eval(state, t, rule) -> tuple[bool, str]:
    p = rule["predicate"]
    if p == "verdict_recorded":
        kind = rule.get("kind")
        dec = rule.get("decision")
        bound = rule.get("bound", "any")
        stale = 0
        for f in _facts(state, "verdict"):
            if kind and f.get("kind") != kind:
                continue
            if dec and f.get("decision") != dec:
                continue
            if rule.get("independent") and \
                    f.get("by", "") == _impl_identity(t):
                continue
            if not _bound_ok(state, t, f, bound):
                stale += 1
                continue
            return True, ""
        return False, (f"no verdict fact kind={kind} decision={dec} "
                       f"bound={bound}"
                       + (" independent" if rule.get("independent") else "")
                       + _stale_note(stale))
    if p == "attestation_recorded":
        stale = 0
        for f in _facts(state, "attestation"):
            if rule.get("attestation_kind") and \
                    f.get("attestation_kind") != rule["attestation_kind"]:
                continue
            if rule.get("subject") and f.get("subject") != rule["subject"]:
                continue
            if not _bound_ok(state, t, f, rule.get("bound", "any")):
                stale += 1
                continue
            return True, ""
        return False, (f"no attestation {rule.get('attestation_kind')}"
                       + _stale_note(stale))
    if p == "qualification_recorded":
        outcomes = rule.get("outcomes")
        q = t.qualification or {}
        if q.get("outcome") and (not outcomes or q["outcome"] in outcomes) \
                and q.get("contract_digest", q.get("digest")) == \
                t.contract_digest:
            return True, ""
        if t.qual_override:
            return True, ""
        return False, f"no qualification fact with outcomes {outcomes}"
    if p == "integration_recorded":
        target = rule.get("target")
        # Current target commit, if Fleet recorded one: the newest target
        # fact for the named branch (facts fold in journal order). Core
        # never touches git; target freshness is a recorded fact.
        cur = None
        if target:
            for f in _facts(state, "target"):
                if f.get("name") == target:
                    cur = f.get("commit")
        stale = 0
        for f in _facts(state, "integration"):
            if target and f.get("target") != target:
                continue
            if cur is not None and f.get("target_commit") != cur:
                stale += 1     # bound to a superseded target commit
                continue
            if f.get("commit") == (t.commit or f.get("commit")):
                return True, ""
        # a V2-style completed integration also satisfies the declaration
        if t.status == "done" and t.merge_commit:
            return True, ""
        note = f"no integration fact target={target}"
        if cur is not None:
            note += f" bound to current target {str(cur)[:12]}"
        if stale:
            note += (f" ({stale} integration fact(s) refused: bound to a "
                     f"stale target)")
        return False, note
    if p == "check_passed":
        stale = 0
        for f in _facts(state, "check"):
            if f.get("name") == rule.get("name") and f.get("result") == "pass":
                if not _bound_ok(state, t, f, rule.get("bound", "any")):
                    stale += 1
                    continue
                return True, ""
        return False, (f"no passed check {rule.get('name')}"
                       + _stale_note(stale))
    if p == "scope_check_passed":
        stale = 0
        for f in _facts(state, "scope_check"):
            if f.get("result") == "pass":
                if not _bound_ok(state, t, f, rule.get("bound", "any")):
                    stale += 1
                    continue
                return True, ""
        return False, "no passed scope check" + _stale_note(stale)
    if p == "evidence_bound":
        if t.evidence and (not rule.get("digest") or
                           rule["digest"] in str(t.evidence)):
            return True, ""
        return False, "no bound evidence"
    if p == "no_open_question":
        from . import knowledge as kmod
        scope = f"ticket:{t.id}"
        for e in state.knowledge.values():
            if e.kind != "question" or e.lifecycle != "active":
                continue
            if e.scope not in (scope, "project"):
                continue
            if not kmod.question_is_open(state, e):
                continue
            if rule.get("blocking_only") and not any(
                    l.get("type") == "blocks" and l.get("target") == t.id
                    for l in e.links):
                continue
            return False, f"open question {e.id}"
        return True, ""
    if p == "checkpoint_present":
        for e in state.knowledge.values():
            if e.kind == "checkpoint" and e.lifecycle == "active" and \
                    e.ticket == t.id:
                if not rule.get("within_attempt") or \
                        e.lease_epoch == t.lease_epoch:
                    return True, ""
        return False, "no checkpoint for this attempt"
    return False, f"unknown predicate {p}"      # unreachable via parse


def evaluate(state, t, transition, rules) -> tuple[bool, list]:
    """AND over declared rules for this transition. Fail closed: every
    unmet rule is named. Returns (ok, refusals)."""
    refusals = []
    for rule in rules:
        if rule["transition"] != transition:
            continue
        ok, why = _eval(state, t, rule)
        if not ok:
            # an audited maintainer override naming this predicate, bound to
            # the current contract, bypasses this one transition
            if any(f["type"] == "override" and f.get("ticket") == t.id
                   and f.get("precondition") == rule["predicate"]
                   and (f.get("bound") or {}).get("contract_digest")
                   == t.contract_digest
                   for f in state.facts.values()):
                continue
            refusals.append(f"{rule['predicate']}: {why}")
    return (not refusals), refusals
