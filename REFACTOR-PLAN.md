# Codicil refactor plan: Core/Fleet boundaries and the continuity mission

Status: revised 2026-12-15 after maintainer conditional approval. Phase 1 and
Phase 2 design deliverables are delivered under `docs/design/`; implementation
of Phases 3-8 is complete on `phase5-policy-lifecycle` (validation green; see
`docs/validation/PRE-CUTOVER-ACCEPTANCE.md`). Destructive changes and live-state
migration remain not authorized. This plan is the index and sequencing document;
the detailed designs are the review objects.
Supersedes: the 2026-12-14 draft (rejected) and the 2026-12-15 first revision.
Authority: `docs/adr/0001-core-fleet-boundaries-and-continuity-mission.md`.

## 0. Design deliverables (review objects)

| Deliverable | Document |
|---|---|
| Continuity and knowledge model | `docs/design/knowledge-model.md` |
| Context reconstruction and budget specification | `docs/design/context-reconstruction.md` |
| Core/Fleet public interface and dependency contract | `docs/design/core-fleet-interface.md` |
| Project-policy and authority model (incl. precondition evaluator limits) | `docs/design/policy-authority.md` |
| Revision-binding and invalidation semantics | `docs/design/revision-binding.md` |
| Migration, rollback, and validation strategy | `docs/design/migration-validation.md` |
| Phased implementation proposal with behavioral acceptance criteria | `docs/design/implementation-phases.md` |

## 0.1 What changed from the 2026-12-14 draft

The draft diagnosis (drift, prescription, Ninox ops welded into the kernel,
issue-number scar tissue) stands. The draft's target architecture was rejected
for four reasons and this revision corrects each:

1. It redefined Codicil as passive record-keeping. Corrected: Codicil remains a
   coordination system that sustains autonomous development; execution moves to
   Fleet, it does not disappear.
2. It treated out-of-Core modules as deletion candidates. Corrected: nothing
   working is deleted; everything is relocated to Fleet or to project policy.
3. It deferred context continuity to a late phase. Corrected: the continuity and
   knowledge model is designed first and is the plan's center of gravity.
4. It used line counts and test counts as acceptance criteria. Corrected:
   acceptance is behavioral and architectural; no size targets are used.

## 1. Product mission

Codicil is a lightweight, project-agnostic coordination and continuity system
for AI-assisted software development. It preserves objectives, decisions,
knowledge, work state, and engineering context across agents and sessions
without prescribing how engineering is performed.

The distinction that organizes everything below is between **engineering**,
**coordination**, and **execution**:

- Engineering methodology, technical acceptance criteria, and domain operations
  belong to the project.
- Coordination, durable state, ownership, and context continuity belong to
  Codicil Core.
- Scheduling, launching, rotation, supervision, and budgets belong to Codicil
  Fleet, an optional layer that consumes Core.

## 2. Architectural invariants

These are established before any module moves. Each is mechanically checkable or
testable.

- **I1 Execution boundary.** Core never launches a process, selects a model,
  opens a harness connection, or performs git writes. Core is deterministic
  state, evaluation, and queries.
- **I2 Dependency direction.** Fleet imports Core; Core never imports Fleet,
  Herdr, or any harness. Enforced by an import-lint test in CI, not a framework.
- **I3 Journal authority.** The event journal remains the single authority.
  Schema changes are versioned and additive where possible; committed events
  are never rewritten; deterministic replay, idempotent op ids, single-writer
  locking, and fail-closed validation are preserved unchanged.
- **I4 Integrity facts.** Contract and evidence digests and their binding to
  revisions are immutable facts. Provenance (actor, session, op id, time) is
  preserved on every entry.
- **I5 Enforcement split.** Core enforces state integrity, authority,
  ownership and lease fencing, evidence integrity, and transaction validity.
  Core never judges engineering correctness. Project workflow requirements are
  declarative, typed preconditions evaluated mechanically by Core; absent
  declarations impose nothing.
- **I6 Continuity first.** Context reconstruction is scoped, deterministic,
  provenance-aware, supersession-aware, and token-budget aware. It selects and
  rotates; it never accumulates.
- **I7 Autonomy preserved.** Every currently automated Ninox workflow remains
  automated after the split. The refactor adds no manual step to any existing
  autonomous path.
