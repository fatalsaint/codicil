# Design: project policy and authority model (Phase 2)

Status: design deliverable, implemented on `phase5-policy-lifecycle` (validation green; see `docs/validation/PRE-CUTOVER-ACCEPTANCE.md`).
Depends on: ADR 0001. Companion: `revision-binding.md`, `knowledge-model.md`.

## 1. Scope

This document defines: the policy document and its identity; the authority
model; the deliberately limited precondition evaluator; and how policy changes
audit and propagate. It is the mechanism by which Ninox's workflow requirements
survive as project policy after hardcoded methodology leaves Core.

## 2. Policy document, identity, and audit

- Policy lives in version-controlled files (`policy.toml` plus declared
  precondition files). Policy identity is (revision, digest). Applying policy is
  a journaled Core transaction: actor, reason, old revision, new revision,
  digest. History is queryable (`codic policy history`).
- Claims and transitions pin the policy revision in effect at their time.
  Evaluation at a transition uses the current policy revision; recorded facts
  keep the revision they were recorded under (provenance, not eligibility).
- Revocation is a separate journaled authority act (`policy.revoke scope
  reason`) that marks named fact classes ineligible going forward. Revocation
  never edits facts.

## 3. Authority model

- Policy declares named grants: actor or role → verb set. Privileged verbs
  default deny. Baseline verb set (extending it is a Core release decision):

  `ticket.add`, `ticket.amend`, `claim`, `submit`, `verdict.record` (grants
  restricted to explicitly permitted verdict kinds, e.g. review, approval,
  qualification), `integration.record`, `execution.report`,
  `scope_check.record`, `attestation.record`, `knowledge.validate`,
  `knowledge.supersede`, `knowledge.dispute`, `decision.resolve`,
  `policy.apply`, `policy.revoke`, `authority.delegate`, `override.record`.

- Grants are scoped: `verdict.record` is one verb whose grants name permitted
  verdict kinds, rather than one verb per engineering stage. Consequential
  operations keep distinct permissions: `policy.apply`, `authority.delegate`,
  `knowledge.validate`, `knowledge.supersede`, `ticket.amend`. Unknown or
  unauthorized verdict kinds fail closed when used to satisfy governing
  requirements.
- `resource.exec` and `budget.record` are Fleet-internal verbs, not Core
  verbs (ADR 0001 Amendment A.3). Fleet records operational facts through
  `execution.report`-class verbs; Core holds the durable ledger but acquires
  no monetary or device-specific semantics.

- Agents hold role-scoped grants (implementer, reviewer, approver, architect,
  integrator, fleet-runner). Maintainer holds `policy.*`, `override.record`,
  and `decision.resolve`.
- Self-certification prevention, enforced as state integrity (not engineering
  judgment):
  - An actor may not record a `verdict.record` or `approve.record` fact on a
    ticket whose current lease they hold (identity check against ownership
    state).
  - No actor may record facts that modify policy or preconditions; only
    `policy.apply` (maintainer) does, and it cannot be self-granted: the grant
    table itself is only changed through `policy.apply`.
  - Overrides (`override.record`) require maintainer authority, name the
    precondition bypassed, carry a reason, and are journaled; they bypass a
    single transition, never rewrite requirements or facts.
  - Session rotation cannot bypass authorship or independence: authorship
    binds to agent identity across rotated sessions, not to a session id. A
    rotated implementer session is still the implementer for separation-of-
    duty checks, and a verdict recorded by any session of the implementer's
    agent identity fails the `independent` check.

## 4. Precondition evaluator (deliberately limited)

Projects declare workflow requirements as typed preconditions evaluated
mechanically by Core at transition time.

**Grammar (closed):**

```
precondition := { transition, predicate, args }
requirements(ticket-class, transition) := AND of declared preconditions
```

Conjunction only. No disjunction, no nesting, no arithmetic, no string
expressions, no callbacks, no project-defined predicates, no execution
semantics of any kind. `args` are typed scalars, enums, or lists of enums.

