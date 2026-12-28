# Design: phased implementation proposal with behavioral acceptance criteria

Status: design deliverable, renumbered per ADR 0001 Amendment A.6. Phase 3 is
the first implementation phase. Phases 3-8 are implemented on
`phase5-policy-lifecycle` (validation green; see
`docs/validation/PRE-CUTOVER-ACCEPTANCE.md`); the phase scopes below remain the
authoritative record of what each phase covers. Live-state migration is not
authorized.
Depends on: ADR 0001 and all documents under `docs/design/`.
Acceptance criteria are behavioral. No line counts or test counts are criteria.

Numbering note: Phases 1 and 2 were the design deliverables (knowledge model
design; Core/Fleet interface design), delivered and approved 2026-12-15.
Implementation phases start at 3.

## Phase 0: mission, invariants, and baseline pin (closing)

Deliverables: ADR 0001 (incl. Amendment A), the design set, revised
`REFACTOR-PLAN.md`, and the pinned V2 baseline recorded in
`docs/validation/MIGRATION-RECORD.md`.

Exit criteria:
- Maintainer approval (given 2026-12-15).
- Pinned V2 artifact: wheel + sdist built from the tagged commit, sha256
  recorded, with configuration scaffold identity, dependency set, and Python
  version. The live-fleet policy revision capture is part of the cutover
  rehearsal, not this pin.

## Phase 3: Core/Fleet package split (behavior-preserving)

Scope guardrails (Amendment A.6):
- Strictly behavior-preserving. No lifecycle relaxation, no journal semantic
  changes, no policy replacement, no knowledge-model implementation.
- The full existing test suite and incident regression coverage is preserved;
  regression tests move with their responsibilities and are not discarded
  because their origin was Ninox.
- Modules entangled with Core reducer/controller state (capacity, budgets,
  resources ledger, attloop) remain as documented temporary seams with a named
  removal phase.
- The `codic` CLI surface stays identical via the composition shim
  (`core-fleet-interface.md` §3b).

Build: `lib/codic_fleet/` package containing runner, agent_worker,
mock_worker, backend, harness, reconciler, worktree, supervisor, handoff,
intents, merge, cache_gc, costing, attachments, legacy, migration; `codic-fleet`
entry point; composition shim; CI import lints L1-L4; API-surface test.

Behavioral acceptance:
- Full pre-split test baseline (69 scripts) passes post-split, unchanged.
- Baseline-vs-post-split behavioral comparison on the deterministic pilot demo.
- Journal compatibility: a journal produced pre-split replays identically
  post-split (events, doctor, board byte-compare).
- Core-only validation: with `codic_fleet` absent from the path, `import
  codic` and the Core test subset succeed.
- Lint L1-L4 green in CI.
- No live Ninox state or deployment modified.

## Phase 4: continuity and knowledge model (first implementation of design 1)

Build: knowledge entry schema and events, supersession integrity, standing and
dispute handling, negative-result conditions, session notes vs checkpoints,
`codic knowledge` verbs, `codic context` with mandatory/optional classes,
budget, and the incomplete-context contract, bounded query. Additive journal
change only.

Behavioral acceptance:
- Pre-existing journals replay unchanged.
- Determinism: identical replay yields byte-identical context output.
- Budget: context output bounded as history grows; mandatory overflow returns
  the explicit incomplete result with its exit code.
- Supersession: cycle rejected; conflicting superseder rejected; history query
  complete; superseded/refuted excluded by default.
- Negative results: conditions-differ marking on mismatch.
- Standing: agent-recorded finding stays `asserted`; `accepted` requires the
  grant; disputes keep both entries.
- Objective: a research ticket with no integration fact advances its objective
  when its declared preconditions are met.
- Real-agent validation (guardrail): at least one end-to-end session where a
  real agent works a ticket using only `codic context` for continuity, with
  comparative context-size evidence.

## Phase 5: policy, authority, and precondition evaluator

Build: policy identity/versioning/audit, authority verb table and grants
(kind-scoped `verdict.record`, distinct consequential verbs), the
closed-grammar evaluator with the v1 predicate allowlist including
`attestation_recorded`, revocation, overrides, launch-issued actor identity
tokens, recorded-fact verbs replacing hardcoded stage enforcement paths.
Removal of the budgets seam from Core (budget accounting becomes Fleet).
Contract and scope semantics per ADR 0001 Amendment B: contracts carry intent,
outcomes, constraints, and acceptance criteria; expected file lists become
optional coordination/conflict-detection metadata; write-scope enforcement is
project-declared (default none) via `scope_check` preconditions; overlapping
scopes surface as coordination conflicts, not automatic dependencies. Role
skills are re-derived from established field skillsets per
`docs/design/role-skills.md`.

Behavioral acceptance:
- Policy-authority test set (`migration-validation.md` 6.6) green, including
  impersonation attempts within the documented OS-account trust boundary.
- The evaluator refuses any declaration outside the grammar; no expression,
  callback, or project-defined predicate is expressible.
- With zero declared preconditions, `proposed → active → done` requires no
  verdict, qualification, or integration fact.
- Every refusal names the unmet predicate and the policy revision used.
- Fleet restart preserves consumed budget and outstanding reservations.

## Phase 6: revision binding and Ninox policy pack

Build: binding-aware eligibility evaluation per `revision-binding.md`; author
the Ninox policy pack reproducing today's gates; scope-check and gate
relocation to Fleet recording paths; capacity seam removal (model selection,
pairings, family maps become Fleet/project configuration; independence
attestations replace kernel checks).

Behavioral acceptance:
- Revision-binding test set (6.7) green.
- Ninox effectiveness audit (6.9) complete: every current requirement mapped
  and tested; unmapped requirements block the next phase.
- Equivalence harness: the Ninox pack reproduces the observable accept/refuse
  behavior of the current hardcoded pipeline on recorded scenarios.

## Phase 7: lifecycle separation and derived views

Build: generic work state (`proposed/active/done/held/blocked/cancelled`),
derived stage views over recorded facts, reducer mapping for historical
events, `codic doctor` updates. attloop seam removal (repeated-failure state
becomes a recorded fact).

Behavioral acceptance:
- Replay-equivalence (6.1) green on the live journal copy.
- Fresh execution (6.2) green under the Ninox pack.
- Concurrency (6.3) and crash-injection (6.4, including the I10 kill matrix)
  green.
- No automated Ninox workflow regresses (6.10).

## Phase 8: validation, docs, and migration authorization

Build: two-project validation (6.5), cutover rehearsal on the live copy with
rollback rehearsal and measured duration, validation report, docs rewrite,
V2-era documents archived under `docs/history/`.

Exit criteria: everything in `migration-validation.md` §1 complete and
reviewed. Live migration remains a separate maintainer authorization after
this phase; it is not implied by it.

## Standing constraints across all phases

- I1-I11 from ADR 0001 and the plan hold at every commit, not just at phase
  boundaries.
- No new frameworks, databases, brokers, workflow engines, or generalized
  abstractions; knowledge stays typed records with explicit links; context
  stays deterministic selection with bounded queries.
- Live Ninox state is untouched until the migration gate passes and the
  maintainer authorizes production cutover (none authorized as of this
  document).
- Each phase lands with its acceptance evidence recorded in the repo
  (`docs/validation/` reports), not in commit messages alone.
