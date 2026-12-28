# ADR 0001: Codicil mission, Core/Fleet boundaries, and enforcement split

Status: conditionally approved 2026-12-15; revised same day to incorporate the
review requirements. Implementation is complete on `phase5-policy-lifecycle`
(validation green; see `docs/validation/PRE-CUTOVER-ACCEPTANCE.md`). Live-state
migration remains not authorized; production cutover needs a separate
maintainer decision.
Date: 2026-12-15.
Deciders: maintainer (decision), architect analysis (proposal).
Related: `codicil-v2/SPEC.md` (historical), `REFACTOR-PLAN.md` (execution plan),
`docs/design/` (this ADR's detailed design deliverables),
`docs/history/AUDIT-v2.md` (historical).

## Context

Codicil was created so autonomous engineering agents keep continuity of
objectives, knowledge, and work across sessions. Over the V1 fleet incidents and
the V2 build, the product absorbed Ninox's fleet operations: model selection,
capacity pools, reviewer-family independence, qualification gates, device
windows, spend caps, and build-cache GC became hardcoded behavior of the
generic kernel. `pyproject.toml` describes the product as "a deterministic
control plane for a fleet of coding agents," which is fleet operations, not
continuity coordination.

An initial refactor proposal overcorrected by redefining Codicil as a passive
record-keeping system. That was rejected: lightweight project-agnostic
orchestration that sustains autonomous development across independent sessions
is part of the original purpose, and removing it would regress Codicil into a
manually operated ticket tracker.

The distinction this ADR establishes is between **engineering**, **coordination**,
and **execution**:

- Engineering methodology, technical acceptance criteria, and domain operations
  belong to the project.
- Coordination, durable state, ownership, and context continuity belong to
  Codicil Core.
- Scheduling, agent launching, session rotation, supervision, and budgets belong
  to Codicil Fleet, an optional layer.

## Decision

### 1. Product mission

Codicil is a lightweight, project-agnostic coordination and continuity system
for AI-assisted software development. It preserves objectives, decisions,
knowledge, work state, and engineering context across agents and sessions
without prescribing how engineering is performed.

### 2. Three responsibility domains

**Codicil Core** owns: durable event journal and deterministic replay; tickets,
contracts, and dependency DAG; objectives; the knowledge model (objectives,
constraints, decisions, findings, hypotheses, negative results, unresolved
questions, evidence, superseded knowledge, session notes, checkpoints);
coordination state (leases, ownership, fencing, reservations); authority and
policy evaluation; evidence integrity; context reconstruction; and projections
and queries. Core never launches a process, selects a model, or touches a
harness. Core operates independently of Fleet, Herdr, and any agent harness.

**Codicil Fleet** owns: the scheduling loop, agent launching and session
rotation, harness backends (Herdr and others), external-action reconciliation,
worker concurrency and capacity, monetary budgets and cost accounting, device
and resource execution hooks, detached supervisors, the query socket, and
unattended operation. Fleet consumes Core through its public API and CLI only.

**Project policies and integrations** own: engineering methodology, workflow
requirements and transition preconditions, qualification criteria, technical
acceptance criteria, domain-specific operational requirements (for Ninox: GPU
windows, build-cache policy, cost-class rules), and role prompt content. These
are declarative data and hook scripts consumed by Core (preconditions) and
Fleet (execution), never code inside Core.

### 3. Packaging and dependency direction

Core and Fleet live in the same repository as independently usable packages with
a one-directional dependency: Fleet may import Core; Core must never import
Fleet, Herdr, or any harness. The boundary is enforced mechanically by an import
check in CI, not by a plugin framework. No database, no distributed
infrastructure, no new service layer is introduced.

### 4. Context continuity is the primary capability

Context rot is the problem Codicil exists to solve. The knowledge model becomes
first-class journal state (new versioned event types, additive): objectives,
constraints, decisions, findings, hypotheses, negative results, unresolved
questions, evidence, supersession links, session notes, and checkpoints. Each
entry separates kind, record lifecycle, validation standing, authority,
applicability, and provenance. Recording an entry never establishes
authoritative truth by itself: standing (asserted, accepted, disputed, refuted)
is set only by actors holding the relevant authority, so disputes, unsupported
claims, refuted hypotheses, and superseded decisions are representable without
Core judging engineering correctness. Negative results carry mandatory
applicability conditions so conclusions are not generalized across
architectures, configurations, or revisions. Supersession integrity covers
authorization, conflicting corrections, cycle prevention, and historical
query. Objective advancement never requires code integration; research,
investigation, documentation, and architectural decisions are legitimate
completed work. Details: `docs/design/knowledge-model.md`.

Context reconstruction (`codic context`) is scoped (project, objective, ticket,
and caller-defined views, including sessions without a ticket), deterministic,
provenance-aware, supersession-aware, and token-budget aware. It distinguishes
mandatory context (applicable constraints, authoritative decisions, contracts,
ownership, essential continuation state) from optional context. Mandatory
context is never silently omitted: if it exceeds the budget, the result is an
explicit incomplete-context outcome, and Fleet must not launch an agent into
incomplete mandatory context. Relevance uses explicit typed relationships and
applicability selectors, not embeddings or inferred similarity, and a bounded
query mechanism retrieves what the bundle excluded. It selects and rotates; it
never accumulates history into ever-growing prompts. Details:
`docs/design/context-reconstruction.md`.

### 5. Enforcement split

Core retains deterministic enforcement of: state integrity (schema, transitions,
single writer, idempotency), authority, ownership and lease fencing, evidence
and contract integrity (digests, binding to revisions), and transaction
validity. Core never determines whether engineering work is technically
correct.

Hardcoded engineering methodology is removed from Core. Projects may declare
workflow requirements as typed transition preconditions evaluated mechanically
by Core against authorized, revision-bound recorded facts. The evaluator is
deliberately limited: a closed conjunction grammar over a fixed allowlist of
generic predicates with typed arguments. No workflow DSL, no arbitrary
expressions, no callbacks, no project-defined predicates, no execution
semantics, and no engineering-specific predicate proliferation; adding a
predicate is a Core release decision with an ADR. Policy itself has explicit
authority, revision identity, and change auditing; policy changes are
prospective by default, and revocation of existing fact eligibility is an
explicit audited act. Agents cannot weaken their own requirements or
self-certify facts: policy verbs sit outside every agent role, and ownership
checks refuse self-verdicts. Details: `docs/design/policy-authority.md`.

Facts bound to superseded revisions, contracts, evidence, integration targets,
or revoked policy never automatically satisfy current requirements, while
historical facts remain immutable and queryable; invalidation is computed at
evaluation time, never applied by deletion. Where a project requires scope
enforcement, relocating the scan to Fleet preserves the authorization and
binding requirements: Fleet records the check as a revision-bound fact under a
separate authority, and Core refuses the transition without it. Details:
`docs/design/revision-binding.md`.

Generic work state is separated from recorded engineering facts: verdicts,
qualifications, integration commits, and gate results are journaled facts bound
to (ticket, revision, evidence digest), recordable by any authorized actor
(agent, human, CI), not enforced pipeline stages.

### 6. Autonomous operation is preserved

Unattended sustained development remains a first-class product mode, provided by
Fleet: discovery and scheduling of follow-up work, planner and architect
dispatch, session replacement and rotation, crash recovery, and continuation
without per-task manual intervention. Core supports this with leases,
checkpoints, derived exhaustion state, proposal validation, and the decisions
queue. The split must not add a manual step to any currently automated
workflow.

Session recovery semantics are part of the contract: session notes (narrative)
and operational checkpoints (work state) are distinct, journaled incrementally
during a lease, and preserved independently of how a session terminates. Fleet
verifies that a checkpoint's referenced work and artifacts still exist before
resuming, and records the verification. Recovery with no final notes written
(agent and Fleet dead) must be demonstrated, not assumed. Details:
`docs/design/core-fleet-interface.md` §6.

### 7. Replaceability and disposable agents (invariant I10)

No individual agent, model, session, harness, or Fleet process is authoritative
for project knowledge or work state. All durable coordination state resides in
Core. Any execution component may be terminated, replaced, or restarted without
losing accepted knowledge, ownership integrity, or the ability to reconstruct
actionable project context. Session identity encodes the lease epoch so a
replaced or zombie component cannot write into a newer assignment.

### 8. Architectural restraint

No new frameworks, databases, message brokers, distributed components, or
generalized workflow engines. The knowledge model stays simple typed records
with explicit relationships, not an ontology. Context reconstruction stays
deterministic selection with bounded queries, not an AI-dependent retrieval
system. Prefer simple typed records, explicit relationships, deterministic
projections, and bounded queries everywhere.

### 9. Existing investment is protected

No working functionality is deleted because it falls outside the Core boundary;
it is relocated to Fleet or to the project-policy/integration area. Ninox's
engineering requirements and qualification gates are preserved as a project
policy pack, behaviorally equivalent to today's hardcoded gates. Historical
journal semantics, evidence provenance, auditability, and deterministic replay
are preserved.

Live-state migration is gated: all two-project validation, behavioral
acceptance checks, replay-equivalence checks, and migration rehearsals pass
and are reviewed before live migration is authorized. A snapshot restore is
recognized as sufficient rollback only before production work resumes on V3;
afterward, rollback is an archive-and-replay-forward procedure that preserves
post-migration events and treats external side effects (merged commits, device
state) as ground truth to reconcile, never to undo. Cutover is quiesced, with
writer fencing, consistent snapshots, and outstanding-intent reconciliation.
The V2 baseline is a pinned, reproducible deployment artifact with its
configuration, not merely a Git tag. Genesis compaction is deferred until the
V3 architecture is validated and stable. Details:
`docs/design/migration-validation.md`.

## Amendment A (2026-12-15): approved decisions and implementation guardrails

The maintainer approved the architectural direction with four binding
decisions, recorded here.

### A.1 Reviewer independence

Core remains model-agnostic. Actor identity and declared separation-of-duty
requirements belong to Core. Model identity, provider identity, configured
model-family relationships, and reviewer selection belong to Fleet and project
configuration. Explicit maintainer-defined model relationships and permitted
review pairings are preferred over inferred model ancestry. Where model
independence is required, Fleet produces a trusted, revision-bound attestation
that Core evaluates through a generic recorded-fact predicate
(`attestation_recorded`). Session rotation must not allow an agent to bypass
authorship or independence requirements: authorship binds to agent identity
across rotated sessions, not to a session id. Ninox's current independence
requirements are preserved through its policy pack and Fleet attestations, not
imposed on unrelated projects.

### A.2 Authority verb granularity

Generic verbs with scoped grants, not engineering-specific verbs per verdict
kind. `verdict.record` supports grants restricted to explicitly permitted
verdict kinds. Consequential operations keep distinct permissions: policy
change, authority delegation, knowledge validation, supersession, and contract
amendment. Unknown or unauthorized verdict kinds fail closed when used to
satisfy governing requirements.

### A.3 Resource execution and budget accounting

`resource.exec` belongs to Fleet. Resource reservations, exclusive ownership,
lease fencing, and durable coordination state belong to Core. `budget.record`,
monetary accounting, provider quota interpretation, and budget enforcement
belong to Fleet. Operational facts may use existing Core recording
infrastructure, but Core acquires no new monetary or device-specific
semantics. Fleet restart and replacement must not reset consumed budgets,
outstanding spend reservations, or unresolved external actions: all such
state is journal-derived, never process memory.

### A.4 Production cutover

No production cutover is authorized. A provisional 30-60 minute maintenance
window is reserved for planning purposes only; the actual required duration
comes from offline rehearsal. Production migration requires a separate
maintainer decision after all validation, migration, recovery, and rollback
requirements pass. Ninox remains operational on the pinned V2 deployment
throughout development.

### A.5 Implementation guardrails

- The precondition evaluator stays deliberately small. Prefer authorized
  external attestations over adding methodology-specific predicates.
- Establish a meaningful actor identity and authority trust boundary. Agents
  must not impersonate privileged actors by changing CLI arguments. Shared
  operating-system identity limitations are documented honestly, not papered
  over.
- Validate context continuity with real agents, not only serialization and
  replay tests.
- Collect comparative evidence: context size, duplicated investigations,
  recovery effectiveness, maintainer intervention, productive progress.
- Preserve existing Ninox gates and operational safeguards throughout.
- KISS, DRY, YAGNI. No new frameworks or speculative abstractions.

### A.6 Phase numbering correction and Phase 3 scope

Phases 1 and 2 were design deliverables (delivered). Phase 3 is the first
implementation phase: a strictly behavior-preserving Core/Fleet package
separation on an isolated branch. It must not combine with lifecycle
relaxation, journal semantic changes, policy replacement, or knowledge-model
implementation. The existing test suite and incident regression coverage are
preserved; regression tests move with their responsibilities and are not
discarded because their origin was Ninox. Modules that the current reducer or
controller entangles with Core state (capacity, budgets, resources ledger,
attloop) remain as documented temporary seams with a named removal phase.
Phase 0 closes by pinning the reproducible V2 deployment artifact,
configuration, dependencies, and policy identity.

## Amendment B (2026-12-15): contract and scope semantics

Incident (Ninox, reported 2026-12-15): Ninox discovered that its optimized
stacked and fused QKV execution paths already existed, but production never
supplied the stacked tensors to the Executor. Production therefore performed
147,456 individual GEMV operations where a batched route could perform
approximately 48 wide GEMMs for the measured workload.

Suspected cause, recorded as a hypothesis and not yet a verified historical
finding: Codicil's prescriptive ticket methodology, particularly explicit
file-scope restrictions, allowed agents to implement and test functionality
within authorized files while blocking modification of the central integration
files required to make that functionality operational.

The distinction this establishes: preventing overlapping changes is a
coordination problem; determining which files must change to deliver working
functionality is an engineering decision.

Binding principles for the design (implementation deferred to Phase 5, where
engineering methodology separates from generic coordination):

1. Contracts define engineering intent, desired outcomes, constraints, and
   acceptance criteria. They do not prescribe implementation details.
2. Expected file lists are optional coordination and conflict-detection
   metadata, not universal write restrictions.
3. Projects may explicitly protect files or enforce strict scope where
   necessary. Core imposes no write-scope restriction by default.
4. Agents may discover that additional files require modification and make
   those changes within the authorized engineering intent without
   unnecessary administrative intervention.
5. Overlapping file changes indicate a potential coordination conflict, not
   an automatic technical dependency.
6. Review assesses whether the intended outcome was delivered, not whether a
   narrowly prescribed implementation contract was satisfied.
7. Completing a ticket does not by itself demonstrate objective advancement.
   Objective advancement reflects the project's declared outcomes and
   supporting evidence.

No Ninox-specific mechanism and no production-integration requirement enters
Core. Projects express these concerns through contracts and acceptance policy
(declared preconditions, attestations, review criteria). Phase 3 remains
strictly behavior-preserving: today's scope enforcement stays exactly where it
is until Phase 5 relocates it to declared project policy.

## Consequences

**Positive**

- The kernel becomes reusable for any project: a project with no fleet needs
  only Core; Ninox keeps its full pipeline expressed as policy plus Fleet.
- The recurring defect class (fleet incident scar tissue growing in the generic
  kernel) has a durable home: fleet concerns live in Fleet, project concerns in
  policy packs.
- Context reconstruction becomes a designed, testable capability instead of an
  afterthought.
- Deterministic guarantees (single writer, replay, fencing, digests) are
  retained unchanged and become Core's defining contract.

**Negative / costs**

- A real interface must be defined and frozen before code moves; the split is
  design work before it is mechanical work.
- Ninox's gates must be re-expressed as declarative preconditions and verified
  behaviorally equivalent, which is the highest-risk item and gates everything
  that touches live state.
- Two packages in one repo need import-boundary enforcement to stay honest.

**Not decided here** (each now has a design deliverable under `docs/design/`
awaiting review, or remains open as noted there)

- Knowledge-entry schema and reconstruction ranking: designed in
  `knowledge-model.md` and `context-reconstruction.md`; open questions listed
  there remain for review.
- Core public API surface and CLI split: designed in `core-fleet-interface.md`.
- Precondition grammar and predicate allowlist: designed in
  `policy-authority.md`.
- Final module-by-module disposition: frozen at Phase 2 review per the plan.
- Whether Fleet later becomes a separate distribution: still deferred.