**Predicate allowlist (v1, fixed in Core code):**

| Predicate | Args | Meaning |
|---|---|---|
| `verdict_recorded` | kind, decision, bound, independent? | A verdict fact of `kind` with `decision`, bound per `bound`, recorded with valid authority; `independent` requires the recording actor's identity to differ from the ticket's implementer identity (separation of duty). Model-level independence is NOT evaluated here: Core is model-agnostic (ADR 0001 A.1) |
| `attestation_recorded` | attestation_kind, subject, bound | A trusted attestation fact of `attestation_kind` about `subject`, bound per `bound`. This is how model-family independence and other externally verified properties enter Core: Fleet produces a revision-bound attestation (using project-configured model relationships and permitted review pairings), Core evaluates only "does an authorized, correctly bound attestation exist" |
| `qualification_recorded` | outcomes, bound | A qualification fact with outcome in `outcomes`, bound per `bound` |
| `integration_recorded` | target | An integration fact naming `target` |
| `check_passed` | name, bound | A recorded check/gate result `name` = pass |
| `scope_check_passed` | bound | A recorded changed-path scope check = pass |
| `evidence_bound` | digest? | Evidence present, optionally the exact digest |
| `no_open_question` | blocking_only | No open blocking questions in scope |
| `checkpoint_present` | within_attempt | A checkpoint exists for the current attempt |

`bound ∈ {current_revision, current_contract, current_evidence_pair, any}`
with eligibility defined by `revision-binding.md`. Adding a predicate is a Core
release decision with an ADR; projects select and configure, never invent.

**Evaluation rules:**

- Fail closed: an unresolvable predicate (missing binding data, revoked fact,
  unknown authority) refuses the transition with a named reason.
- Every refusal and every pass is journaled with the policy revision used.
- With no preconditions declared for a transition, the transition imposes
  nothing beyond generic state integrity.

**Explicit non-goals:** the evaluator will never gain expressions, scripting,
external calls, timers, scheduling, or engineering-content interpretation. It
answers one question: do the authorized, revision-bound facts a project
declared exist for this transition, yes or no.

## 5. Policy change semantics

- Prospective by default: a new policy revision changes evaluation of future
  transitions only. Existing recorded facts are untouched.
- Contract amendment is not a policy change; it is a contract revision and
  invalidates bound facts per `revision-binding.md`.
- When a maintainer needs a policy change to disqualify existing facts (for
  example, a tightened review requirement that must void pending approvals),
  the mechanism is `policy.revoke` with an explicit scope, not retroactive
  evaluation. Revocations are audited and visible in `codic doctor`.
- Agents cannot weaken their own requirements: `policy.apply`, `policy.revoke`,
  and precondition edits are outside every agent role's verb set.

## 6. Ninox mapping (verification target)

Today's hardcoded pipeline must be reproducible as declarations:

```
implementing claim : qualification_recorded(outcomes=[qualified, self_sufficient], bound=current_contract)
done (impl class)  : verdict_recorded(kind=review, decision=accept, bound=current_revision, independent=true)
                     AND verdict_recorded(kind=approval, decision=accept, bound=current_revision, independent=true)
                     AND scope_check_passed(bound=current_revision)
                     AND integration_recorded(target=main)
```

plus the #252 evidence-rebind behavior expressed via
`bound=current_evidence_pair`. Acceptance criterion: the Ninox policy pack
reproduces every current gate's observable accept/refuse behavior (tested in
the validation program).

## 7. Open questions: resolved by ADR 0001 Amendment A

1. Independence comparison (resolved A.1): Core compares actor identity only
   (separation of duty). Model-family independence is a Fleet-produced,
   revision-bound attestation evaluated via `attestation_recorded`; family
   maps and permitted pairings are project configuration, never kernel model
   knowledge.
2. Verb granularity (resolved A.2): generic `verdict.record` with kind-scoped
   grants; consequential operations keep distinct verbs.
3. `resource.exec` / `budget.record` (resolved A.3): Fleet-internal; Core
   holds only the durable ledger and coordination state.