- **I8 No new infrastructure.** No database, no message broker, no plugin
  framework, no distributed components. Same repo, two packages.
- **I9 Live-state safety.** No semantic change reaches live Ninox state until
  the full validation gate in `docs/design/migration-validation.md` §1 has
  passed and the maintainer has approved the validation report. Cutover is
  quiesced with writer fencing and consistent snapshots; rollback has two
  regimes (pre-production restore; post-production archive-and-replay-forward
  preserving post-migration events). The V2 baseline is a pinned, checksummed
  deployment artifact with its configuration, not a bare Git tag.
- **I10 Replaceability and disposable agents.** No individual agent, model,
  session, harness, or Fleet process is authoritative for project knowledge or
  work state. All durable coordination state resides in Core. Any execution
  component may be terminated, replaced, or restarted without losing accepted
  knowledge, ownership integrity, or the ability to reconstruct actionable
  project context.
- **I11 Architectural restraint.** No new frameworks, databases, message
  brokers, distributed components, generalized workflow engines, or
  unnecessary abstractions. The knowledge model stays simple typed records with
  explicit relationships, not an ontology. Context reconstruction stays
  deterministic selection with bounded queries, not an AI-dependent retrieval
  system.

## 3. Boundaries and packaging

### 3.1 Codicil Core (`lib/codic/`)

Durable state, project knowledge, and coordination:

- Event journal, reducer, projections, durability primitives (`fs`, `journal`,
  `events`, `model`, `projections`, `paths`).
- Tickets, contracts, dependency DAG, eligibility and ranking (`contracts`,
  `eligibility`, ticket/claim/lease logic in `controller`).
- The knowledge model (§4): objectives, constraints, decisions, findings,
  hypotheses, negative results, unresolved questions, evidence, supersession,
  session notes, checkpoints.
- Authority and policy evaluation, including project-declared transition
  preconditions (§6) (`policy`, `laws`, precondition evaluator).
- Ownership and coordination: leases, fencing epochs, generic reservation
  ledger (reserve/release/drain/quarantine as recorded coordination state).
- Evidence integrity (`evidence`).
- Context reconstruction (§5) and the read surface: board, status, blockers,
  decisions, doctor, events, context.
- Proposal validation (deps exist, acyclic, scope conflicts) and derived
  exhaustion state ("objectives unmet, nothing claimable, nothing active").
  Core records that planning is needed; Fleet decides to act on it.

Core operates with zero harness, zero Fleet, zero Herdr dependency. A project
that only wants continuity and coordination uses Core alone.

### 3.2 Codicil Fleet (`lib/codic_fleet/`)

Optional execution and unattended operation, consuming Core through its public
API and CLI only:

- Runner/scheduling loop, dispatch, session rotation and replacement, idle and
  protocol handling (`runner`).
- Agent drivers and harness backends (`agent_worker`, `backend`, `harness`,
  `mock_worker`), Herdr integration.
- External-action intents and reconciliation (`intents`, `reconciler`),
  worktree provisioning and changed-path scanning as an execution service
  (`worktree`), git integration execution (`merge` execution half).
- Concurrency and capacity, model selection, provider/quota state (`capacity`).
- Monetary budgets and cost accounting (`budgets`, `costing`).
- Device/resource execution: supervisor hooks, drain/restore, handoff signing,
  query socket (`supervisor`, `resources` execution phases, `handoff`,
  `serve`/`query`, `deploy/`).
- Loop guards and operational resilience (consecutive-failure ledger,
  variant probes, stage guards) (`attloop`, runner guards).
- Planner/architect/reviewer/approver/integrator dispatch: Fleet launches the
  agents; Core records their outputs as facts.

### 3.3 Project policies and integrations (`policies/`, project `.codic/`)

Declarative data and hook scripts, versioned with the consuming project (with
an in-repo reference pack for Ninox):

- Workflow requirements as transition preconditions (§6): Ninox's review,
  approval, qualification, and merge gates become declared preconditions,
  behaviorally equivalent to today's hardcoded stages.
- Engineering standards as law prose.
- Role prompt content (today's `codicil-v2/skills/`).
- Domain operations: Ninox GPU window hooks, build-cache policy (`cache_gc`
  relocates here as a Ninox integration hook), cost-class rules, remote
  fixture host conventions (`attachments` semantics become a project evidence
  convention executed by Fleet).

### 3.4 Packaging

Same repository, two top-level packages, one distribution initially. The
one-directional import rule (I2) is enforced by a CI check that fails on any
`codic_fleet` import from `codic`, and on any Core import of harness modules.
Whether Fleet later becomes a separate distribution is a packaging decision for
after the split, not part of it.

## 4. Continuity and knowledge model

Full design: `docs/design/knowledge-model.md`. The model separates six
orthogonal axes per entry: kind, record lifecycle (`active | withdrawn |
superseded`), validation standing (`asserted | accepted | disputed | refuted`),
authority and provenance, applicability (scope + typed conditions), and typed
relationships. Recording a finding never establishes authoritative truth by
itself; standing changes require the matching authority. Negative results carry
mandatory applicability conditions so they are never generalized across
architectures, configurations, or revisions. Supersession integrity covers
authorization, cycle prevention, conflicting-correction rejection, and
historical query. Objective advancement is derived from tickets reaching `done`
under their declared preconditions and never requires code integration:
research, investigation, documentation, and architectural decisions are
legitimate completed work.

First-class kinds: objectives, constraints, decisions, findings, hypotheses,
negative results, unresolved questions, evidence (referenced by digest),
session notes, and checkpoints. Session notes (narrative) and operational
checkpoints (work state) are distinct, journaled incrementally during a lease,
and survive abnormal session termination independently of any final note.

## 5. Context reconstruction

Full specification: `docs/design/context-reconstruction.md`. `codic context`
is a pure function of journal state plus arguments, with four views (project,
objective, ticket, caller-defined anchors for unticketed sessions). It
distinguishes **mandatory** context (contract, applicable active constraints,
applicable accepted decisions, ownership and lease state, essential
continuation state, open blocking questions) from **optional** context
(findings, negative results with condition matching, hypotheses, resolved
questions, older session notes), ranked in a fixed priority order.

Mandatory context is never silently omitted: if it exceeds the token budget,
the command returns an explicit `incomplete_context` result with a distinct
exit code, and Fleet must not launch an agent into incomplete mandatory
context. Relevance uses explicit typed knowledge links and applicability
selectors (one hop from anchors), not embeddings or inferred similarity. A
bounded, deterministic `codic knowledge query` retrieves what the bundle
excluded. Anti-accumulation properties (supersession exclusion, resolution
retirement, note rotation, budget bounds, byte-level determinism) are each
individually testable.

## 6. Lifecycle and enforcement boundaries

Generic work state (Core-enforced, minimal):

```text
proposed → active → done
  held (orthogonal flag), blocked (derived), cancelled
```

Contract semantics follow ADR 0001 Amendment B: contracts state intent,
outcomes, constraints, and acceptance criteria; expected file lists are
coordination metadata for conflict detection, not default write restrictions;
strict scope is a project declaration, never a kernel default.

Recorded engineering facts (Core-stored, any authorized actor may record,
bound to ticket + revision + evidence digest): verdicts (review, approval, or
other named kinds), qualification outcomes, integration facts (commit, target),
check and gate results. Today's `review_ready`, `approval_ready`, `merge_ready`,
and `merging` stages become derived views over these facts, not enforced
pipeline stages.

Project-declared transition preconditions: typed predicates from a fixed
allowlist, evaluated mechanically at transition time, fail-closed when
unresolvable, with the closed conjunction grammar and authority rules specified
in `docs/design/policy-authority.md`. Ninox's current pipeline (review →
approval → qualification gate → integration → done) is expressed entirely this
way, with Fleet driving the agents that produce the facts. Revision-binding
eligibility (when a recorded fact still counts against current requirements)
is specified in `docs/design/revision-binding.md`.

Core continues to enforce, unchanged: single-writer transactions, idempotent op
ids, schema validation, lease fencing, evidence/contract digest binding,
authority grants, and reservation exclusivity. What Core stops enforcing:
reviewer model independence, execution profiles and escalation, qualification
as hardcoded behavior, write-scope as a kernel gate (it becomes a Fleet
execution service plus an optional project precondition on integration facts),
and any monetary or capacity rule.

## 7. Autonomous operation

Fleet preserves the full unattended mode: scheduling loop, follow-up work
discovery (Core's exhaustion state plus planning triggers), planner and
architect dispatch, session replacement and rotation, crash reconciliation,
budget enforcement, and continuation without per-task intervention. The Core
contract that makes this possible is exactly what Core keeps: leases and
fencing, checkpoints, derived readiness and exhaustion, proposal validation,
the decisions queue, and idempotent transitions that survive runner restarts.

Acceptance check for I7: replay the Ninox fleet's recorded workflows (implement,
review, approve, qualify, integrate, gate, recover from kill boundaries) against
the split architecture with Fleet, and require identical observable outcomes.

## 8. Core/Fleet interface

Full contract: `docs/design/core-fleet-interface.md`. Before any module moves,
the interface is frozen: the Core public API (transaction groups for tickets,
work coordination, recorded facts, knowledge, policy/authority, reservations,
planning state, plus pure read functions including `context` and
`knowledge_query`), the Fleet consumption contract (in-process Controller or
CLI, named actor identities, no direct state-file writes), the CLI split
(`codic` vs `codic-fleet`), and the CI import lints L1-L4 that mechanically
enforce the one-directional dependency and Core's subprocess-free boundary.
Breaking interface changes require an ADR.

The interface review is a review gate: module dispositions (§8.1 table below)
are finalized only after it passes.

### 8.1 Provisional module dispositions

Provisional, pending the design phases. Every entry is a move, not a deletion.

| Module | Destination | Notes |
|---|---|---|
| fs, journal, events, model, projections, paths, contracts, evidence, eligibility | Core | Retained; model trimmed of methodology fields via replay-compatible mapping |
| controller | Core, trimmed | Execution/methodology methods move to Fleet or become recorded facts; transaction core unchanged |
| cli | Core, split | Fleet verbs move to `codic-fleet` |
| objectives | Core, simplified | Derived advancement stays; gate execution moves, gate results become recorded facts |
| blockers, decisions | Core | Coordination state |
| planning | Core, split | Exhaustion detection and proposal validation stay; dispatch moves to Fleet |
| policy | Core, split | Authority and precondition evaluation stay; monetary budget moves to Fleet |
| laws | Core, simplified | Prose standards plus typed precondition declarations; enforcement machinery becomes the precondition evaluator |
| resources | Split | Reservation ledger stays in Core; drain/restore execution moves to Fleet |
| merge | Split | Integration-fact recording stays; git execution moves to Fleet |
| runner, agent_worker, mock_worker, backend, harness, capacity, reconciler, intents, worktree, supervisor, handoff, budgets, costing, attloop, attachments | Fleet | Relocated as-is where possible |
| deploy/, serve/query socket | Fleet ops | Operational surface |
| codicil-v2/skills/ | Project policy pack | Role prompts are methodology content; Ninox pack preserved |
| cache_gc | Ninox integration | Relocated to the policy/integration area as a hook |
| legacy, migration | tools/ | Preserved; V1 migration tooling stays available |

## 9. Journal compatibility, migration, and rollback

Full specification: `docs/design/migration-validation.md`. Summary of the
binding rules:

- Constraints: historical journal semantics, evidence provenance,
  auditability, and deterministic replay are preserved (I3, I9).
- Additive phases (knowledge event types, recorded-fact events): bump
  `SCHEMA_VERSION`; old readers replay old prefixes; new readers replay all
  history; the pinned V2 artifact stays available through the window.
- Semantic phases (lifecycle separation): the reducer maps historical events
  into the new state model through an explicit, tested mapping table, proven
  by replay-equivalence on a copy of the live Ninox journal.
- Cutover is quiesced: admission stopped, leases drained or fenced, outstanding
  external intents reconciled, a `cutover.fence` event written so the pinned
  V2 binary cannot append afterward, then a consistent checksummed snapshot
  under the single-writer lock. Migration runs on the copy first, live second,
  as an idempotent journaled operation.
- Rollback has two regimes: before production work resumes on V3, restore the
  snapshot and unfence. Afterward, rollback archives the V3-era event stream
  (nothing discarded), restores V2, treats merged commits as ground truth, and
  re-enters unmerged work from archived checkpoints and notes; a later
  re-migration replays the archive idempotently.
- Genesis compaction (`codic compact --genesis`) is deferred until V3 is
  validated and stable. History preservation is the default.

## 10. Revised sequencing

Full phase detail with behavioral acceptance criteria:
`docs/design/implementation-phases.md`. Numbering per ADR 0001 Amendment A.6:
Phases 1-2 were the design deliverables (delivered and approved 2026-12-15);
implementation starts at Phase 3.

- **Phase 0 (closing): mission, invariants, baseline pin.** ADR 0001 (incl.
  Amendment A) plus the design set. The V2 baseline is pinned as a
  reproducible artifact (wheel + sdist + sha256 + config + dependencies +
  Python version) recorded in `docs/validation/MIGRATION-RECORD.md`.
- **Phase 3: Core/Fleet package split, behavior-preserving.** `codic_fleet`
  package, `codic-fleet` entry point, composition shim keeping the `codic`
  surface identical, CI import lints L1-L4. Entangled modules (capacity,
  budgets, resources ledger, attloop) stay as documented seams with named
  removal phases. No journal, lifecycle, policy, or knowledge changes.
- **Phase 4: knowledge model and context reconstruction.** Additive journal
  types, `codic knowledge`, `codic context` with the mandatory/optional
  split, budget, and incomplete-context contract.
- **Phase 5: policy, authority, precondition evaluator.** Policy identity and
  audit, kind-scoped grants, closed-grammar evaluator with
  `attestation_recorded`, launch-issued actor identity tokens; budgets seam
  removal from Core.
- **Phase 6: revision binding and Ninox policy pack.** Binding-aware
  eligibility; Ninox pack reproducing today's gates; capacity seam removal;
  independence via Fleet attestations.
- **Phase 7: lifecycle separation and derived views.** Generic work state,
  derived stage views, historical event mapping; attloop seam removal.
- **Phase 8: validation, docs, and migration authorization.** Two-project
  validation, cutover rehearsal with measured duration, docs rewrite, V2-era
  archive. Production cutover remains a separate maintainer decision; none is
  authorized.

## 11. Validation

Full program: `docs/design/migration-validation.md` §6. The expanded acceptance
program supplements historical replay with: fresh end-to-end execution on a
disposable repo; concurrency and competing-claim storms; crash injection at
every transition boundary including simultaneous agent+Fleet death without
final notes (I10 demonstration); policy-authority tests (no self-grant, no
self-certification, audited overrides); revision-binding tests; context
reconstruction tests (determinism, budget bounds, incomplete-mandatory
refusal); and unattended sustained operation on a supported harness.

Two-project validation is an acceptance requirement:

1. **Ninox (heavy policy, full Fleet).** Replay of recorded workflows per I7
   plus fresh runs under the Ninox policy pack; observable outcomes must match
   the pinned V2 baseline. The Ninox effectiveness audit maps every current
   engineering and operational requirement to a policy-pack declaration or
   Fleet behavior with a passing test; an unmapped requirement blocks
   migration.
2. **An unrelated project (Core-only, then Core+Fleet defaults).** A small
   repository with no Ninox vocabulary: Core alone must provide tickets,
   knowledge, context reconstruction, and coordination; adding Fleet with
   default policy must produce actual unattended autonomous execution on a
   supported harness with zero project-specific code in Core or Fleet.

Behavioral acceptance checks (no size targets): import-lint green;
replay-equivalence report clean on the live journal copy; context determinism
and budget tests pass; Ninox gates enforced solely by declared preconditions
with hardcoded stage enforcement removed; every automated Ninox workflow from
the baseline remains automated (I7 audit).

## 12. Out of scope

- Deleting working functionality (relocation only).
- New infrastructure: database, broker, plugin framework, distributed control
  plane, web dashboard, workflow engine, embeddings or AI-based retrieval.
- Splitting Fleet into a separate repository or distribution (deferred).
- TUI work.
- Genesis compaction until V3 is validated and stable.
- Any modification to live Ninox state before the validation gate in
  `docs/design/migration-validation.md` §1 has passed and the maintainer has
  approved the validation report.
